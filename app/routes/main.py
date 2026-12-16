import ipaddress
import logging
import os
import re
from collections import defaultdict
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from flask_babel import get_locale
from markupsafe import Markup, escape
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import NotFound
from werkzeug.utils import secure_filename

from ..data.publishers import PUBLISHERS_DATA
from ..services.book_detail_service import enrich_book_details, get_saved_book_details, merge_or_translate_book
from ..services.book_service import RankingSearchResult
from ..services.publisher_data import canonicalize_category
from ..utils import ExternalAPIError
from ..utils.api_helpers import (
    APIResponse,
    handle_api_errors,
    is_non_substantive_details,
    is_placeholder_text,
    quick_clean_translation,
    strip_placeholder,
)
from ..utils.book_filters import (
    filter_books_by_publisher,
    filter_books_by_weeks,
    get_category_update_frequency,
    normalize_ranking_isbn,
    sort_books,
)
from ..utils.book_labels import award_result_kind, category_alias_labels, publisher_labels
from ..utils.cover_urls import cached_filename_from_path, is_allowed_cover_host
from ..utils.date_helpers import parse_report_content, validate_date
from ..utils.error_handler import ErrorCategory, log_error
from ..utils.ranking import classify_listing, ranking_cards
from ..utils.rate_limiter import get_rate_limiter
from ..utils.security import is_safe_redirect_url, safe_return_path
from ..utils.template_resolver import render_adaptive
from ..utils.weekly_report_presentation import prepare_report_presentation

PROJECT_ROOT = Path(__file__).parent.parent.parent
from ..utils.service_helpers import (
    get_google_books_client,
    get_new_book_modules,
    get_or_create_recommendation_service,
    get_service,
    get_sync_request_gate,
    hash_client_ip,
    submit_background_task,
)

main_bp = Blueprint('main', __name__)

# 读者 HTML 入口才建立签名会话。main 上的 /api/* 与其它 API 蓝图不在此列。
_READER_SESSION_ENDPOINTS = frozenset(
    {
        'main.index',
        'main.book_detail',
        'main.search_page',
        'main.new_books',
        'main.new_book_detail',
        'main.awards',
        'main.award_book_detail',
        'main.publishers',
        'main.profile',
        'main.weekly_reports',
        'main.weekly_report_detail',
        'main.rankings',
    }
)
_TRAFFIC_GUARDED_ENDPOINTS = _READER_SESSION_ENDPOINTS | {'main.book_details_api', 'main.api_category_books'}


@main_bp.before_request
def _limit_reader_page_traffic() -> Response | None:
    """限制单个访客的 HTML 页面访问频率，避免爬虫持续下载整页。"""
    if (
        current_app.testing
        or request.method not in ('GET', 'HEAD')
        or request.endpoint not in _TRAFFIC_GUARDED_ENDPOINTS
    ):
        return None
    client_ip = request.remote_addr or 'unknown'
    try:
        remote_ip = ipaddress.ip_address(client_ip)
        if not remote_ip.is_global:
            # Render's public edge overwrites CF-Connecting-IP. Never trust the
            # caller-controlled X-Forwarded-For chain or a header on other hosts.
            if not (os.environ.get('RENDER_SERVICE_ID') and remote_ip.is_private):
                return None
            client_ip = request.headers.get('CF-Connecting-IP', '').strip()
            if not ipaddress.ip_address(client_ip).is_global:
                return None
    except ValueError:
        return None
    limiter = get_rate_limiter(max_requests=25, window_seconds=60)
    if limiter.is_allowed(client_ip):
        return None
    retry_after = limiter.get_retry_after(client_ip)
    logger.warning('Reader page rate limit exceeded: client_ip=%s endpoint=%s', client_ip, request.endpoint)
    response = make_response('Too many requests', 429)
    response.headers['Retry-After'] = str(retry_after)
    response.headers['Cache-Control'] = 'no-store'
    return response


@main_bp.before_request
def _ensure_reader_signed_session() -> None:
    """缺失时写入签名 session_id；已有签名 ID 保持不变。"""
    if request.endpoint not in _READER_SESSION_ENDPOINTS:
        return
    from .api import get_session_id

    get_session_id()


logger = logging.getLogger(__name__)


def _safe_ip_text(value: str | None) -> str:
    try:
        return ipaddress.ip_address((value or '').strip()).compressed
    except ValueError:
        return '-'


def _get_list_published_date(books_data: list[dict]) -> str | None:
    for book in books_data:
        published_date = book.get('published_date')
        if published_date and published_date != 'Unknown':
            return str(published_date)
    return None


def _description_excerpt(value: str | None, *, chinese: bool) -> str:
    """Make a small, labelled preview of existing details when the NYT summary is absent."""
    if not value:
        return ''
    text = ' '.join(Markup(value).striptags().split())
    if not text or is_non_substantive_details(text) or is_placeholder_text(text):
        return ''
    if chinese and not any('\u4e00' <= char <= '\u9fff' for char in text):
        return ''
    preview = text[:140] + ('…' if len(text) > 140 else '')
    return f'详情摘录：{preview}' if chinese else f'Details excerpt: {preview}'


def _ranking_book_data(book: Any) -> dict[str, Any]:
    """Add presentation-only excerpts after serialization so cache records stay compatible."""
    data: dict[str, Any] = book.to_dict()
    if not data.get('description_zh'):
        data['description_excerpt_zh'] = _description_excerpt(data.get('details_zh'), chinese=True)
    if not data.get('description'):
        data['description_excerpt'] = _description_excerpt(data.get('details'), chinese=False)
    return data


main_bp.add_app_template_filter(ranking_cards)


def _get_books_for_category(category: str, **kwargs: Any) -> tuple[list, str | None]:
    """获取指定分类的书籍数据（统一入口）"""
    categories = current_app.config['CATEGORIES']
    default_category = next(iter(categories.keys()))
    if category not in categories:
        category = default_category

    book_service = get_service('book_service')
    if not book_service:
        # 请求方显式要求上报失败时，服务不可用必须上抛而非伪装成「成功但空」
        if kwargs.get('report_failures'):
            raise ExternalAPIError(
                f"获取分类 '{category}' 数据失败", api_name='book_service', details={'category': category}
            )
        return [], None

    books_data, update_time = [], None

    try:
        books = book_service.get_books_by_category(category, **kwargs) or []
        books_data = [_ranking_book_data(book) for book in books]
    except Exception as e:
        raise ExternalAPIError(
            f"获取分类 '{category}' 数据失败", api_name='book_service', details={'category': category}
        ) from e

    try:
        update_time = book_service.get_cache_time(category)
    except Exception as e:
        log_error(ErrorCategory.CACHE, f'获取缓存时间失败: {e}')
        update_time = None

    return books_data, update_time


def _fetch_all_category_books_with_status(
    categories: dict[str, str],
    cached_only: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """抓取全部分类的当前榜，并返回抓取失败的分类列表。

    单个分类失败时跳过该分类，不影响其余数据；只把真正抛异常的分类计入
    失败（unavailable），某个分类成功但为空不算失败——不因空数据误判失败。
    cached_only 为 True 时把该标志传给分类读取，只使用缓存、不触发远端填充。
    """
    result: dict[str, list[dict[str, Any]]] = {}
    unavailable: list[str] = []
    for key in categories:
        try:
            fetch_kwargs: dict[str, Any] = {
                'auto_translate': False,
                'notify_refresh': False,
                'report_failures': True,
            }
            if cached_only:
                fetch_kwargs['cached_only'] = True
            books_data, _ = _get_books_for_category(key, **fetch_kwargs)
        except ExternalAPIError as e:
            e.log()
            unavailable.append(key)
            continue
        result[key] = books_data
    return result, unavailable


def _fetch_all_category_books(categories: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """抓取全部分类的当前榜；单个分类失败时跳过该分类，不影响其余数据。

    rankings 消费者的既有契约：只返回 dict[category, books]，失败分类静默跳过。
    """
    books, _unavailable = _fetch_all_category_books_with_status(categories)
    return books


def _search_all_categories(search_query: str, categories: dict[str, str]) -> tuple[list[dict[str, Any]], dict]:
    service = get_service('book_service')
    search = (
        service.search_cached_rankings(search_query, list(categories))
        if service
        else RankingSearchResult(unavailable=list(categories))
    )
    books = [
        dict(_ranking_book_data(book), source_category=category, source_index=index)
        for category, index, book in search.matches
    ]
    return books, search.coverage()


@main_bp.route('/')
def index():
    """首页 - 畅销书榜单（支持多维度筛选和排序）"""
    categories = current_app.config['CATEGORIES']
    default_category = next(iter(categories.keys()))

    category = request.args.get('category', default_category)
    if category not in categories:
        category = default_category

    search_query = request.args.get('search', '').strip()[:100]
    # 默认网格视图：15 本 4-5 列 × 3 行（用户期望；list 视图仍可切换）
    view_mode = request.args.get('view', 'grid')
    if view_mode not in ['grid', 'list']:
        view_mode = 'grid'

    publisher_filter = request.args.get('publisher', '').strip()
    weeks_filter = request.args.get('weeks', '')
    sort_by = request.args.get('sort', '')

    books_data: list[dict[str, Any]] = []
    update_time: str | None = None
    search_coverage = None
    data_load_failed = False
    if search_query:
        # 跨全部分类搜索（#66）：不再受当前选中分类限制，结果标注来源分类
        books_data, search_coverage = _search_all_categories(search_query, categories)
    else:
        try:
            books_data, update_time = _get_books_for_category(category, report_failures=True)
        except ExternalAPIError as e:
            e.log()
            data_load_failed = True
            # 降级：用空列表渲染页面，不崩溃

    update_frequency = None if search_query else get_category_update_frequency(category)
    list_published_date = None if search_query else _get_list_published_date(books_data)

    if publisher_filter:
        books_data = filter_books_by_publisher(books_data, publisher_filter)
    if weeks_filter:
        books_data = filter_books_by_weeks(books_data, weeks_filter)

    if sort_by:
        books_data = sort_books(books_data, sort_by)

    for book in books_data:
        listing_status = classify_listing(book.get('rank_last_week'), book.get('weeks_on_list'))
        book['previous_rank'] = listing_status.previous_rank
        book['is_new'] = listing_status.is_new
        book['is_returning'] = listing_status.is_returning

    publishers = sorted(
        set(
            b.get('publisher', '')
            for b in books_data
            if b.get('publisher') and b.get('publisher') not in ('Unknown', 'Unknown Publisher')
        )
    )

    return render_adaptive(
        'index.html',
        categories=categories,
        category_names_en=current_app.config.get('CATEGORY_NAMES_EN', {}),
        category_groups=current_app.config.get('CATEGORY_GROUPS', {}),
        group_labels={
            'fiction': '小说',
            'nonfiction': '非虚构',
            'children-ya': '儿童与青少年',
            'business': '商业',
            'lifestyle': '生活方式与杂项',
            'comics': '漫画与绘本',
        },
        books=books_data,
        current_category=category,
        search_query=search_query,
        search_status=search_coverage['status'] if search_coverage else 'ready',
        search_unavailable_count=len(search_coverage['unavailable_categories']) if search_coverage else 0,
        search_coverage=search_coverage,
        data_load_failed=data_load_failed,
        view_mode=view_mode,
        update_time=update_time,
        publishers=publishers,
        publisher_filter=publisher_filter,
        weeks_filter=weeks_filter,
        sort_by=sort_by,
        update_frequency=update_frequency,
        list_published_date=list_published_date,
        monthly_categories=sorted(
            category_id
            for category_id, frequency in current_app.config['NYT_CATEGORY_UPDATE_FREQUENCIES'].items()
            if frequency == 'monthly'
        ),
        active_tab='home',
    )


@main_bp.route('/cache/images/<filename>')
def cached_image(filename: str):
    """提供缓存的图片文件（安全验证文件名格式，防止路径遍历攻击）"""
    if not re.match(r'^[a-f0-9]{32}\.jpg$', filename):
        abort(404)

    safe_filename = secure_filename(filename)
    cache_dir = current_app.config.get('IMAGE_CACHE_DIR', Path('cache/images'))

    return send_from_directory(cache_dir, safe_filename)


def _send_cached_cover(local_path: str, max_age: int = 604800) -> Response | None:
    """把 `/cache/images/<md5>.jpg` 直接作为响应体下发；不可用返回 None。

    走 `send_from_directory` 而不是 `redirect`：外链 302 只是把不可达问题推给
    浏览器，多一次往返且国内依旧解析失败，等于没修。
    """
    filename = cached_filename_from_path(local_path)
    if not filename:
        return None
    cache_dir = current_app.config.get('IMAGE_CACHE_DIR', Path('cache/images'))
    try:
        response = make_response(send_from_directory(cache_dir, filename))
    except NotFound:
        return None
    response.headers['Cache-Control'] = f'public, max-age={max_age}'
    response.headers['X-Cover-Source'] = 'cache'
    response.headers['X-Cover-Path'] = f'/cache/images/{filename}'
    return response


@main_bp.route('/cover')
def cover_proxy():
    """同源封面代理：只从本地缓存读字节下发，让浏览器只请求本站。

    国内网络无法直连 storage.googleapis.com（NYT 榜单封面实际所在的图床）、
    covers.openlibrary.org 等境外域名，且这些域名也不在 CSP `img-src` 白名单内，
    表现为封面一律退化成占位图。把取图动作挪到服务端后，浏览器侧只看到
    `/cover?src=…` 这一个同源地址，网络可达性与 CSP 两个问题一并解决。

    本路由**不做同步回源**（`block=False`）：命中缓存就直接下发字节，MISS 时提交后台
    预取并 302 回落默认封面。原因见下方 `block=False` 处的说明——热路径阻塞会拖垮
    单 worker / 2 线程的生产配置。

    失败时回落到默认封面而不是返回错误：封面缺失不应让整页渲染失败。
    """
    src = (request.args.get('src') or '').strip()
    default_cover_url = url_for('static', filename='default-cover.png')

    if not src or not is_allowed_cover_host(src):
        if src:
            logger.warning(f'拒绝代理非白名单封面源: {src[:200]}')
        return redirect(default_cover_url, code=302)

    image_cache = get_service('image_cache_service')
    if image_cache:
        try:
            # ttl 取一年：封面内容基本不变，过期只会白白回源一次境外图床。
            #
            # block=False 是硬要求，不是优化项：本路由是**列表页热路径**，首页一屏就有
            # 15 个封面，而生产是 workers=1 / threads=2（多 worker 会绕过进程内限流器，
            # 见 gunicorn.conf.py 与安全审计 High #2）。若在这里同步回源，上游变慢时
            # 3 次 10s 重试（约 31s）会把仅有的 2 个线程全占满，整站一起卡住。
            # 仓库既有约定正是"预取与请求热路径解耦"：book_service 用 block=False
            # 提交后台预取，冷启动整批预热交给每日的 _cover_prefetch_task
            # （见 app/setup.py:_cover_prefetch_task 的说明）。
            # MISS 时返回默认封面 → 本路由 302 回落并标 no-store，预取完成后
            # 浏览器下次请求即可拿到真实字节。
            local_path = image_cache.get_cached_image_url(src, ttl=86400 * 365, block=False)
        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'封面代理回源失败 {src[:200]}: {e}', level='warning')
            local_path = ''

        cached = _send_cached_cover(local_path) if local_path else None
        if cached is not None:
            return cached

    # 注意变量不能复用：flask.redirect 的静态返回类型是 werkzeug 的 Response，
    # 与 _send_cached_cover 的 flask.Response 互不兼容，共用一个名字会让 mypy 报错。
    fallback = redirect(default_cover_url, code=302)
    # 失败结果不做长缓存：图床抖动一次不该让这张封面在用户端长期锁死成占位图。
    fallback.headers['Cache-Control'] = 'no-store'
    return fallback


@main_bp.route('/award-book/<int:book_id>/cover')
def award_book_cover(book_id: int):
    """解析获奖图书封面。请求线程只回本地缓存，冷路径回占位图并后台补全。"""
    from threading import Lock

    from ..services.award_book_service import AwardBookService

    book = AwardBookService().get_award_book_by_id(book_id)
    if not book:
        abort(404)
    source_path = (book.cover_local_path or '').strip()
    image_cache = get_service('image_cache_service')
    cached = (
        _send_cached_cover(source_path, max_age=3600)
        if image_cache is None or image_cache.is_cached_file_present(source_path)
        else None
    )
    if cached is not None:
        return cached

    def _prefetch_award_cover(app, prefetch_book_id: int) -> None:
        google_session = None
        try:
            with app.app_context():
                from ..models.database import db
                from ..services.award_book_service import AwardBookService as WorkerAwardBookService
                from ..services.award_cover_sync_service import AwardCoverSyncService
                from ..services.google_books_client import GoogleBooksClient

                try:
                    worker_book = WorkerAwardBookService().get_award_book_by_id(prefetch_book_id)
                    if worker_book is None:
                        return
                    db.session.expunge(worker_book)
                    db.session.rollback()
                    db.session.remove()

                    source = get_google_books_client()
                    google_client = None
                    if source is not None:
                        google_client = GoogleBooksClient(
                            source._api_key,
                            source._base_url,
                            source._timeout,
                            source._cache_ttl,
                            release_cache_session=True,
                        )
                        google_session = google_client._session
                        shared_cache = source._get_cache_service()
                        if shared_cache is not None:
                            google_client._api_cache = shared_cache
                        google_client._key_validated = source._key_validated
                        google_client._key_is_valid = source._key_is_valid

                    sync_service = AwardCoverSyncService(
                        google_client,
                        image_cache=get_service('image_cache_service'),
                    )
                    sync_service._resolver.resolve(worker_book, persist=True, auto_commit=False)

                    current = WorkerAwardBookService().get_award_book_by_id(prefetch_book_id)
                    if current is None:
                        return
                    current.cover_original_url = worker_book.cover_original_url
                    current.cover_local_path = worker_book.cover_local_path
                    db.session.commit()
                except Exception:
                    log_error(
                        ErrorCategory.API_CALL,
                        f'获奖图书封面预取失败 book_id={prefetch_book_id}',
                        level='warning',
                    )
                    try:
                        db.session.rollback()
                    except Exception:
                        pass
                finally:
                    try:
                        db.session.remove()
                    except Exception:
                        pass
        except Exception:
            log_error(
                ErrorCategory.API_CALL,
                f'获奖图书封面预取失败 book_id={prefetch_book_id}',
                level='warning',
            )
        finally:
            try:
                if google_session is not None:
                    google_session.close()
            except Exception:
                pass
            try:
                prefetch = app.extensions.get('award_cover_prefetch')
                if prefetch is not None:
                    with prefetch['lock']:
                        prefetch['pending'].discard(prefetch_book_id)
            except Exception:
                pass

    app = current_app._get_current_object()  # type: ignore[attr-defined]
    state = app.extensions.setdefault('award_cover_prefetch', {'lock': Lock(), 'pending': set()})
    queued = False
    with state['lock']:
        pending = state['pending']
        if book_id not in pending and len(pending) < 32:
            pending.add(book_id)
            queued = True
    if queued:
        try:
            submit_background_task(_prefetch_award_cover, app, book_id)
        except Exception:
            log_error(
                ErrorCategory.API_CALL,
                f'获奖图书封面预取提交失败 book_id={book_id}',
                level='warning',
            )
            with state['lock']:
                state['pending'].discard(book_id)

    response = redirect(url_for('static', filename='default-cover.png'), code=302)
    response.headers['Cache-Control'] = 'no-store'
    return response


@main_bp.route('/awards')
def awards():
    """图书奖项榜单页面（通过 Service 层，含服务端分页）"""
    from ..services.award_book_service import AwardBookService

    award_service = AwardBookService()
    params = _parse_awards_params(request.args)
    context = _load_awards_data(award_service, params)
    context['active_tab'] = 'awards'
    return render_adaptive('awards.html', **context)


def _parse_awards_params(args) -> dict:
    """从请求参数中提取并校验 awards() 所需的查询条件"""
    selected_award = args.get('award', '')
    selected_year = args.get('year', '')
    selected_category = args.get('category', '')
    search_query = args.get('search', '').strip()[:100]
    view_mode = args.get('view', 'grid')
    if view_mode not in ['grid', 'list']:
        view_mode = 'grid'

    try:
        page = max(1, int(args.get('page', '1')))
    except (ValueError, TypeError):
        page = 1
    try:
        per_page = min(max(10, int(args.get('per_page', '24'))), 100)
    except (ValueError, TypeError):
        per_page = 24

    if selected_year:
        try:
            year_int = int(selected_year)
            # 规范为 int，与模板 years（int 列表）比较时 `selected_year == year` 才成立，
            # 否则 '/awards?award=布克奖&year=2026' 会渲染出 year-chip 2026 但
            # #year-select 无选中项（str '2026' != int 2026），再选别的筛选会丢年份。
            selected_year = year_int if 1900 <= year_int <= 2100 else ''
        except (ValueError, TypeError):
            selected_year = ''

    return {
        'selected_award': selected_award,
        'selected_year': selected_year,
        'selected_category': selected_category,
        'search_query': search_query,
        'view_mode': view_mode,
        'page': page,
        'per_page': per_page,
    }


def _available_local_cover(local_path: str | None) -> str:
    """仅在本地缓存文件确实存在时返回其路径，否则返回空串。

    生产（Render 免费层）的临时文件系统会在重启后清空 cache/，而 DB 里的
    cover_local_path 仍指向已消失的文件。模板按 `cover_local_path or
    cover_original_url` 取值，不做这层探测就会让每张封面先白跑一个 404，
    再靠前端回退链救回来。
    """
    path = (local_path or '').strip()
    if not path:
        return ''
    image_cache = get_service('image_cache_service')
    if image_cache and not image_cache.is_cached_file_present(path):
        return ''
    return path


def _shape_award_book(book) -> dict:
    """将 AwardBook ORM 对象塑形为 awards 模板所需的 dict。

    title_en 取原始 DB title 供前端 data-en 使用；若原始 title 是 ISBN 脏数据
    则退回 display_title。title_zh 同理，ISBN 脏数据直接清空。
    """
    from ..models.schemas import AwardBook

    raw_title = (book.title or '').strip()
    title_en = (
        book.display_title or '' if AwardBook._looks_like_isbn(raw_title) else (raw_title or book.display_title or '')
    )

    raw_zh = quick_clean_translation(book.title_zh, 'title')
    title_zh = '' if AwardBook._looks_like_isbn(raw_zh or '') else (raw_zh or '')

    award_wikidata_id = book.award.wikidata_id if book.award else None
    return {
        'id': book.id,
        'title': book.display_title,
        'title_en': title_en,
        'title_zh': title_zh,
        # AwardBook.author 是真实存在的列（如 Penn Cole），此前塑形时整条漏掉，
        # awards 列表/书列的卡片作者行因此恒为空 —— 只补这一个缺失字段，不做任何推测/补齐。
        'author': book.author,
        'description': book.description,
        'description_zh': quick_clean_translation(book.description_zh, 'description'),
        'details': book.details,
        'cover_local_path': _available_local_cover(book.cover_local_path),
        'cover_original_url': book.cover_original_url,
        'isbn13': book.isbn13,
        'isbn10': book.isbn10,
        'publisher': book.publisher,
        'publication_year': book.publication_year,
        'year': book.year,
        'category': book.category,
        'award_name': book.award.name if book.award else '',
        'award_name_en': (book.award.name_en or '') if book.award else '',
        'award_wikidata_id': award_wikidata_id,
        'award_result_kind': award_result_kind(book.category, award_wikidata_id),
        'buy_links': book.buy_links,
    }


def _build_award_sections(award_service, awards_list: list, limit: int = 12) -> list:
    """按奖项分组的精选书列（亚马逊获奖图书页的横向书列区块）。

    仅在无任何筛选条件时调用；每个奖项一次带 limit 的查询，次数受奖项数约束。
    """
    sections: list = []
    for award in awards_list:
        try:
            books, _total = award_service.get_award_books(
                award_id=award.id,
                include_displayable_only=True,
                page=1,
                limit=limit,
            )
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'奖项书列查询失败 award={award.name}: {e}', level='warning')
            continue
        if books:
            sections.append({'award': award, 'books': [_shape_award_book(b) for b in books]})
    return sections


def _load_awards_data(award_service, params: dict) -> dict:
    """加载 awards() 渲染所需的所有数据，返回模板上下文 dict（含分页元信息）"""
    awards_list: list = []
    years: list = []
    categories: list = []
    books_data: list = []
    total_books: int | None = 0
    awards_unavailable = False
    data_load_failed = False
    award_counts_unavailable = False

    try:
        awards_list = award_service.get_all_awards()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'奖项列表查询失败: {e}', exc_info=True)
        awards_list = []
        awards_unavailable = True

    try:
        years = award_service.get_distinct_years()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'年份列表查询失败: {e}', level='warning')
        years = []

    try:
        categories = award_service.get_distinct_categories()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'类别列表查询失败: {e}', level='warning')
        categories = []

    try:
        award_id = None
        if params['selected_award']:
            award = award_service.get_award_by_name(params['selected_award'])
            if award:
                award_id = award.id

        year = int(params['selected_year']) if params['selected_year'] else None
        books, total_books = award_service.get_award_books(
            award_id=award_id,
            year=year,
            category=params['selected_category'] or None,
            keyword=params['search_query'] or None,
            include_displayable_only=True,
            page=params['page'],
            limit=params['per_page'],
        )

        for book in books:
            books_data.append(_shape_award_book(book))

    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'获奖图书数据加载失败: {e}', exc_info=True)
        books_data = []
        total_books = None
        data_load_failed = True

    try:
        book_counts = award_service.get_book_counts_by_award(displayable_only=True)
        for award_item in awards_list:
            award_item.book_count = book_counts.get(award_item.id, 0)
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'奖项计数查询失败: {e}', exc_info=True)
        award_counts_unavailable = True
        for award_item in awards_list:
            award_item.book_count = None

    per_page = params['per_page']
    page = params['page']
    if total_books is None:
        total_pages = None
    else:
        total_pages = max(1, (total_books + per_page - 1) // per_page) if total_books else 1

    is_browsing = not (
        params['selected_award'] or params['selected_year'] or params['selected_category'] or params['search_query']
    )
    award_sections = (
        [] if data_load_failed else (_build_award_sections(award_service, awards_list) if is_browsing else [])
    )

    return {
        'awards': awards_list,
        'books': books_data,
        'award_sections': award_sections,
        'years': years,
        'categories': categories,
        'selected_award': params['selected_award'],
        'selected_year': params['selected_year'] if params['selected_year'] else None,
        'selected_category': params['selected_category'] if params['selected_category'] else None,
        'search_query': params['search_query'],
        'view_mode': params['view_mode'],
        'total_books': total_books,
        'awards_unavailable': awards_unavailable,
        'data_load_failed': data_load_failed,
        'award_counts_unavailable': award_counts_unavailable,
        'page': page,
        'per_page': per_page,
        'total_pages': total_pages,
        'has_prev': page > 1,
        'has_next': total_pages is not None and page < total_pages,
    }


RANKING_TABS = ('cross', 'longevity', 'overlooked', 'publishers')
# 遗珠榜只看最近若干个年度的获奖记录：更早的获奖书早已离开畅销榜是常态，不构成"遗珠"
OVERLOOKED_YEAR_SPAN = 3
OVERLOOKED_AWARD_BOOKS_PER_YEAR = 300
PUBLISHER_LEADERBOARD_LIMIT = 30
LONGEVITY_LIMIT = 20


def _load_recent_award_books(award_service, years: list[int], unavailable_years: list[int] | None = None) -> list[dict]:
    """逐年取可展示的获奖图书；不改 AwardBookService，避免影响其查询数回归测试。"""
    from ..models.schemas import AwardBook

    records: list[dict] = []
    for year in years:
        try:
            books, _total = award_service.get_award_books(
                year=year,
                include_displayable_only=True,
                page=1,
                limit=OVERLOOKED_AWARD_BOOKS_PER_YEAR,
            )
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'遗珠榜获奖数据加载失败 year={year}: {e}', level='warning')
            if unavailable_years is not None:
                unavailable_years.append(year)
            continue
        for book in books:
            raw_zh = quick_clean_translation(book.title_zh, 'title')
            award_wikidata_id = book.award.wikidata_id if book.award else None
            records.append(
                {
                    'id': book.id,
                    'title': book.display_title,
                    'title_zh': '' if AwardBook._looks_like_isbn(raw_zh or '') else (raw_zh or ''),
                    'author': book.author,
                    'publisher': book.publisher,
                    'isbn13': book.isbn13,
                    'year': book.year,
                    'category': book.category,
                    'cover_local_path': _available_local_cover(book.cover_local_path),
                    'cover_original_url': book.cover_original_url,
                    'award_name': book.award.name if book.award else '',
                    'award_name_en': book.award.name_en if book.award else '',
                    'award_wikidata_id': award_wikidata_id,
                    'award_result_kind': award_result_kind(book.category, award_wikidata_id),
                }
            )
    return records


@main_bp.route('/rankings')
def rankings():
    """派生榜单：跨榜现象级 / 长销常青榜 / 遗珠榜 / 厂牌榜，全部由现有数据二次加工"""
    from datetime import UTC, datetime

    from ..services.award_book_service import AwardBookService
    from ..services.derived_lists_service import (
        build_cross_list_entries,
        build_longevity_entries,
        build_overlooked_entries,
        build_publisher_entries,
    )

    tab = request.args.get('tab', 'cross')
    if tab not in RANKING_TABS:
        tab = 'cross'

    categories = current_app.config['CATEGORIES']
    books_by_category, nyt_failed_categories = _fetch_all_category_books_with_status(categories, cached_only=True)

    cross_entries = [entry.to_dict() for entry in build_cross_list_entries(books_by_category)]
    longevity_entries = [entry.to_dict() for entry in build_longevity_entries(books_by_category, limit=LONGEVITY_LIMIT)]
    publisher_entries = [
        entry.to_dict() for entry in build_publisher_entries(books_by_category, limit=PUBLISHER_LEADERBOARD_LIMIT)
    ]

    # audit11：把聚合榜条目指回已知来源书详情 /book/<source_index>?category=source_category。
    # 取该书在各分类榜中名次最好的那条记录；source_index = rank - 1 与首页跨分类搜索
    # (_search_all_categories) 的 0-based 索引口径一致。无需新的跨库匹配系统。
    def _attach_source(entry: dict) -> dict:
        listings = entry.get('listings') or []
        if listings:
            best = min(listings, key=lambda item: int(item.get('rank') or 999))
            entry['source_category'] = best.get('category_id', '')
            entry['source_index'] = max(0, (int(best.get('rank') or 1) - 1))
        else:
            entry['source_category'] = ''
            entry['source_index'] = 0
        return entry

    for entry in cross_entries:
        _attach_source(entry)
    for entry in longevity_entries:
        _attach_source(entry)

    current_year = datetime.now(UTC).year
    award_years = list(range(current_year, current_year - OVERLOOKED_YEAR_SPAN, -1))
    unavailable_years: list[int] = []
    overlooked_entries: list[dict[str, Any]] = []
    if tab == 'overlooked':
        award_books = _load_recent_award_books(AwardBookService(), award_years, unavailable_years)
        overlooked_entries = [entry.to_dict() for entry in build_overlooked_entries(award_books, books_by_category)]

    book_service = get_service('book_service')
    update_time = book_service.get_latest_cache_time() if book_service else None

    return render_adaptive(
        'rankings.html',
        tab=tab,
        cross_entries=cross_entries,
        longevity_entries=longevity_entries,
        overlooked_entries=overlooked_entries,
        publisher_entries=publisher_entries,
        award_years=award_years,
        category_count=len(categories),
        category_names_en=current_app.config.get('CATEGORY_NAMES_EN', {}),
        update_time=update_time,
        rankings_nyt_unavailable_count=len(nyt_failed_categories),
        rankings_awards_unavailable=bool(unavailable_years),
        rankings_overlooked_loaded=(tab == 'overlooked'),
        active_tab='rankings',
    )


@main_bp.route('/new-books')
def new_books():
    """新书速递页面"""
    params = _parse_new_books_params(request.args)
    modules = get_new_book_modules()
    context = _load_new_books_data(modules, params)
    return render_adaptive('new_books.html', **context)


def _parse_new_books_params(args) -> dict:
    """解析 new_books() 的查询参数（含安全的数值钳制）"""
    selected_publisher_raw = args.get('publisher', '')
    selected_publisher = (
        int(selected_publisher_raw) if selected_publisher_raw and selected_publisher_raw.isdigit() else None
    )
    # audit08：把旧的原生英文分类 URL（如 ?category=Health & Fitness）归一到规范显示键，
    # 让下拉 option 选中规范分类、chip 显示规范名；查询仍经 _category_alias_in_set 展开
    # 到完整别名组，命中同一批记录（不改写存量数据）。
    selected_category = canonicalize_category(args.get('category', ''))

    try:
        # 默认 30 天：维护者决议的"新书"标准（出版 30 天内），与 API 默认一致
        selected_days = min(max(1, int(args.get('days', '30'))), 365)
    except (ValueError, TypeError):
        selected_days = 30

    search_query = args.get('search', '').strip()[:100]

    try:
        page = min(max(1, int(args.get('page', '1'))), 10000)
    except (ValueError, TypeError):
        page = 1

    view_mode = args.get('view', 'grid')
    if view_mode not in ['grid', 'list']:
        view_mode = 'grid'

    raw_publication_status = args.get('publication_status', 'all')
    selected_publication_status = 'all' if raw_publication_status is None else str(raw_publication_status).strip()
    if selected_publication_status not in ('all', 'published', 'upcoming', 'pending'):
        selected_publication_status = 'all'

    return {
        'selected_publisher': selected_publisher,
        'selected_category': selected_category,
        'selected_days': selected_days,
        'search_query': search_query,
        'page': page,
        'per_page': 20,
        'view_mode': view_mode,
        'selected_publication_status': selected_publication_status,
    }


def _load_new_books_data(modules, params: dict) -> dict:
    """加载 new_books() 渲染所需数据，每段查询独立降级"""
    try:
        get_sync_request_gate().seed_static_data(modules.sync_engine)
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'新书静态数据兜底初始化失败: {e}', level='warning')

    publishers_unavailable = False
    try:
        publishers = modules.publisher_manager.get_publishers(active_only=True)
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'获取出版社列表失败: {e}', level='warning')
        publishers = []
        publishers_unavailable = True

    publisher_counts_unavailable = False
    try:
        publisher_book_counts = modules.publisher_manager.get_publisher_book_counts()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'获取出版社图书计数失败: {e}')
        publisher_book_counts = None
        publisher_counts_unavailable = True

    try:
        categories = modules.query_service.get_categories()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'获取分类列表失败: {e}', level='warning')
        categories = []

    stats_unavailable = False
    try:
        stats = modules.query_service.get_statistics()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'获取统计数据失败: {e}', level='warning')
        stats = None
        stats_unavailable = True

    page = params['page']
    per_page = params['per_page']
    selected_publisher = params['selected_publisher']
    selected_category = params['selected_category']
    selected_days = params['selected_days']
    search_query = params['search_query']
    selected_publication_status = params.get('selected_publication_status', 'all')

    data_load_failed = False
    try:
        if search_query:
            books, total = modules.query_service.search_books(
                search_query,
                page,
                per_page,
                publisher_id=selected_publisher,
                category=selected_category if selected_category else None,
                days=selected_days,
                publication_status=selected_publication_status,
            )
        else:
            books, total = modules.query_service.get_new_books(
                publisher_id=selected_publisher,
                category=selected_category if selected_category else None,
                days=selected_days,
                page=page,
                per_page=per_page,
                publication_status=selected_publication_status,
            )
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'获取书籍数据失败: {e}', level='warning')
        books, total = [], None
        data_load_failed = True

    total_pages = None if total is None else (total + per_page - 1) // per_page if per_page > 0 else 0

    publisher_sections: list = []
    publisher_sections_unavailable = False
    try:
        publisher_sections = _build_new_book_publisher_sections(
            modules,
            publishers,
            publisher_book_counts,
            selected_days,
            publisher_id=selected_publisher,
            category=selected_category if selected_category else None,
            search=search_query,
            publication_status=selected_publication_status,
        )
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'新书出版社书列加载失败: {e}', level='warning')
        publisher_sections = []
        publisher_sections_unavailable = True

    return {
        'publishers': publishers,
        'publishers_unavailable': publishers_unavailable,
        'publisher_kind': {
            pub.id: ('provider' if pub.crawler_class in _ABOUT_SOURCE_CRAWLERS else 'publisher') for pub in publishers
        },
        'publisher_book_counts': publisher_book_counts,
        'publisher_sections': publisher_sections,
        'publisher_sections_unavailable': publisher_sections_unavailable,
        'categories': categories,
        'books': books,
        'stats': stats,
        # 英文别名 → 规范中文显示名（由 book_labels 从 publisher_data 的
        # CATEGORY_EN_TO_ZH 导出）。AJAX 重绘 chip/分类标签时复用它，
        # 前端不再另抄一张会漂移的部分映射表。
        'category_alias_labels': category_alias_labels(),
        # publisher id → {'zh': ..., 'en': ...}，由 ORM 的 name/name_en 两列导出。
        # 前端 chip / 下拉框 / 精选书列标签都按**当前运行时语言**取值，因此这里必须
        # 同时给出两侧，不能把 SSR 那一刻的 locale 冻结进映射。
        'publisher_labels': {pub.id: publisher_labels(pub.name, pub.name_en) for pub in publishers},
        'selected_publisher': selected_publisher,
        'selected_category': selected_category,
        'selected_days': selected_days,
        'search_query': search_query,
        'view_mode': params['view_mode'],
        'page': page,
        'total': total,
        'total_pages': total_pages,
        'per_page': per_page,
        'selected_publication_status': selected_publication_status,
        'data_load_failed': data_load_failed,
        'stats_unavailable': stats_unavailable,
        'publisher_counts_unavailable': publisher_counts_unavailable,
        # audit10：日期窗口语义——过去 selected_days 天已出版，加未来 14 天预告窗口。
        # 与 query_service._apply_publication_window 的 future_grace_date 保持一致，
        # 供模板把"全库收录总量"与"当前筛选结果"以及窗口口径讲清楚。
        'future_preview_days': 14,
    }


@main_bp.route('/favicon.ico')
def favicon():
    """为浏览器根路径 favicon 请求提供重定向"""
    return send_from_directory(
        current_app.static_folder or current_app.root_path + '/static',
        'favicon.ico',
        mimetype='image/vnd.microsoft.icon',
    )


@main_bp.route('/openapi.json')
def openapi_spec():
    """机器可读 OpenAPI 3.1 规范（ROADMAP #1）"""
    if not current_app.config.get('PUBLIC_API_ENABLED', False):
        return Response(status=404)
    return send_from_directory(
        current_app.static_folder or current_app.root_path + '/static',
        'openapi.json',
        mimetype='application/json',
    )


_ABOUT_SOURCE_CRAWLERS = frozenset({'GoogleBooksCrawler', 'OpenLibraryCrawler'})


@main_bp.route('/about')
def about():
    """关于我们页面"""
    nyt_category_count = len(current_app.config['CATEGORIES'])
    publisher_count = None
    source_count = None
    try:
        publishers = get_new_book_modules().publisher_manager.get_publishers(active_only=True)
        source_count = sum(1 for row in publishers if row.crawler_class in _ABOUT_SOURCE_CRAWLERS)
        publisher_count = len(publishers) - source_count
    except Exception as e:
        logger.warning('关于页出版社统计不可用: %s', e)
    return render_adaptive(
        'about.html',
        about_stats={
            'nyt_category_count': nyt_category_count,
            'publisher_count': publisher_count,
            'source_count': source_count,
        },
    )


def _resolve_new_books_publisher_ids(publishers_data: list[dict], db_publishers: list) -> dict[str, int]:
    """把出版社目录条目映射到新书速递数据库对应出版社的 id（仅对已抓取入库的出版社生效）。

    目录条目可用可选字段 sync_name_en 声明与 DB 出版社的关联键（名称写法不一致时），
    缺省回退到 name_en 精确匹配。
    """
    id_by_db_name_en = {pub.name_en: pub.id for pub in db_publishers}
    result: dict[str, int] = {}
    for cat in publishers_data:
        for pub in cat['publishers']:
            name_en = pub.get('name_en', '')
            db_name_en = pub.get('sync_name_en', name_en)
            pub_id = id_by_db_name_en.get(db_name_en)
            if pub_id is not None:
                result[name_en] = pub_id
    return result


def _build_publisher_sections(publishers_data: list, publisher_ids: dict, modules, limit: int = 8) -> list:
    """按出版社分类聚合的最近新书书列。

    一次 get_new_books 查询 + Python 侧按 publisher_id 分桶，避免逐出版社发查询；
    窗口沿用新书链路统一的 30 天口径，某分类 30 天内无新书则不出该栏。
    """
    category_index_by_id: dict[int, int] = {}
    for idx, cat in enumerate(publishers_data):
        for pub in cat['publishers']:
            pid = publisher_ids.get(pub['name_en'])
            if pid is not None:
                category_index_by_id[pid] = idx
    if not category_index_by_id:
        return []

    books, _total = modules.query_service.get_new_books(days=30, page=1, per_page=200)

    buckets: dict[int, list] = defaultdict(list)
    for book in books:
        cat_idx = category_index_by_id.get(book.publisher_id)
        if cat_idx is None or len(buckets[cat_idx]) >= limit:
            continue
        buckets[cat_idx].append(book)

    return [
        {
            'category': cat['category'],
            # 英文页按 locale 取 category_en（见 templates/publishers.html）
            'category_en': cat.get('category_en', cat['category']),
            'index': i + 1,
            'books': buckets[i],
        }
        for i, cat in enumerate(publishers_data)
        if buckets.get(i)
    ]


def _build_new_book_publisher_sections(
    modules,
    publishers: list,
    publisher_book_counts: dict | None,
    days: int,
    limit: int = 8,
    max_sections: int = 6,
    *,
    publisher_id=None,
    category=None,
    search: str = '',
    publication_status: str = 'all',
) -> list:
    """按出版社聚合的新书书列。

    与主列表同一筛选做一次查询，再按活跃出版社分桶。排序用该筛选桶的完整本数，
    截断栏数与每栏本数发生在排序之后。publisher_book_counts 只为旧签名保留。
    """
    del publisher_book_counts
    if not publishers:
        return []

    if search:
        books, _total = modules.query_service.search_books(
            search,
            1,
            300,
            publisher_id=publisher_id,
            category=category,
            days=days,
            publication_status=publication_status,
        )
    else:
        books, _total = modules.query_service.get_new_books(
            publisher_id=publisher_id,
            category=category,
            days=days,
            page=1,
            per_page=300,
            publication_status=publication_status,
        )

    active = {p.id: p for p in publishers}
    buckets: dict[int, list] = defaultdict(list)
    for book in books:
        if book.publisher_id in active:
            buckets[book.publisher_id].append(book)

    ranked = sorted(
        (p for p in publishers if buckets.get(p.id)),
        key=lambda p: len(buckets[p.id]),
        reverse=True,
    )[:max_sections]
    return [{'publisher': p, 'books': buckets[p.id][:limit]} for p in ranked]


@main_bp.route('/publishers')
def publishers():
    """出版社导航页面"""
    total_publishers = sum(len(cat['publishers']) for cat in PUBLISHERS_DATA)
    publisher_sections: list = []

    try:
        modules = get_new_book_modules()
        new_books_publisher_ids = _resolve_new_books_publisher_ids(
            PUBLISHERS_DATA, modules.publisher_manager.get_publishers(active_only=True)
        )
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'出版社跳转链接匹配失败: {e}', level='warning')
        new_books_publisher_ids = {}
        modules = None

    if modules and new_books_publisher_ids:
        try:
            publisher_sections = _build_publisher_sections(PUBLISHERS_DATA, new_books_publisher_ids, modules)
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'出版社新书书列加载失败: {e}', level='warning')

    return render_adaptive(
        'publishers.html',
        publishers_data=PUBLISHERS_DATA,
        publisher_sections=publisher_sections,
        total_publishers=total_publishers,
        new_books_publisher_ids=new_books_publisher_ids,
        active_tab='publisher',
    )


@main_bp.route('/cache-management')
def cache_management():
    """翻译缓存管理页面"""
    return render_template('cache_management.html')


@main_bp.route('/analytics')
def analytics_dashboard():
    """数据统计仪表盘"""
    return render_template('analytics_dashboard.html')


@main_bp.route('/new-book/<int:book_id>')
def new_book_detail(book_id):
    """新书详情页（异步翻译，不阻塞响应）"""
    back_url = safe_return_path(request.args.get('return_to'), '/new-books')
    modules = get_new_book_modules()
    try:
        book = modules.query_service.get_book(book_id)
    except Exception:
        log_error(
            ErrorCategory.DB_QUERY,
            f'新书详情加载失败 book_id={book_id}',
            exc_info=True,
        )
        return render_adaptive(
            'error.html',
            message='书籍暂时无法加载，请稍后再试',
            back_url=back_url,
        ), 500

    if not book:
        return render_adaptive('error.html', message='书籍不存在', back_url=back_url), 404

    if not book.title_zh or not book.description_zh:
        translation_service = get_service('translation_service')
        if translation_service:
            # 工作线程没有请求上下文，必须先取 app 对象再在线程里 push：db.session 是绑定
            # app context 的 scoped session，不 push 就 "Working outside of application
            # context"，并被 pipeline 的 except 记成 warning —— 后台中文补齐从未真正执行。
            app_obj = current_app._get_current_object()  # type: ignore[attr-defined]

            def translate_book_async():
                with app_obj.app_context():
                    modules.translation_pipeline.translate_book_background(book_id, translation_service)

            submit_background_task(translate_book_async)

    return render_adaptive('new_book_detail.html', book=book, back_url=back_url)


def _parse_award_buy_links(raw: Any) -> list[dict[str, str]]:
    """把 ``AwardBook.buy_links``（裸 JSON 文本，也可能是已解析列表）整理成模板可迭代的列表。

    - 接受已是 list 的情况（调用方/测试可能已解析）与 JSON 文本两种情况；
    - JSON 非法、不是 list、或元素不是 dict 时一律返回空列表，绝不抛异常；
    - 只保留 ``url`` 为**带主机名的** http(s) 地址、且 ``name`` 非空（缺失时回退
      本地化「购买」）的条目 —— 避免渲染出空 href / `https://` 这类无主机地址 /
      javascript: 之类的无效链接；
    - 纯视图层处理：**不改写** ORM 原始列，不做模型/迁移变更。
    """
    import json
    from urllib.parse import urlsplit

    from flask_babel import gettext as _gettext

    items: Any = raw
    if isinstance(raw, str):
        try:
            items = json.loads(raw) if raw.strip() else []
        except (ValueError, TypeError):
            return []
    if isinstance(items, dict):
        # 某些历史写入形态是 {'amazon': 'https://...'} 的映射，同样按名称+URL 展开。
        items = [{'name': key, 'url': value} for key, value in items.items()]
    if not isinstance(items, list):
        return []

    links: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get('url') or '').strip()
        if not url.lower().startswith(('http://', 'https://')):
            continue
        # 主机名是必要条件：`https://` / `https:///path` 解析出的 netloc 为空，
        # 渲染出来就是一条点了没反应的死链。用标准库解析，不做字符串猜测。
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme.lower() not in ('http', 'https') or not parts.netloc:
            continue
        name = str(item.get('name') or '').strip() or _gettext('购买')
        links.append({'name': name, 'url': url})
    return links


@main_bp.route('/award-book/<int:book_id>')
def award_book_detail(book_id):
    """获奖图书详情（通过 Service 层）"""
    raw_return = request.args.get('return_to', '')
    try:
        parsed_return = urlsplit(raw_return)
        nested_award_return = bool(
            re.fullmatch(r'/award-book/\d+', parsed_return.path)
            and 'return_to' in parse_qs(parsed_return.query, keep_blank_values=True)
        )
    except ValueError:
        nested_award_return = False
    if nested_award_return:
        forwarded = request.headers.get('X-Forwarded-For', '')[:1024].split(',')[-4:]
        forwarded_ips = ','.join(ip for ip in (_safe_ip_text(value) for value in forwarded) if ip != '-') or '-'
        logger.warning(
            'Nested award-book return path: remote_ip=%s reported_cf_ip=%s reported_forwarded=%s',
            _safe_ip_text(request.remote_addr),
            _safe_ip_text(request.headers.get('CF-Connecting-IP')),
            forwarded_ips,
        )
        lang = request.args.get('lang')
        target = url_for('main.award_book_detail', book_id=book_id, lang=lang if lang in ('zh', 'en') else None)
        response = make_response(f'<a href="{escape(target)}" rel="nofollow">查看图书 / View book</a>', 410)
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        response.headers['Cache-Control'] = 'no-store'
        return response

    from ..models.schemas import AwardBook
    from ..services.award_book_service import AwardBookService

    back_url = safe_return_path(request.args.get('return_to'), '/awards')
    award_service = AwardBookService()
    try:
        book = award_service.get_award_book_by_id(book_id)
    except Exception:
        log_error(
            ErrorCategory.DB_QUERY,
            f'获奖图书详情加载失败 book_id={book_id}',
            exc_info=True,
        )
        return render_adaptive(
            'error.html',
            message='获奖图书暂时无法加载，请稍后再试',
            back_url=back_url,
        ), 500

    if book:
        if not book.is_displayable:
            return render_adaptive(
                'error.html',
                message='该获奖图书已下架',
                back_url=back_url,
            ), 404

        # 清理 title 字段中的 ISBN 脏数据
        raw_title = (book.title or '').strip()
        safe_title_en = '' if AwardBook._looks_like_isbn(raw_title) else raw_title

        raw_zh = quick_clean_translation(book.title_zh, 'title')
        safe_title_zh = '' if AwardBook._looks_like_isbn(raw_zh or '') else (raw_zh or '')

        # 兜底：如果两个字段都是 ISBN，使用 display_title
        display_title = book.display_title
        if not safe_title_en and not safe_title_zh:
            safe_title_en = display_title
            safe_title_zh = display_title

        # 书名按 locale 择一，必须在视图层算：展示位有 8 个（<title>/og/twitter/面包屑/
        # JSON-LD name+h1+h2），分属不同 block，而 Jinja 的 {% set %} 不跨 block —— 移动端
        # structured_data 块里的 display_title 正是因此一直是 Undefined，JSON-LD 的 "name"
        # 渲染成空串。
        en_title = safe_title_en or display_title
        zh_title = safe_title_zh or safe_title_en
        if str(get_locale() or 'zh').startswith('en'):
            shown_title, other_title = en_title or zh_title, zh_title
            shown_desc = book.description or book.description_zh
        else:
            shown_title, other_title = zh_title or en_title, en_title
            shown_desc = book.description_zh or book.description

        # 购买链接：AwardBook.buy_links 是**裸 JSON 文本列**（模型上没有解析器），模板
        # 直接迭代会把字符串逐字符当成 link，于是 href 成为单个字符（空/无效 href）。
        # 这里只在**视图内**解析成列表传给模板，绝不改写 ORM 原始列（无 schema/迁移）。
        buy_links = _parse_award_buy_links(book.buy_links)

        try:
            recommendation_service = get_or_create_recommendation_service()
            related_books = recommendation_service.get_similarity_recommendations(book_id=book.id).get(
                'recommendations', []
            )
        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'相关获奖图书推荐加载失败 book_id={book_id}: {e}', level='warning')
            related_books = []

        return render_adaptive(
            'award_book_detail.html',
            book=book,
            safe_title_en=en_title,
            safe_title_zh=zh_title,
            shown_title=shown_title,
            other_title=other_title,
            shown_desc=shown_desc,
            buy_links=buy_links,
            related_books=related_books,
            back_url=back_url,
        )
    else:
        return render_adaptive('error.html', message='书籍不存在', back_url=back_url), 404


@main_bp.app_template_filter('source_isbn')
def _source_isbn(*values: object) -> str | None:
    for value in values:
        if isbn := normalize_ranking_isbn(value):
            return isbn
    return None


def _resolve_ranked_book(
    category: str, book_index: int, raw_isbn: str | None, source_id: str | None = None
) -> tuple[dict[str, Any] | None, int | None, str | None]:
    """Resolve an ISBN against the ranking and saved metadata, or an old URL by position."""
    source_isbn = _source_isbn(raw_isbn)
    if (raw_isbn is not None and source_isbn is None) or (source_id is not None and not source_id.strip()):
        return None, None, None

    books_data: list = []
    ranking_error = None
    try:
        if source_isbn or source_id:
            books_data, _ = _get_books_for_category(category, cached_only=True, report_failures=True)
        else:
            books_data, _ = _get_books_for_category(category)
    except ExternalAPIError as e:
        e.log()
        ranking_error = '榜单暂时无法加载，请稍后再试'
    except Exception as exc:
        error_category = (
            ErrorCategory.DB_QUERY if type(exc).__module__.startswith('sqlalchemy') else ErrorCategory.API_CALL
        )
        log_error(
            error_category,
            f'分类榜单加载失败 category={category}: {exc}',
            exc_info=True,
        )
        ranking_error = '书籍暂时无法加载，请稍后再试'

    if source_isbn is None:
        if source_id is not None:
            for index, entry in enumerate(books_data):
                book_id = entry.get('id')
                if isinstance(book_id, str) and book_id.strip() == source_id:
                    return entry.copy(), index, None
            return None, None, ranking_error
        if 0 <= book_index < len(books_data):
            return books_data[book_index].copy(), book_index, None
        return None, None, ranking_error

    for index, entry in enumerate(books_data):
        if source_isbn in (_source_isbn(entry.get('isbn13')), _source_isbn(entry.get('isbn10'))):
            return entry.copy(), index, None
    try:
        return get_saved_book_details(source_isbn), None, ranking_error
    except SQLAlchemyError as exc:
        log_error(ErrorCategory.DB_QUERY, f'读取图书详情失败 ISBN {source_isbn}: {exc}', exc_info=True)
        return None, None, '书籍暂时无法加载，请稍后再试'


@main_bp.route('/book/<int:book_index>')
def book_detail(book_index: int):
    """书籍详情页（集成 Google Books API 获取详细信息）"""
    categories = current_app.config['CATEGORIES']
    default_category = next(iter(categories.keys()))
    category = request.args.get('category', default_category)
    if category not in categories:
        category = default_category
    back_url = safe_return_path(request.args.get('return_to'), '/')
    book, ranked_index, ranking_error = _resolve_ranked_book(
        category, book_index, request.args.get('source_isbn'), request.args.get('source_id')
    )

    if book is None:
        if ranking_error:
            return render_adaptive('error.html', message=ranking_error, back_url=back_url), 500
        return render_adaptive('error.html', message='书籍不存在', back_url=back_url), 404

    if ranked_index is not None:
        isbn = _source_isbn(book.get('isbn13'), book.get('isbn10'))
        if isbn:
            enrich_book_details(book, isbn)
            merge_or_translate_book(book, isbn)

    book['description'] = strip_placeholder(book.get('description'))
    book['details'] = strip_placeholder(book.get('details'))
    book['description_zh'] = strip_placeholder(book.get('description_zh'))
    book['details_zh'] = strip_placeholder(book.get('details_zh'))

    return render_adaptive(
        'book_detail.html',
        book=book,
        book_index=ranked_index,
        category=category,
        categories=categories,
        category_names_en=current_app.config.get('CATEGORY_NAMES_EN', {}),
        back_url=back_url,
        active_tab='home',
    )


@main_bp.route('/profile')
def profile():
    """个人中心 - 收藏与搜索历史（移动端优先，匿名会话）"""
    from sqlalchemy import or_

    from ..models.database import db
    from ..models.new_book import NewBook
    from ..models.schemas import AwardBook, BookMetadata
    from ..services.new_book.query_service import NewBookQueryService
    from ..services.user_service import UserService
    from .api import get_session_id

    def _real_title(*candidates: object) -> str:
        for value in candidates:
            if not isinstance(value, str):
                continue
            text = value.strip()
            if not text or AwardBook._looks_like_isbn(text) or not strip_placeholder(text):
                continue
            return text
        return ''

    def _zh_title(*candidates: object) -> str:
        for value in candidates:
            if not isinstance(value, str):
                continue
            text = value.strip()
            if not text or AwardBook._looks_like_isbn(text) or not strip_placeholder(text):
                continue
            cleaned = quick_clean_translation(text, 'title')
            cleaned_text = cleaned.strip() if isinstance(cleaned, str) else ''
            if not cleaned_text or AwardBook._looks_like_isbn(cleaned_text) or not strip_placeholder(cleaned_text):
                continue
            return cleaned_text
        return ''

    def _nonblank(value: object) -> str:
        if not isinstance(value, str):
            return ''
        return value.strip()

    session_id = get_session_id()
    service = UserService()
    favorites = service.get_favorites(session_id)
    search_history = service.get_search_history(session_id, limit=10)

    unique_isbns: list[str] = []
    seen_isbns: set[str] = set()
    for fav in favorites:
        raw_isbn = fav.get('isbn') or ''
        if raw_isbn and raw_isbn not in seen_isbns:
            seen_isbns.add(raw_isbn)
            unique_isbns.append(raw_isbn)

    meta_by_isbn: dict[str, BookMetadata] = {}
    award_by_isbn: dict[str, AwardBook] = {}
    new_by_isbn: dict[str, NewBook] = {}
    if unique_isbns:
        for loaded_meta in (
            db.session.query(BookMetadata)
            .filter(BookMetadata.isbn.in_(unique_isbns))  # type: ignore[union-attr]
            .all()
        ):
            isbn_key = loaded_meta.isbn
            if isbn_key and isbn_key not in meta_by_isbn:
                meta_by_isbn[isbn_key] = loaded_meta

        for loaded_award in (
            db.session.query(AwardBook)
            .filter(
                or_(
                    AwardBook.isbn13.in_(unique_isbns),  # type: ignore[union-attr]
                    AwardBook.isbn10.in_(unique_isbns),  # type: ignore[union-attr]
                ),
                AwardBook.is_displayable.is_(True),  # type: ignore[union-attr]
            )
            .order_by(AwardBook.id.asc())  # type: ignore[union-attr]
            .all()
        ):
            for isbn_key in (loaded_award.isbn13, loaded_award.isbn10):
                if isbn_key and isbn_key not in award_by_isbn:
                    award_by_isbn[isbn_key] = loaded_award

        new_query = NewBookQueryService._exclude_hidden_site_primary_books(
            db.session.query(NewBook).filter(
                or_(
                    NewBook.isbn13.in_(unique_isbns),  # type: ignore[union-attr]
                    NewBook.isbn10.in_(unique_isbns),  # type: ignore[union-attr]
                ),
                NewBook.is_displayable.is_(True),  # type: ignore[attr-defined]
            )
        )
        for new_row in new_query.order_by(NewBook.id.asc()).all():  # type: ignore[attr-defined]
            for isbn_key in (new_row.isbn13, new_row.isbn10):
                if isbn_key and isbn_key not in new_by_isbn:
                    new_by_isbn[isbn_key] = new_row

    locale = str(get_locale() or 'zh')
    profile_return = url_for('main.profile', lang=locale)
    for fav in favorites:
        raw_isbn = fav.get('isbn') or ''
        meta = meta_by_isbn.get(raw_isbn)
        award = award_by_isbn.get(raw_isbn)
        new_row = new_by_isbn.get(raw_isbn)

        title_en = _real_title(meta.title) if meta is not None else ''
        if not title_en and award is not None:
            title_en = _real_title(award.title)
        if not title_en and new_row is not None:
            title_en = _real_title(new_row.title)
        if not title_en:
            title_en = raw_isbn

        title_zh = _zh_title(meta.title_zh) if meta is not None else ''
        if not title_zh and award is not None:
            title_zh = _zh_title(award.title_zh)
        if not title_zh and new_row is not None:
            title_zh = _zh_title(new_row.title_zh)

        author = _nonblank(meta.author) if meta is not None else ''
        if not author and award is not None:
            author = _nonblank(award.author)
        if not author and new_row is not None:
            author = _nonblank(new_row.author)

        fav['title_en'] = title_en
        fav['title_zh'] = title_zh
        fav['author'] = author
        fav['title'] = title_en if locale == 'en' else (title_zh or title_en)
        if award is not None:
            fav['detail_url'] = url_for(
                'main.award_book_detail',
                book_id=award.id,
                lang=locale,
                return_to=profile_return,
            )
        elif new_row is not None:
            fav['detail_url'] = url_for(
                'main.new_book_detail',
                book_id=new_row.id,
                lang=locale,
                return_to=profile_return,
            )
        else:
            fav['detail_url'] = url_for('main.index', search=raw_isbn, lang=locale)

    return render_adaptive(
        'profile.html',
        favorites=favorites,
        search_history=search_history,
        session_id=session_id,
        active_tab='profile',
    )


@main_bp.route('/search')
def search_page():
    """移动端搜索入口页（桌面端重定向到首页）"""
    from ..utils.device_detect import is_mobile

    if not is_mobile():
        return redirect('/')
    return render_template('mobile/search.html', active_tab='search')


@main_bp.route('/api/book-details')
@handle_api_errors
def book_details_api():
    """获取书籍详细信息 API"""
    book_index = request.args.get('book_index', type=int)
    isbn = request.args.get('isbn')
    category = request.args.get('category')

    if book_index is None or not isbn:
        return APIResponse.error('缺少必要参数: book_index 和 isbn', 400)

    if book_index < 0:
        return APIResponse.error('书籍不存在', 404)
    book, _, ranking_error = _resolve_ranked_book(category or '', book_index, isbn)
    if book is None:
        if ranking_error:
            return APIResponse.error(ranking_error, 500)
        return APIResponse.error('书籍不存在', 404)

    # 占位串（'No detailed description available.' 等）不是内容：不归一化就会把
    # 「没有详情」当成详情下发给前端。归一化后回退到简介，再回退到空态文案。
    details = strip_placeholder(book.get('details')) or strip_placeholder(book.get('description')) or '暂无详细介绍'

    return APIResponse.success(data={'details': details})


@main_bp.route('/api/category-books')
@handle_api_errors
def api_category_books():
    """AJAX获取分类图书列表"""
    categories = current_app.config['CATEGORIES']
    category = request.args.get('category', next(iter(categories.keys())))

    if category not in categories:
        return APIResponse.error('无效的分类', 400)

    books_data = []
    update_time = None

    try:
        book_service = get_service('book_service')
        if book_service:
            try:
                books = book_service.get_books_by_category(category)
                if books:
                    books_data = [_ranking_book_data(book) for book in books]
                    update_time = book_service.get_cache_time(category)
            except Exception as e:
                log_error(ErrorCategory.API_CALL, f'获取分类 {category} 图书失败: {e}', exc_info=True)
                # 降级返回空列表，前端会显示空状态
                books_data = []
    except Exception as e:
        log_error(ErrorCategory.API_CALL, f'图书服务不可用: {e}', exc_info=True)

    return APIResponse.success(
        data={
            'books': ranking_cards(books_data) if request.args.get('view') == 'cards' else books_data,
            'category': category,
            'update_time': update_time,
            'update_frequency': get_category_update_frequency(category),
            'list_published_date': _get_list_published_date(books_data),
        }
    )


def _group_reports_by_month(reports: list) -> list:
    """按月份倒序分组周报，供列表页的月度书列区块使用。

    report_date 为空的脏记录直接跳过，避免分组时抛异常拖垮整页。
    """
    groups: dict[tuple[int, int], list] = {}
    for report in reports:
        report_date = getattr(report, 'report_date', None)
        if not report_date:
            continue
        groups.setdefault((report_date.year, report_date.month), []).append(report)

    return [{'year': y, 'month': m, 'reports': rs} for (y, m), rs in sorted(groups.items(), reverse=True)]


@main_bp.route('/reports/weekly')
def weekly_reports():
    """周报列表

    v0.9.46 自愈机制：调用 service.get_or_trigger_current_week_report()
    检查 expected week 是否存在，缺失时后台线程异步补生成。
    页面继续展示最新已有周报 + 顶部黄色横幅 + 30s 轮询状态。
    """
    from ..services.weekly_report_service import WeeklyReportService

    book_service = get_service('book_service')
    if not book_service:
        return render_adaptive('error.html', message='服务不可用', back_url='/')

    report_service = WeeklyReportService(book_service)
    try:
        latest_report, is_generating = report_service.get_or_trigger_current_week_report()
        reports = report_service.get_reports()
    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'周报加载失败: {e!s}', exc_info=True)
        return render_adaptive(
            'error.html',
            message='周报加载失败，请稍后再试',
            back_url='/reports/weekly',
        ), 500

    for report in reports:
        report.content_data = prepare_report_presentation(report, locale=str(get_locale() or 'zh'))['content']

    return render_adaptive(
        'weekly_reports.html',
        reports=reports,
        report_sections=_group_reports_by_month(reports),
        latest_report=latest_report,
        is_generating=is_generating,
        active_tab='weekly',
    )


@main_bp.route('/api/weekly-report/status')
def weekly_report_status():
    """周报状态轮询端点（v0.9.46 新增）

    供前端 30s 轮询检查 expected week 周报是否已生成。
    仅查 DB，不调 NYT API，对 Render 免费版几乎无压力。
    """
    from datetime import date

    from ..services.weekly_report_service import WeeklyReportService
    from ..tasks.weekly_report_task_helpers import compute_expected_week_range

    book_service = get_service('book_service')
    if not book_service:
        return jsonify({'error': '服务不可用'}), 503

    report_service = WeeklyReportService(book_service)
    today = date.today()
    week_start, week_end = compute_expected_week_range(today)
    has_current = report_service.is_current_week_report_ready()
    latest = report_service.get_latest_report()

    return jsonify(
        {
            'has_current_week': has_current,
            'expected_week_start': week_start.isoformat(),
            'expected_week_end': week_end.isoformat(),
            'latest_week_end': latest.week_end.isoformat() if latest else None,
        }
    )


@main_bp.route('/reports/weekly/<date>')
def weekly_report_detail(date):
    """周报详情（通过 Service 层）"""

    from ..services.weekly_report_service import WeeklyReportService
    from ..services.weekly_selection import reading_rows

    book_service = get_service('book_service')
    if not book_service:
        return render_adaptive('error.html', message='服务不可用', back_url='/reports/weekly')

    is_valid, error_msg, report_date = validate_date(date)
    if not is_valid:
        return render_adaptive('error.html', message=error_msg, back_url='/reports/weekly')

    report_service = WeeklyReportService(book_service)

    try:
        report = report_service.get_report_by_week_end(report_date)
        if not report:
            report = report_service.get_report_by_date(report_date)
            if not report:
                return render_adaptive('error.html', message='周报不存在', back_url='/reports/weekly')

        from .api import get_session_id

        session_id = get_session_id()
        user_agent = request.user_agent.string[:500]
        ip_address = hash_client_ip()

        report_service.record_report_view(
            report_id=report.id,
            session_id=session_id,
            user_agent=user_agent,
            ip_address=ip_address,
        )

        content_data = parse_report_content(report)
        prepared = prepare_report_presentation(report, content=content_data, locale=str(get_locale() or 'zh'))
        selection = prepared['content'].get('selection')
        return render_adaptive(
            'weekly_report_detail.html',
            report=report,
            selection=selection,
            selection_rows=reading_rows(selection, str(get_locale()) == 'en') if selection else [],
            content=prepared['content'],
            safe_summary=prepared['summary'],
            summary_source=prepared['summary_source'],
            active_tab='weekly',
        )

    except Exception as e:
        log_error(ErrorCategory.DB_QUERY, f'周报详情渲染错误: {e!s}', exc_info=True)
        return render_adaptive('error.html', message='周报加载失败，请稍后再试', back_url='/reports/weekly'), 500


@main_bp.route('/reports/weekly/<date>/export')
def export_weekly_report(date):
    """导出周报完整版、选品精简打印版或 Excel。"""

    from flask import send_file

    from ..services.export_service import ExportService
    from ..services.weekly_report_service import WeeklyReportService

    book_service = get_service('book_service')
    if not book_service:
        return render_adaptive('error.html', message='服务不可用', back_url='/reports/weekly')

    is_valid, error_msg, report_date = validate_date(date)
    if not is_valid:
        return render_adaptive('error.html', message=error_msg, back_url='/reports/weekly')

    report_service = WeeklyReportService(book_service)
    export_service = ExportService()

    try:
        report = report_service.get_report_by_week_end(report_date)
        if not report:
            report = report_service.get_report_by_date(report_date)
            if not report:
                return render_adaptive('error.html', message='周报不存在', back_url='/reports/weekly')

        format_type = request.args.get('format', 'pdf').lower()
        export_config: dict[str, dict[str, Any]] = {
            'print': {
                'export_method': partial(export_service.export_weekly_report_pdf, compact=True),
                'error_message': '精简打印版导出失败',
                'filename': f'bookrank-weekly-print-{date}.pdf',
                'mimetype': 'application/pdf',
            },
            'pdf': {
                'export_method': export_service.export_weekly_report_pdf,
                'error_message': 'PDF导出失败',
                'filename': f'bookrank-weekly-report-{date}.pdf',
                'mimetype': 'application/pdf',
            },
            'excel': {
                'export_method': export_service.export_weekly_report_excel,
                'error_message': 'Excel导出失败',
                'filename': f'bookrank-weekly-report-{date}.xlsx',
                'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            },
        }

        if format_type not in export_config:
            return render_adaptive('error.html', message='不支持的导出格式', back_url=f'/reports/weekly/{date}')
        config = export_config[format_type]
        prepared = prepare_report_presentation(report, locale=str(get_locale() or 'zh'))
        if format_type == 'print' and not prepared['content'].get('selection'):
            return render_adaptive('error.html', message='该期暂无选品打印版', back_url=f'/reports/weekly/{date}'), 404
        buffer = config['export_method'](report, prepared=prepared)
        if not buffer:
            return render_adaptive('error.html', message=config['error_message'], back_url=f'/reports/weekly/{date}')

        from .api import get_session_id

        session_id = get_session_id()
        user_agent = request.user_agent.string[:500]
        ip_address = hash_client_ip()

        # 通过 Service 层记录导出行为
        report_service.record_report_export(
            session_id=session_id,
            date=date,
            user_agent=user_agent,
            ip_address=ip_address,
        )

        return send_file(buffer, as_attachment=True, download_name=config['filename'], mimetype=config['mimetype'])

    except Exception as e:
        log_error(ErrorCategory.UNKNOWN, f'导出周报时出错: {e!s}')
        return render_adaptive('error.html', message='导出失败', back_url=f'/reports/weekly/{date}')


@main_bp.route('/robots.txt')
def robots_txt():
    """Serve robots.txt for search engine crawlers"""
    return send_from_directory(str(PROJECT_ROOT / 'static'), 'robots.txt', mimetype='text/plain')


@main_bp.route('/sitemap.xml')
def sitemap_xml():
    """Serve sitemap.xml for search engine crawlers"""
    return send_from_directory(str(PROJECT_ROOT / 'static'), 'sitemap.xml', mimetype='application/xml')


@main_bp.route('/set-language')
def set_language():
    """设置语言偏好，写入 cookie 后重定向"""
    lang = request.args.get('lang', 'en')
    if lang not in ('en', 'zh'):
        lang = 'en'
    next_url = request.args.get('next', '/')
    if not is_safe_redirect_url(next_url, allowed_hosts={request.host}):
        next_url = '/'
    response = make_response(redirect(next_url))
    # IP/localhost 不能带 Domain，否则移动端局域网访问时浏览器会拒收 cookie。
    host = request.host.rsplit(':', 1)[0].strip('[]')
    try:
        ipaddress.ip_address(host)
        cookie_domain = None
    except ValueError:
        cookie_domain = host if host and host != 'localhost' and '.' in host else None
    response.set_cookie('lang', lang, max_age=60 * 60 * 24 * 365, samesite='Lax', domain=cookie_domain, path='/')
    return response
