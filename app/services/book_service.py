import logging
import threading
import weakref
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date
from pathlib import Path
from typing import Any, cast

import requests
from flask import Flask
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from ..models.book import Book
from ..models.schemas import BookMetadata, db
from ..utils.api_helpers import is_placeholder_text, strip_non_substantive_details
from ..utils.book_filters import ranking_search_matcher
from ..utils.error_handler import ErrorCategory, log_error
from ..utils.exceptions import APIException, APIRateLimitException, ExternalAPIError
from ..utils.space_runtime import is_space_runtime
from .api_utils import ImageCacheService, run_with_app_context
from .book_language_pack import BookLanguagePack
from .cache_service import CacheService
from .google_books_client import GoogleBooksClient
from .nyt_client import NYTApiClient

logger = logging.getLogger(__name__)


def _snapshot_book_count(payload: dict, category: str) -> int:
    """Validate a complete NYT list before it can replace a saved week's ranking."""
    result = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        raise APIException(f'Missing NYT category results for {category}')
    rows = result.get('books')
    if (
        not isinstance(rows, list)
        or payload.get('status', 'OK') != 'OK'
        or payload.get('num_results', len(rows)) != len(rows)
    ):
        raise APIException(f'Incomplete NYT category response for {category}')
    if not rows:
        return 0

    published = result.get('published_date')
    try:
        if not isinstance(published, str) or date.fromisoformat(published).isoformat() != published:
            raise ValueError
    except ValueError as exc:
        raise APIException(f'Invalid NYT list date for {category}') from exc
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('title'), str) or not row['title'].strip():
            raise APIException(f'Missing NYT book title for {category}')
        rank = row.get('rank')
        if type(rank) is not int or rank < 1:
            raise APIException(f'Invalid NYT ranking for {category}')
    return len(rows)


@dataclass
class RankingSearchResult:
    # Keep the source category and position so filtered results still link to the original book.
    matches: list[tuple[str, int, Book]] = field(default_factory=list)
    cache_times: dict[str, str | None] = field(default_factory=dict)
    unavailable: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)

    def coverage(self) -> dict[str, Any]:
        if not self.cache_times:
            status = 'failed'
        elif self.unavailable or self.incomplete:
            status = 'partial'
        else:
            status = 'ready' if self.matches else 'empty'
        return {
            'status': status,
            'available_categories': len(self.cache_times),
            'total_categories': len(self.cache_times) + len(self.unavailable),
            'unavailable_categories': self.unavailable,
            'incomplete_categories': self.incomplete,
            'cache_times': self.cache_times,
            'latest_update': max((time for time in self.cache_times.values() if time), default=None),
        }


class BookService:
    """图书业务服务"""

    _MAX_PENDING_TRANSLATION_BOOKS = 200

    def __init__(
        self,
        nyt_client: NYTApiClient,
        google_client: GoogleBooksClient,
        cache_service: CacheService,
        image_cache: ImageCacheService,
        app: Flask | None = None,
        max_workers: int = 4,
        categories: dict | None = None,
        language_pack_path: str | Path | None = None,
    ):
        self._nyt_client = nyt_client
        self._google_client = google_client
        self._cache = cache_service
        self._image_cache = image_cache
        self._app = app
        self._max_workers = max_workers
        self._categories = categories or {}
        self._language_pack = BookLanguagePack(language_pack_path or self._resolve_language_pack_path(app))

        self._translation_lock = threading.Lock()
        self._translation_thread_active = False
        self._translation_pending: dict[str, Book] = {}
        self._translation_processing: set[str] = set()
        self._on_data_refreshed_callbacks: weakref.WeakSet[Callable[[], None]] = weakref.WeakSet()
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='bookrank-fetch')
        self._isbn_index: dict[str, dict[str, Any]] = {}  # ISBN -> book_data 反向索引
        # 跟踪每个分类贡献给 _isbn_index 的 ISBN 列表，便于缓存刷新时清理失效条目
        self._isbn_index_by_category: dict[str, set[str]] = {}
        self._isbn_index_lock = threading.Lock()

    def on_data_refreshed(self, callback: Callable[[], None]) -> None:
        """注册数据刷新后的回调函数"""
        self._on_data_refreshed_callbacks.add(callback)

    def get_cache_time(self, category_id: str) -> str | None:
        """获取指定分类的缓存更新时间（公开方法替代直接访问 _cache）"""
        cache_key = f'books_{category_id}'
        return self._cache.get_cache_time(cache_key)

    @property
    def cache(self) -> object:
        """公开访问缓存服务实例（只读属性替代直接访问私有 _cache）"""
        return self._cache

    @staticmethod
    def _resolve_language_pack_path(app: Flask | None) -> Path | None:
        if not app or not app.static_folder:
            return None
        return Path(app.static_folder) / 'data' / 'book_language_pack.zh.json'

    def _notify_data_refreshed(self) -> None:
        """通知所有注册的回调：数据已刷新"""
        for callback in self._on_data_refreshed_callbacks:
            try:
                callback()
            except Exception as e:
                log_error(ErrorCategory.CACHE, f'数据刷新回调执行失败: {e}', level='warning')

    def get_book_by_isbn(self, isbn: str) -> dict[str, Any] | None:
        """通过ISBN查找图书数据（先查反向索引 O(1)，再回退遍历缓存）"""
        # 1. 反向索引快速路径
        if isbn in self._isbn_index:
            return self._hydrate_isbn_book(self._isbn_index[isbn])

        # 2. 遍历缓存并构建索引
        for category_id in self._categories:
            cache_key = f'books_{category_id}'
            cached_data = self._cache.get(cache_key)
            if not cached_data:
                continue
            found_book = None
            with self._isbn_index_lock:
                cat_isbns = self._isbn_index_by_category.setdefault(category_id, set())
                for book_data in cached_data:
                    isbn13 = book_data.get('isbn13')
                    isbn10 = book_data.get('isbn10')
                    if isbn13:
                        self._isbn_index[isbn13] = book_data
                        cat_isbns.add(isbn13)
                    if isbn10:
                        self._isbn_index[isbn10] = book_data
                        cat_isbns.add(isbn10)
                    if isbn13 == isbn or isbn10 == isbn:
                        found_book = book_data
                        break
            if found_book is not None:
                return self._hydrate_isbn_book(found_book)

        metadata = db.session.get(BookMetadata, isbn)
        if metadata:
            return self._hydrate_isbn_book(
                {
                    'title': metadata.title or '',
                    'author': metadata.author or '',
                    'description': metadata.description_zh or metadata.details or '',
                    'isbn13': isbn,
                }
            )
        return None

    def _hydrate_isbn_book(self, book_data: dict[str, Any]) -> dict[str, Any]:
        """补齐当前译文，同时保留缓存中的原始数据。"""
        result = dict(book_data)
        try:
            self._language_pack.hydrate_books([result])
        except Exception as e:
            log_error(ErrorCategory.CACHE, f'Book language-pack hydration skipped: {e}', level='warning')
        return result

    def _invalidate_isbn_index_for_category(self, category_id: str) -> None:
        """清除某个分类先前贡献给反向索引的所有 ISBN 条目，避免缓存刷新后旧数据残留"""
        with self._isbn_index_lock:
            stale_isbns = self._isbn_index_by_category.pop(category_id, None)
            if not stale_isbns:
                return
            for isbn in stale_isbns:
                # 仅在索引仍属于该分类时移除（其他分类可能也包含同 ISBN）
                self._isbn_index.pop(isbn, None)

    def _register_isbn_index_for_category(self, category_id: str, books_data: list[dict[str, Any]]) -> None:
        """登记某分类的 ISBN 反向索引（缓存写入后立即调用）"""
        with self._isbn_index_lock:
            cat_isbns: set[str] = set()
            for book_data in books_data:
                isbn13 = book_data.get('isbn13')
                isbn10 = book_data.get('isbn10')
                if isbn13:
                    self._isbn_index[isbn13] = book_data
                    cat_isbns.add(isbn13)
                if isbn10:
                    self._isbn_index[isbn10] = book_data
                    cat_isbns.add(isbn10)
            self._isbn_index_by_category[category_id] = cat_isbns

    def _books_from_cache_data(self, cached_data: list[dict[str, Any]] | None, category_id: str) -> list[Book]:
        if not cached_data:
            return []

        books: list[Book] = []
        for book_data in cached_data:
            try:
                book = Book(**book_data)
                rank = book_data['rank']
                if isinstance(rank, str) and rank.isascii() and rank.strip().isdecimal():
                    rank = int(rank)
                elif type(rank) is int and rank == 0:
                    # Older caches used zero for missing rank; retain their listing-order fallback.
                    rank = len(books) + 1
                if type(rank) is not int or rank < 1:
                    raise ValueError('expected a positive integer rank')
                book.rank = rank
                books.append(book)
            except (TypeError, ValueError) as e:
                logger.warning(f'Invalid cached book for {category_id}: {e}')
        self._hydrate_language_pack(books)
        return books

    def _hydrate_language_pack(self, books: list[Book]) -> None:
        try:
            self._language_pack.hydrate_books(books)
        except Exception as e:
            log_error(ErrorCategory.CACHE, f'Book language-pack hydration skipped: {e}', level='warning')

    def _get_stale_cached_books(self, cache_key: str, category_id: str) -> list[Book]:
        get_stale = getattr(self._cache, 'get_stale', None)
        cached_data = get_stale(cache_key) if callable(get_stale) else None
        if not cached_data:
            cached_data = self._cache.get(cache_key)

        books = self._books_from_cache_data(cached_data, category_id)
        if books:
            logger.warning(f'Returning stale cached books for {category_id}')
        return books

    def _read_cached_ranking(self, category_id: str) -> tuple[list[Book], bool]:
        """Return readable books and whether some rows could not be decoded."""
        cache_key = f'books_{category_id}'
        cached_data = self._cache.get(cache_key)
        if cached_data is None:
            cached_data = self._cache.get_stale(cache_key)
        if not isinstance(cached_data, list):
            raise APIException(f'Cache unavailable for category {category_id}')
        books = self._books_from_cache_data(cached_data, category_id)
        if cached_data and not books:
            raise APIException(f'No readable cached books for category {category_id}')
        return books, len(books) != len(cached_data)

    def get_books_by_category(
        self,
        category_id: str,
        force_refresh: bool = False,
        auto_translate: bool = True,
        notify_refresh: bool = True,
        allow_stale_fallback: bool = True,
        report_failures: bool = False,
        cached_only: bool = False,
    ) -> list[Book]:
        """
        获取指定分类的图书列表

        Args:
            category_id: 分类ID
            force_refresh: 是否强制刷新缓存
            auto_translate: 是否启动后台预翻译
            notify_refresh: 是否通知数据刷新回调
            allow_stale_fallback: API失败时是否允许返回过期缓存
            report_failures: 是否显式上报失败。为 True 且 API 失败且无过期缓存可用时
                抛异常而非静默返回空列表，便于调用方区分「真的失败」与「成功但空」。
                禁用过期回退时，还要求远端分类响应完整，允许明确的空榜。
                默认 False 保持旧调用方行为不变。
            cached_only: 为 True 时只读新鲜缓存；新鲜数据为 None 时再直接读过期缓存。
                两者均缺失（None）则抛 APIException。空列表 [] 视为成功的空结果。
                不访问远端、不写缓存、不触发翻译或刷新通知；force_refresh=True 同样只读缓存。

        Returns:
            图书列表
        """
        cache_key = f'books_{category_id}'

        if cached_only:
            books, _incomplete = self._read_cached_ranking(category_id)
            return books

        if is_space_runtime():
            auto_translate = False
            notify_refresh = False

        # 尝试从缓存获取
        if not force_refresh:
            cached_data = self._cache.get(cache_key)
            if cached_data:
                logger.info(f'Returning cached books for {category_id}')
                books = self._books_from_cache_data(cached_data, category_id)
                if auto_translate:
                    missing_books = [
                        book
                        for book in books
                        if any(
                            getattr(book, field)
                            and not is_placeholder_text(getattr(book, field))
                            and (
                                not (getattr(book, f'{field}_zh') or '').strip()
                                or is_placeholder_text(getattr(book, f'{field}_zh'))
                            )
                            for field in ('title', 'description')
                        )
                    ]
                    if missing_books:
                        self._auto_translate_books(missing_books)
                return books

        # 从API获取
        try:
            api_data = self._nyt_client.fetch_books(category_id, force_refresh=force_refresh)
            if isinstance(api_data, dict) and api_data.get('error'):
                raise APIException(f'NYT API returned error for {category_id}: {api_data["error"]}')

            expected_count = None
            if report_failures and not allow_stale_fallback:
                expected_count = _snapshot_book_count(api_data, category_id)

            books = self._process_api_response(api_data, category_id)
            if expected_count is not None and len(books) != expected_count:
                raise APIException(f'Incomplete NYT category conversion for {category_id}')
            if not books and expected_count is None:
                if allow_stale_fallback:
                    stale_books = self._get_stale_cached_books(cache_key, category_id)
                    if stale_books:
                        return stale_books
                else:
                    raise APIException(f'NYT API returned no books for {category_id}')
                logger.warning(f'NYT API returned no books for {category_id}')
                return []

            # 缓存结果 - 缓存 TTL 从配置读取
            books_data = [book.to_dict() for book in books]
            cache_ttl = self._app.config.get('BOOK_SERVICE_CACHE_TTL', 86400) if self._app else 86400
            # 写缓存前清理该分类的旧 ISBN 反向索引条目，再登记新条目，避免内存只增不减
            self._invalidate_isbn_index_for_category(category_id)
            self._cache.set(cache_key, books_data, ttl=cache_ttl)
            self._register_isbn_index_for_category(category_id, books_data)

            logger.info(f'Fetched and cached {len(books)} books for {category_id}')

            if auto_translate:
                # 启动后台预翻译（不阻塞响应）
                self._auto_translate_books(books)

            # 通知数据刷新回调
            if notify_refresh:
                self._notify_data_refreshed()

            return books

        except APIRateLimitException:
            # 限流时返回缓存数据（即使已过期）
            if allow_stale_fallback:
                stale_books = self._get_stale_cached_books(cache_key, category_id)
                if stale_books:
                    return stale_books
            raise
        except APIException as e:
            logger.error(f'Failed to fetch books for {category_id}: {e}')
            # 返回缓存数据作为降级
            if allow_stale_fallback:
                stale_books = self._get_stale_cached_books(cache_key, category_id)
                if stale_books:
                    return stale_books
            if report_failures or not allow_stale_fallback:
                raise
            return []

    def _process_api_response(self, api_data: dict[str, Any], category_id: str) -> list[Book]:
        """
        处理API响应数据

        Args:
            api_data: API响应数据
            category_id: 分类ID

        Returns:
            处理后的图书列表
        """
        results = api_data.get('results', {})
        raw_books = results.get('books', [])
        list_name = results.get('list_name', 'Unknown List')
        published_date = results.get('published_date', 'Unknown')

        category_name = self._categories.get(category_id, category_id)

        isbns = [b.get('primary_isbn13') or b.get('primary_isbn10', '') for b in raw_books]
        translations: dict[str, dict] = {}
        supplements: dict[str, dict] = {}
        if not is_space_runtime():
            translations = self._batch_get_translations(isbns)
            supplements = self._batch_get_supplements(isbns)

        processed_books = []
        for book_data in raw_books:
            try:
                book = self._process_single_book(
                    book_data, category_id, category_name, list_name, published_date, translations, supplements
                )
                if book:
                    processed_books.append(book)
            except (KeyError, TypeError, ValueError) as e:
                logger.error(f'Error processing book: {e}')

        processed_books.sort(key=lambda x: x.rank)
        self._hydrate_language_pack(processed_books)
        return processed_books

    def _batch_get_translations(self, isbns: list[str]) -> dict[str, dict]:
        """批量获取翻译数据，避免在子线程中访问数据库"""
        if not isbns:
            return {}
        return self._language_pack.get_book_metadata_translations(isbns)

    def _batch_get_supplements(self, isbns: list[str]) -> dict[str, dict]:
        """并发获取Google Books补充信息，提升批量查询效率"""
        supplements: dict[str, dict[str, Any]] = {}
        if not isbns:
            return supplements

        valid_isbns = [isbn for isbn in isbns if isbn]
        if not valid_isbns:
            return supplements

        try:
            from concurrent.futures import as_completed

            def _fetch_one(isbn: str) -> tuple[str, dict]:
                try:
                    details = run_with_app_context(self._app, self._google_client.fetch_book_details, isbn)
                    return isbn, details
                except (requests.RequestException, requests.Timeout, ValueError, KeyError):
                    return isbn, {}

            futures = {self._executor.submit(_fetch_one, isbn): isbn for isbn in valid_isbns}
            for future in as_completed(futures):
                isbn, result = future.result()
                supplements[isbn] = result
        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'并发获取补充信息失败，降级为串行: {e}', level='warning')
            for isbn in valid_isbns:
                try:
                    supplements[isbn] = run_with_app_context(self._app, self._google_client.fetch_book_details, isbn)
                except (requests.RequestException, requests.Timeout, ValueError, KeyError):
                    supplements[isbn] = {}

        return supplements

    def _process_single_book(
        self,
        book_data: dict[str, Any],
        category_id: str,
        category_name: str,
        list_name: str,
        published_date: str,
        translations: dict[str, dict],
        supplements: dict[str, dict],
    ) -> Book | None:
        """
        处理单本图书数据

        Args:
            book_data: 原始图书数据
            category_id: 分类ID
            category_name: 分类名称
            list_name: 榜单名称
            published_date: 发布日期
            translations: 翻译数据字典
            supplements: 补充信息字典

        Returns:
            处理后的Book对象
        """
        isbn = book_data.get('primary_isbn13') or book_data.get('primary_isbn10', '')

        supplement = supplements.get(isbn, {})

        book = Book.from_api_response(
            book_data=book_data,
            category_id=category_id,
            category_name=category_name,
            list_name=list_name,
            published_date=published_date,
            supplement=supplement,
        )

        # 保存 NYT 原始图片 URL 作为兜底（缓存失效时使用）
        original_image_url = book_data.get('book_image', '') or ''
        book._original_cover = original_image_url
        # 异步预取：MISS 立即返回占位并在后台下载，不阻塞请求线程（#178）
        book.cover = self._image_cache.get_cached_image_url(original_image_url, block=False)

        if isbn in translations:
            trans = translations[isbn]
            book.title_zh = trans.get('title_zh')
            book.description_zh = trans.get('description_zh')
            book.details_zh = trans.get('details_zh')

        return book

    @staticmethod
    def _book_value(book: Book | dict[str, Any], attr: str) -> Any:
        return book.get(attr) if isinstance(book, dict) else getattr(book, attr, None)

    @staticmethod
    def _book_isbn(book: Book | dict[str, Any]) -> str:
        return str(BookService._book_value(book, 'isbn13') or BookService._book_value(book, 'isbn10') or '').strip()

    @staticmethod
    def _parse_page_count(value: Any) -> int | None:
        if value in (None, '', 'Unknown', '未知'):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _apply_book_metadata_fields(self, metadata: Any, book: Book | dict[str, Any]) -> None:
        """把单本图书字段应用到 BookMetadata 实例（不提交）"""
        isbn = metadata.isbn
        title = str(self._book_value(book, 'title') or isbn)
        author = str(self._book_value(book, 'author') or 'Unknown Author')

        metadata.title = title
        metadata.author = author

        details = self._book_value(book, 'details')
        if details and not is_placeholder_text(details):
            metadata.details = str(details)

        page_count = self._parse_page_count(self._book_value(book, 'page_count'))
        if page_count is not None:
            metadata.page_count = page_count

        language = self._book_value(book, 'language')
        if language and language != 'Unknown':
            metadata.language = str(language)

        publication_date = self._book_value(book, 'publication_dt') or self._book_value(book, 'published_date')
        if publication_date and publication_date != 'Unknown':
            metadata.publication_date = str(publication_date)

    def save_book_metadata(self, book: Book | dict[str, Any]) -> bool:
        """保存NYT图书英文资料到后台元数据表，供后续补齐和排查使用。"""
        isbn = self._book_isbn(book)
        if not isbn:
            return False

        def _save():
            from ..models.database import db
            from ..models.schemas import BookMetadata

            title = str(self._book_value(book, 'title') or isbn)
            author = str(self._book_value(book, 'author') or 'Unknown Author')

            metadata = db.session.get(BookMetadata, isbn)
            if not metadata:
                metadata = BookMetadata(isbn=isbn, title=title, author=author)
                db.session.add(metadata)

            self._apply_book_metadata_fields(metadata, book)
            db.session.commit()
            return True

        try:
            return cast('bool', run_with_app_context(self._app, _save))
        except (IntegrityError, OperationalError, SQLAlchemyError) as e:
            logger.error(f'保存图书元数据失败: {e}')
            try:
                run_with_app_context(self._app, lambda: db.session.rollback())
            except (IntegrityError, OperationalError, SQLAlchemyError):
                pass
            return False

    def save_book_metadata_batch(self, books: Sequence[Book | dict[str, Any]]) -> int:
        """批量保存NYT图书英文资料，通过一次 IN 查询避免 N+1"""
        if not books:
            return 0

        def _save():
            from ..models.database import db
            from ..models.schemas import BookMetadata

            isbns = [self._book_isbn(b) for b in books]
            isbns = [isbn for isbn in isbns if isbn]
            if not isbns:
                return 0

            existing = {m.isbn: m for m in BookMetadata.query.filter(BookMetadata.isbn.in_(isbns)).all()}
            saved = 0
            for book in books:
                isbn = self._book_isbn(book)
                if not isbn:
                    continue
                metadata = existing.get(isbn)
                if not metadata:
                    title = str(self._book_value(book, 'title') or isbn)
                    author = str(self._book_value(book, 'author') or 'Unknown Author')
                    metadata = BookMetadata(isbn=isbn, title=title, author=author)
                    db.session.add(metadata)
                    existing[isbn] = metadata
                self._apply_book_metadata_fields(metadata, book)
                saved += 1

            db.session.commit()
            return saved

        try:
            return cast('int', run_with_app_context(self._app, _save))
        except (IntegrityError, OperationalError, SQLAlchemyError) as e:
            logger.error(f'批量保存图书元数据失败: {e}')
            try:
                run_with_app_context(self._app, lambda: db.session.rollback())
            except (IntegrityError, OperationalError, SQLAlchemyError):
                pass
            return 0

    def save_book_translation(
        self, isbn: str, title_zh: str | None = None, description_zh: str | None = None, details_zh: str | None = None
    ) -> bool:
        """保存图书翻译到数据库"""
        if not isbn:
            return False

        def _save():
            from datetime import datetime

            from ..models.database import db
            from ..models.schemas import BookMetadata

            metadata = db.session.get(BookMetadata, isbn)
            if not metadata:
                metadata = BookMetadata(isbn=isbn, title=isbn, author='Unknown Author')
                db.session.add(metadata)

            if title_zh:
                metadata.title_zh = title_zh
            if description_zh:
                metadata.description_zh = description_zh
            # 语言标记（'英文' / '- 英文'）不是译文：落库后会永久挡住复译。
            cleaned_details_zh = strip_non_substantive_details(details_zh)
            if cleaned_details_zh:
                metadata.details_zh = cleaned_details_zh

            metadata.translated_at = datetime.now(UTC)
            db.session.commit()
            logger.info(f'翻译已保存: {isbn}')
            return True

        try:
            return cast('bool', run_with_app_context(self._app, _save))
        except (IntegrityError, OperationalError, SQLAlchemyError) as e:
            logger.error(f'保存翻译失败: {e}')
            try:
                run_with_app_context(self._app, lambda: db.session.rollback())
            except (IntegrityError, OperationalError, SQLAlchemyError):
                pass
            return False

    @staticmethod
    def _translator_is_available(service: Any | None) -> bool:
        if not service or not hasattr(service, 'translate'):
            return False
        is_available = getattr(service, 'is_available', None)
        if callable(is_available):
            return bool(is_available())
        return True

    def _get_translation_service(self) -> Any | None:
        try:
            from .zhipu_translation_service import get_translation_service

            return get_translation_service(app=self._app)
        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'翻译服务不可用: {e}', level='warning')
            return None

    def _translate_books_now(self, books: list[Book], translator: Any | None = None) -> dict[str, int]:
        for book in books:
            for _source_attr, target_attr, _field_type in self._language_pack._FIELDS:
                if self._language_pack._is_placeholder(self._language_pack._get_value(book, target_attr)):
                    self._language_pack._set_value(book, target_attr, '')
        service = translator or self._get_translation_service()
        if not self._translator_is_available(service):
            logger.warning('翻译服务不可用，跳过语言包写入')
            self._hydrate_language_pack(books)
            missing_by_book = []
            for book in books:
                missing_fields = 0
                for source_attr, target_attr, _field_type in self._language_pack._FIELDS:
                    source_text = self._language_pack._get_value(book, source_attr)
                    target_text = self._language_pack._get_value(book, target_attr)
                    if (
                        source_text
                        and not self._language_pack._is_placeholder(source_text)
                        and (not target_text or self._language_pack._is_placeholder(target_text))
                    ):
                        missing_fields += 1
                missing_by_book.append(missing_fields)
            return {
                'books_seen': len(books),
                'books_missing': sum(count > 0 for count in missing_by_book),
                'fields_from_pack': 0,
                'fields_stored': 0,
                'fields_translated': 0,
                'failures': sum(missing_by_book),
                'pack_writes': 0,
            }

        return self._language_pack.translate_and_store_books(
            books,
            translator=service,
            save_metadata=self.save_book_translation,
        )

    def sync_all_categories(
        self,
        categories: list[str] | None = None,
        force_refresh: bool = True,
        translate: bool = True,
        translator: Any | None = None,
    ) -> list[dict[str, Any]]:
        """强制同步全部NYT分类，补充图书资料，并把翻译写入语言包/数据库。"""
        category_ids = categories or list(self._categories.keys())
        results: list[dict[str, Any]] = []

        for category_id in category_ids:
            category_name = self._categories.get(category_id, category_id)
            try:
                books = self.get_books_by_category(
                    category_id,
                    force_refresh=force_refresh,
                    auto_translate=False,
                    notify_refresh=False,
                    allow_stale_fallback=False,
                )
                metadata_saved = self.save_book_metadata_batch(books)
                language_pack_stats = (
                    self._translate_books_now(books, translator=translator)
                    if translate
                    else {
                        'books_seen': len(books),
                        'books_missing': 0,
                        'fields_from_pack': 0,
                        'fields_stored': 0,
                        'fields_translated': 0,
                        'failures': 0,
                        'pack_writes': 0,
                    }
                )

                results.append(
                    {
                        'category_id': category_id,
                        'category_name': category_name,
                        'success': language_pack_stats['failures'] == 0,
                        'books': len(books),
                        'metadata_saved': metadata_saved,
                        'language_pack': language_pack_stats,
                    }
                )
            except Exception as e:
                log_error(ErrorCategory.API_CALL, f'NYT分类同步失败 {category_id}: {e}')
                results.append(
                    {
                        'category_id': category_id,
                        'category_name': category_name,
                        'success': False,
                        'books': 0,
                        'metadata_saved': 0,
                        'language_pack': {},
                        'error': str(e),
                    }
                )

        if any(result.get('success') for result in results):
            self._notify_data_refreshed()

        return results

    def _auto_translate_books(self, books: list[Book]) -> None:
        """
        自动预翻译图书信息（后台异步执行）

        在后台线程中自动翻译图书的标题和描述，
        并保存到数据库，下次访问时直接读取已翻译内容

        Args:
            books: 图书列表
        """
        if self._app and self._app.config.get('TESTING'):
            return
        if self._app is None and getattr(self._language_pack, '_pack_path', None) is None:
            return

        with self._translation_lock:
            if not books:
                logger.debug('无图书数据，跳过预翻译')
                return
            overflow = 0
            for book in books:
                key = book.isbn13 or book.isbn10 or book.id
                if key in self._translation_processing or key in self._translation_pending:
                    continue
                if len(self._translation_pending) >= self._MAX_PENDING_TRANSLATION_BOOKS:
                    overflow += 1
                    continue
                self._translation_pending[key] = book
            if overflow:
                logger.warning('预翻译待处理队列已满，%s本留待后续访问重试', overflow)
            if self._translation_thread_active or not self._translation_pending:
                return
            self._translation_thread_active = True

        def translate_in_background():
            """单线程逐批处理，失败批次由后续访问重试。"""
            while True:
                with self._translation_lock:
                    if not self._translation_pending:
                        self._translation_thread_active = False
                        return
                    batch = list(self._translation_pending.values())
                    self._translation_processing = set(self._translation_pending)
                    self._translation_pending.clear()
                batch_isbns = ','.join(book.isbn13 or book.isbn10 or book.id for book in batch)
                try:
                    stats = self._translate_books_now(batch)
                    if stats.get('failures', 0):
                        logger.warning(
                            '批量预翻译部分失败: 图书%s本, 翻译字段%s个, 失败字段%s个, '
                            '语言包写入%s次, 批次ISBN=%s；后续访问可重试',
                            stats.get('books_seen', len(batch)),
                            stats.get('fields_translated', 0),
                            stats['failures'],
                            stats.get('pack_writes', 0),
                            batch_isbns,
                        )
                    else:
                        logger.info(
                            '批量预翻译完成: 图书%s本, 翻译字段%s个, 失败字段0个, 语言包写入%s次',
                            stats.get('books_seen', len(batch)),
                            stats.get('fields_translated', 0),
                            stats.get('pack_writes', 0),
                        )
                except Exception as e:
                    logger.error('后台翻译批次异常: %s, 批次ISBN=%s', type(e).__name__, batch_isbns)
                finally:
                    with self._translation_lock:
                        self._translation_processing.clear()

        try:
            thread = threading.Thread(target=translate_in_background, daemon=True)
            thread.start()
        except Exception as e:
            with self._translation_lock:
                self._translation_thread_active = False
            logger.error('后台翻译线程启动失败，保留队列待重试: %s', type(e).__name__)

    def search_cached_rankings(self, keyword: str, categories: Sequence[str] | None = None) -> RankingSearchResult:
        """Search locally available rankings, including expired caches and genuinely empty lists."""
        result = RankingSearchResult()
        matches = ranking_search_matcher(keyword)
        for category_id in list(self._categories) if categories is None else categories:
            try:
                books, incomplete = self._read_cached_ranking(category_id)
            except (APIException, APIRateLimitException, ExternalAPIError, OSError) as exc:
                logger.info('Ranking cache unavailable for %s: %s', category_id, exc)
                result.unavailable.append(category_id)
                continue
            if incomplete:
                result.incomplete.append(category_id)
            result.cache_times[category_id] = self.get_cache_time(category_id)
            for index, book in enumerate(books):
                if matches(vars(book)):
                    source_index = book.rank - 1 if book.rank else index
                    result.matches.append((category_id, source_index, book))
        return result

    def search_books(self, keyword: str, categories: list[str] | None = None) -> list[Book]:
        """Return matching books for consumers that do not need cache coverage."""
        return [book for _, _, book in self.search_cached_rankings(keyword, categories or None).matches]

    def get_latest_cache_time(self) -> str:
        """获取最新的缓存时间"""
        latest_time = None

        for category_id in self._categories:
            cache_time = self._cache.get_cache_time(f'books_{category_id}')
            if cache_time:
                from datetime import datetime

                try:
                    cache_dt = datetime.strptime(cache_time, '%Y-%m-%d %H:%M:%S')
                    if not latest_time or cache_dt > latest_time:
                        latest_time = cache_dt
                except ValueError:
                    continue

        return latest_time.strftime('%Y-%m-%d %H:%M:%S') if latest_time else '暂无数据'
