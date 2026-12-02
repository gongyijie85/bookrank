import re
import unicodedata
from collections.abc import Callable
from typing import cast

from flask import current_app

from .api_helpers import quick_clean_translation, validate_isbn
from .ranking import classify_listing
from .translation_overrides import apply_translation_overrides


def get_category_update_frequency(category_id: str) -> str:
    return cast('str', current_app.config['NYT_CATEGORY_UPDATE_FREQUENCIES'].get(category_id, 'weekly'))


_SEARCH_FIELDS = ('title', 'title_zh', 'author', 'author_zh')


def normalize_ranking_isbn(value: object) -> str | None:
    if isinstance(value, str) and validate_isbn(value):
        return re.sub(r'[\s-]', '', value).upper()
    return None


def short_search_keyword(keyword: str) -> bool:
    # A single Han character can be a complete book title or surname.
    return len(keyword) == 1 and not unicodedata.name(keyword, '').startswith(('CJK UNIFIED', 'CJK COMPATIBILITY'))


def valid_search_keyword(keyword: str) -> bool:
    """Allow punctuation in names and titles while rejecting markup and control characters."""
    return all(char.isprintable() and char not in '<>' for char in keyword)


def ranking_search_matcher(search_query: str) -> Callable[[dict], bool]:
    query = search_query.strip().casefold()
    isbn = normalize_ranking_isbn(query)
    if isbn:
        return lambda book: any(normalize_ranking_isbn(book.get(field)) == isbn for field in ('isbn13', 'isbn10'))

    def matches_text(book: dict) -> bool:
        fields = {field: book.get(field) for field in (*_SEARCH_FIELDS, 'isbn13', 'isbn10')}
        fields['title_zh'] = quick_clean_translation(fields['title_zh'], 'title')
        apply_translation_overrides(fields)
        return any(query in str(fields[field] or '').casefold() for field in _SEARCH_FIELDS)

    return matches_text


def filter_books_by_search(books_data: list, search_query: str | None) -> list:
    if not (search_query or '').strip():
        return books_data
    matches = ranking_search_matcher(search_query or '')
    return [book for book in books_data if matches(book)]


def filter_books_by_publisher(books_data: list, publisher: str) -> list:
    if not publisher or not books_data:
        return books_data
    publisher_lower = publisher.lower()
    return [b for b in books_data if publisher_lower in b.get('publisher', '').lower()]


def filter_books_by_weeks(books_data: list, weeks_filter: str) -> list:
    if not weeks_filter or not books_data:
        return books_data

    if weeks_filter == 'new':
        return [b for b in books_data if classify_listing(b.get('rank_last_week'), b.get('weeks_on_list')).is_new]
    elif weeks_filter == 'trending':
        return [b for b in books_data if 2 <= b.get('weeks_on_list', 0) <= 4]
    elif weeks_filter == 'classic':
        return [b for b in books_data if b.get('weeks_on_list', 0) >= 5]
    return books_data


def sort_books(books_data: list, sort_by: str) -> list:
    if not books_data:
        return books_data

    if sort_by == 'rank_change':

        def rank_change_key(b):
            try:
                last_week = int(b.get('rank_last_week', '0') or '0')
                current = b.get('rank', 999)
                return abs(last_week - current) if last_week > 0 else 0
            except (ValueError, TypeError):
                return 0

        return sorted(books_data, key=rank_change_key, reverse=True)

    elif sort_by == 'weeks_desc':
        return sorted(books_data, key=lambda b: b.get('weeks_on_list', 0), reverse=True)

    elif sort_by == 'weeks_asc':
        return sorted(books_data, key=lambda b: b.get('weeks_on_list', 999))

    return books_data
