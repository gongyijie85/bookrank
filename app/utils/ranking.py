from dataclasses import dataclass
from typing import Any

_NO_PREVIOUS_RANK = {'', '0', 'none', '无'}

_CARD_FIELDS = {
    'id',
    'isbn13',
    'isbn10',
    'title',
    'title_zh',
    'author',
    'author_zh',
    'publisher',
    'cover',
    '_original_cover',
    'description',
    'description_zh',
    'description_excerpt',
    'description_excerpt_zh',
    'category_id',
    'category_name',
    'list_name',
    'source_category',
    'source_index',
    'rank',
    'previous_rank',
    'rank_last_week',
    'weeks_on_list',
    'is_new',
    'is_returning',
    'published_date',
}


def ranking_cards(books: list[dict]) -> list[dict]:
    """Select the fields used when redrawing ranking cards in the browser."""
    return [{key: value for key, value in book.items() if key in _CARD_FIELDS} for book in books]


@dataclass(frozen=True)
class ListingStatus:
    previous_rank: int | None
    is_new: bool
    is_returning: bool


def classify_listing(rank_last_week: Any, weeks_on_list: Any) -> ListingStatus:
    """Classify a list appearance without conflating a return with a debut."""
    raw_previous_rank = str(rank_last_week or '').strip().lower()
    if raw_previous_rank in _NO_PREVIOUS_RANK:
        previous_rank: int | None = 0
    else:
        try:
            previous_rank = int(raw_previous_rank)
        except (TypeError, ValueError):
            previous_rank = None

    try:
        cumulative_weeks = max(0, int(weeks_on_list or 0))
    except (TypeError, ValueError):
        cumulative_weeks = 0

    has_no_previous_rank = previous_rank == 0
    return ListingStatus(
        previous_rank=previous_rank,
        is_new=has_no_previous_rank and cumulative_weeks == 1,
        is_returning=has_no_previous_rank and cumulative_weeks > 1,
    )
