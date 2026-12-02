"""榜单快照落库

周报任务本来就会把 13 个 NYT 分类榜全量抓下来，但只留下分析摘要。
本模块把同一批原始条目按周持久化到 list_snapshots，作为排名曲线、
年度榜等历史功能的唯一数据来源。
"""

import logging
from datetime import date
from typing import Any

from ..models.schemas import ListSnapshot, db
from ..utils.error_handler import ErrorCategory, log_error

logger = logging.getLogger(__name__)

# 写入 list_snapshots 的字段白名单；week_start / week_end 由调用参数决定
SNAPSHOT_COLUMNS = (
    'category_id',
    'category_name',
    'book_id',
    'isbn13',
    'isbn10',
    'title',
    'title_zh',
    'author',
    'publisher',
    'cover',
    'original_cover',
    'rank',
    'rank_last_week',
    'rank_change',
    'weeks_on_list',
    'is_new',
    'is_returning',
    'update_frequency',
    'list_published_date',
)


def save_week_snapshot(
    rows: list[dict[str, Any]],
    week_start: date,
    week_end: date,
    *,
    completed_category_ids: list[str] | None = None,
    commit: bool = True,
) -> int:
    """替换本周指定分类（可含空榜），省略分类时只处理有行的分类。

    commit=False 时由调用方负责提交或回滚，数据库异常直接上抛。
    """
    try:
        by_category: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            category_id = str(row.get('category_id') or '')
            if category_id:
                by_category.setdefault(category_id, []).append(row)

        targets = set(by_category if completed_category_ids is None else completed_category_ids)
        entities: list[ListSnapshot] = []
        for category_id, category_rows in by_category.items():
            if category_id not in targets:
                continue
            if any(not row.get('book_id') or not row.get('title') for row in category_rows):
                logger.warning('快照分类 %s 缺少书籍标识或标题，保留上次快照', category_id)
                targets.remove(category_id)
                continue
            seen: set[str] = set()
            for row in category_rows:
                book_id = str(row['book_id'])
                if book_id in seen:
                    continue
                seen.add(book_id)
                entities.append(
                    ListSnapshot(
                        week_start=week_start,
                        week_end=week_end,
                        **{column: row.get(column) for column in SNAPSHOT_COLUMNS},
                    )
                )

        if not targets:
            return 0

        db.session.query(ListSnapshot).filter(
            ListSnapshot.week_start == week_start, ListSnapshot.category_id.in_(targets)
        ).delete()
        db.session.add_all(entities)
        if commit:
            db.session.commit()
            logger.info('榜单快照已写入 %s 行（week_start=%s）', len(entities), week_start)
        return len(entities)
    except Exception as e:
        if not commit:
            raise
        log_error(ErrorCategory.DB_QUERY, f'榜单快照写入失败，已回滚: {e}')
        db.session.rollback()
        return 0
