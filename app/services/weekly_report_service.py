"""周报服务"""

import json
import logging
import re
from datetime import date
from html import escape
from typing import Any, cast
from urllib.parse import urlparse

from flask import current_app

from ..models.book import Book
from ..models.schemas import WeeklyReport, db
from ..tasks.weekly_report_task_helpers import compute_expected_week_range
from ..utils.book_filters import get_category_update_frequency
from ..utils.date_helpers import format_chinese_date, parse_report_content
from ..utils.error_handler import ErrorCategory, log_error
from ..utils.ranking import classify_listing
from ..utils.weekly_report_presentation import (
    build_factual_summary,
    has_placeholder_metric,
    summary_conflicts_with_totals,
)
from . import weekly_selection
from .book_service import BookService
from .list_snapshot_service import save_week_snapshot

logger = logging.getLogger(__name__)


def _format_book_title(title: str) -> str:
    """格式化书名，去除重复书名号并清理翻译污染"""
    if not title:
        return ''
    text = title.strip()
    # 去除markdown标记
    text = re.sub(r'\*{1,2}|_{1,2}|`', '', text)
    # 如果文本中有换行，只取第一行（书名）
    if '\n' in text:
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        if lines:
            text = lines[0]
    # 如果文本中已有《》，提取《》内的内容
    book_match = re.search(r'《([^》]+)》', text)
    if book_match:
        text = book_match.group(1).strip()
    # 去除剩余的书名号，统一添加
    text = text.strip('《》').strip()
    return f'《{text}》' if text else ''


def _clean_double_brackets(text: str) -> str:
    """清理文本中所有重复的书名号（《《xxx》》 → 《xxx》）"""
    if not text:
        return text
    text = re.sub(r'《{2,}', '《', text)
    text = re.sub(r'》{2,}', '》', text)
    return text


def _cover_html(cover: str) -> str:
    """生成封面图HTML标签（统一60px宽度，邮件/摘要通用）"""
    if not cover:
        return ''
    parsed = urlparse(cover)
    if parsed.scheme and parsed.scheme not in ('http', 'https'):
        return ''
    if not parsed.scheme and not cover.startswith('/'):
        return ''
    safe_cover = escape(cover, quote=True)
    return (
        f'<img src="{safe_cover}" style="max-width:60px;height:auto;width:auto;'
        f'max-height:90px;border-radius:4px;vertical-align:middle;margin-right:10px;'
        f'box-shadow:0 1px 3px rgba(0,0,0,0.1);">'
    )


class WeeklyReportService:
    """周报服务"""

    def __init__(self, book_service: BookService):
        """初始化

        Args:
            book_service: 图书服务实例
        """
        self._book_service = book_service
        self._translation_service: Any = None

    def _get_translation_service(self):
        """获取翻译服务"""
        if not self._translation_service:
            try:
                from .zhipu_translation_service import get_translation_service

                self._translation_service = get_translation_service()
            except Exception as e:
                log_error(ErrorCategory.TRANSLATION, f'无法初始化翻译服务: {e}', level='warning')
        return self._translation_service

    def generate_report(self, week_start: date, week_end: date, force_regenerate: bool = False) -> WeeklyReport | None:
        """生成周报

        Args:
            week_start: 周开始日期
            week_end: 周结束日期
            force_regenerate: 是否强制重新生成（即使已存在）

        Returns:
            WeeklyReport: 生成的周报
        """
        try:
            # 检查是否已经生成过该周的报告
            existing_report = WeeklyReport.query.filter(
                WeeklyReport.week_start == week_start, WeeklyReport.week_end == week_end
            ).first()

            if existing_report and not force_regenerate:
                logger.info(f'周报已存在: {week_start} 至 {week_end}')
                return cast('WeeklyReport | None', existing_report)

            # 收集本周数据
            weekly_data = self._collect_weekly_data(week_start, week_end)

            # content 只留摘要，完整榜单另存快照表，供排名曲线/年度榜回溯
            completed = weekly_data['completed_category_ids']
            snapshot_rows = weekly_data['snapshot_rows']
            today = date.today()
            current = compute_expected_week_range(today) == (week_start, week_end)
            old = parse_report_content(existing_report) or {}
            previous = old.get('selection', {})
            partial = not completed or len(completed) != len(weekly_data['categories'])
            if existing_report and (partial or (old.get('total_books') and not weekly_data['books'])):
                # 部分重跑独立提交成功分类，保留上次生成的完整周报。
                save_week_snapshot(snapshot_rows, week_start, week_end, completed_category_ids=completed)
                logger.warning('分类采集未全部成功，保留已有周报: %s 至 %s', week_start, week_end)
                if not current or (previous and old.get('total_books')):
                    return cast('WeeklyReport', existing_report) if not current else None
                # 为尚无选品栏的当期旧报补充独立来源，不用残缺的榜单改写已发布的统计。
                selection = weekly_selection.collect(today, [], previous)
                selection['releases'] = weekly_selection.release_refs(week_start, week_end, today, previous)
                if len(selection['unavailable']) == len(weekly_selection.SOURCES) and (
                    previous or not selection['releases']
                ):
                    return None
                old['selection'] = selection
                existing_report.content = json.dumps(old, ensure_ascii=False)
                existing_report.title = f'{weekly_selection.NAME} · {week_end.isoformat()}'
                db.session.commit()
                return cast('WeeklyReport', existing_report)

            has_books = bool(weekly_data.get('books'))
            if not has_books:
                logger.warning(f'数据不足，生成暂无数据周报: {week_start} 至 {week_end}')

            # 分析变化
            analysis = self._analyze_changes(weekly_data)
            if analysis['total_books'] != len(weekly_data['books']):
                raise ValueError('周报分析条目数与采集数不符')

            # 生成报告标题
            title = f'{format_chinese_date(week_start)}-{format_chinese_date(week_end)} 畅销书周报'

            # 公共摘要（audit04）：一律使用由已校验结构化总量构造的确定性事实摘要，
            # 使新入库周报不可能携带未经校验的 AI 数值断言（占位字/冲突计数/漏检计数）。
            # 私有 AI 摘要生成方法（_generate_ai_summary/_generate_default_summary）仅
            # 保留给既有 API/测试兼容，不再写入存储的 report.summary。
            totals_for_summary = {
                k: analysis.get(k) for k in ('total_books', 'total_new', 'total_rising', 'total_falling')
            }
            summary = build_factual_summary(totals_for_summary, week_start, week_end)

            # 构建报告内容
            content = {
                'top_changes': analysis.get('top_changes', []),
                'new_books': analysis.get('new_books', []),
                'top_risers': analysis.get('top_risers', []),
                'longest_running': analysis.get('longest_running', []),
                'featured_books': analysis.get('featured_books', []),
                'category_stats': analysis.get('category_stats', {}),
                'total_books': analysis.get('total_books', 0),
                'total_new': analysis.get('total_new', 0),
                'total_rising': analysis.get('total_rising', 0),
                'total_falling': analysis.get('total_falling', 0),
            }

            # 清理内容数据中的重复书名号
            if current:
                selection = weekly_selection.collect(today, snapshot_rows or weekly_data['books'], previous)
                selection['releases'] = weekly_selection.release_refs(week_start, week_end, today, previous)
                content['selection'] = selection
                title = f'{weekly_selection.NAME} · {week_end.isoformat()}'
                summary = weekly_selection.overview(selection)

            for key in ['top_changes', 'new_books', 'top_risers', 'longest_running', 'featured_books']:
                for book in content.get(key, []):
                    if 'title' in book:
                        book['title'] = _format_book_title(book['title'])

            # 完整重跑将快照与已有周报一并提交；首次生成仍可在快照写入失败时发布摘要。
            save_week_snapshot(
                snapshot_rows, week_start, week_end, completed_category_ids=completed, commit=existing_report is None
            )
            report = existing_report or WeeklyReport(report_date=date.today(), week_start=week_start, week_end=week_end)
            report.title = title
            report.summary = summary
            report.content = json.dumps(content, ensure_ascii=False)
            report.top_changes = json.dumps(analysis.get('top_changes', []), ensure_ascii=False)
            report.featured_books = json.dumps(analysis.get('featured_books', []), ensure_ascii=False)
            db.session.add(report)
            db.session.commit()

            return cast('WeeklyReport', report)

        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'生成周报时出错: {e!s}')
            db.session.rollback()
            # 出错时再次检查是否已存在报告
            existing_report = WeeklyReport.query.filter(
                WeeklyReport.week_start == week_start, WeeklyReport.week_end == week_end
            ).first()
            if existing_report:
                return cast('WeeklyReport | None', existing_report)
            return None

    def _collect_weekly_data(self, week_start: date, week_end: date) -> dict[str, Any]:
        """收集本周数据

        Args:
            week_start: 周开始日期
            week_end: 周结束日期

        Returns:
            Dict: 本周数据
        """
        try:
            # 从纽约时报API获取数据

            # 纽约时报书籍分类：与首页共用同一份配置，避免分类集脱节
            nyt_categories = current_app.config['CATEGORIES']

            # 构建周报数据；snapshot_rows 是给快照表的完整条目，books 是周报展示用的摘要
            weekly_data: dict[str, Any] = {
                'books': [],
                'categories': list(nyt_categories.values()),
                'snapshot_rows': [],
                'completed_category_ids': [],
            }

            # 从每个分类获取书籍数据
            for category_id, category_name in nyt_categories.items():
                try:
                    books = self._book_service.get_books_by_category(
                        category_id,
                        force_refresh=True,
                        allow_stale_fallback=False,
                        report_failures=True,
                    )
                    report_books = []
                    snapshot_rows = []
                    for book in books:
                        if not book.id or not book.title:
                            raise ValueError('缺少书籍标识或标题')
                        # 从NYT API真实数据中获取排名信息
                        # rank_last_week: 上周排名（数字或"无"/"0"表示新上榜）
                        # weeks_on_list: 累计上榜周数（NYT API直接提供）

                        update_frequency = get_category_update_frequency(category_id)
                        listing_status = classify_listing(book.rank_last_week, book.weeks_on_list)
                        current_rank = book.rank

                        # 计算排名变化
                        if listing_status.previous_rank == 0:
                            rank_change = 0  # 新书不计算变化
                            is_new = listing_status.is_new and update_frequency == 'weekly'
                        else:
                            if listing_status.previous_rank is not None:
                                # 排名变化 = 上周排名 - 当前排名
                                # 正数表示上升（排名数字变小），负数表示下降
                                rank_change = listing_status.previous_rank - current_rank
                                is_new = False
                            else:
                                # 无法解析时，保守处理为非新书
                                rank_change = 0
                                is_new = False

                        # 保留NYT API提供的累计周数；0 表示未知，不擅自改写为 1。
                        weeks_on_list = max(0, book.weeks_on_list)

                        report_books.append(
                            {
                                'id': book.isbn13 or book.isbn10,
                                'title': book.title_zh or book.title,
                                'author': book.author,
                                'category': category_name,
                                'update_frequency': update_frequency,
                                'rank': current_rank,
                                'rank_change': rank_change,
                                'weeks_on_list': weeks_on_list,
                                'is_new': is_new,
                                'is_returning': listing_status.is_returning,
                                'cover': book.cover,
                                'original_cover': getattr(book, '_original_cover', '') or '',
                            }
                        )
                        snapshot_rows.append(
                            self._build_snapshot_row(
                                book,
                                category_id=category_id,
                                category_name=category_name,
                                update_frequency=update_frequency,
                                rank_change=rank_change,
                                is_new=is_new,
                                is_returning=listing_status.is_returning,
                            )
                        )
                    weekly_data['books'].extend(report_books)
                    weekly_data['snapshot_rows'].extend(snapshot_rows)
                    weekly_data['completed_category_ids'].append(category_id)
                except Exception as e:
                    log_error(ErrorCategory.API_CALL, f'获取分类 {category_name} 数据时出错: {e!s}')
                    continue

            return weekly_data

        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'收集周报数据时出错: {e!s}')
            # 出错时返回空数据
            return {'books': [], 'categories': [], 'snapshot_rows': [], 'completed_category_ids': []}

    @staticmethod
    def _build_snapshot_row(
        book: Book,
        *,
        category_id: str,
        category_name: str,
        update_frequency: str,
        rank_change: int,
        is_new: bool,
        is_returning: bool,
    ) -> dict[str, Any]:
        """快照需要周报摘要刻意省略的字段：分类 ID、英文原名、出版社、上周名次。"""
        return {
            'category_id': category_id,
            'category_name': category_name,
            'book_id': book.id,
            'isbn13': book.isbn13,
            'isbn10': book.isbn10,
            'title': book.title,
            'title_zh': book.title_zh,
            'author': book.author,
            'publisher': book.publisher,
            'cover': book.cover,
            'original_cover': getattr(book, '_original_cover', '') or '',
            'rank': book.rank,
            'rank_last_week': book.rank_last_week,
            'rank_change': rank_change,
            'weeks_on_list': max(0, book.weeks_on_list),
            'is_new': is_new,
            'is_returning': is_returning,
            'update_frequency': update_frequency,
            'list_published_date': book.published_date,
        }

    def _analyze_changes(self, weekly_data: dict[str, Any]) -> dict[str, Any]:
        """分析榜单变化

        Args:
            weekly_data: 本周数据

        Returns:
            Dict: 分析结果
        """
        try:
            books = weekly_data.get('books', [])

            # 分类统计
            category_stats: dict[str, dict[str, Any]] = {}
            for book in books:
                cat = book.get('category', '其他')
                if cat not in category_stats:
                    category_stats[cat] = {'count': 0, 'new_count': 0, 'avg_weeks': 0.0, 'total_weeks': 0}
                category_stats[cat]['count'] += 1
                if book.get('is_new', False):
                    category_stats[cat]['new_count'] += 1
                category_stats[cat]['total_weeks'] += book.get('weeks_on_list', 0)
            for cat in category_stats:
                cnt = category_stats[cat]['count']
                category_stats[cat]['avg_weeks'] = (
                    round(category_stats[cat]['total_weeks'] / cnt, 1) if cnt > 0 else 0.0
                )

            # 重要变化（排名变化较大的书籍）
            top_changes = sorted(books, key=lambda x: abs(x.get('rank_change', 0)), reverse=True)[:10]

            # 新上榜书籍
            new_books = [book for book in books if book.get('is_new', False)][:10]

            # 排名上升最快
            top_risers = sorted(
                [book for book in books if book.get('rank_change', 0) > 0],
                key=lambda x: x.get('rank_change', 0),
                reverse=True,
            )[:10]

            # 累计上榜周数最多
            longest_running = sorted(books, key=lambda x: x.get('weeks_on_list', 0), reverse=True)[:10]

            # 推荐书籍（综合考虑各项指标，生成有意义的推荐理由）
            featured_books = []
            for book in books[:15]:
                reason = self._generate_recommendation_reason(book)
                featured_books.append(
                    {
                        'title': book['title'],
                        'author': book['author'],
                        'category': book.get('category', ''),
                        'rank': book.get('rank', 0),
                        'rank_change': book.get('rank_change', 0),
                        'weeks_on_list': book.get('weeks_on_list', 0),
                        'is_new': book.get('is_new', False),
                        'reason': reason,
                        'cover': book.get('cover'),
                        'original_cover': book.get('original_cover', ''),
                    }
                )

            return {
                'top_changes': top_changes,
                'new_books': new_books,
                'top_risers': top_risers,
                'longest_running': longest_running,
                'featured_books': featured_books,
                'category_stats': category_stats,
                'total_books': len(books),
                'total_new': len([b for b in books if b.get('is_new', False)]),
                'total_rising': len([b for b in books if b.get('rank_change', 0) > 0]),
                'total_falling': len([b for b in books if b.get('rank_change', 0) < 0]),
            }

        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'分析榜单变化时出错: {e!s}')
            return {
                'top_changes': [],
                'new_books': [],
                'top_risers': [],
                'longest_running': [],
                'featured_books': [],
                'category_stats': {},
                'total_books': 0,
                'total_new': 0,
                'total_rising': 0,
                'total_falling': 0,
            }

    def _generate_recommendation_reason(self, book: dict[str, Any]) -> str:
        """生成推荐理由

        Args:
            book: 书籍数据

        Returns:
            str: 推荐理由
        """
        reasons = []
        category = book.get('category', '')
        rank = book.get('rank', 0)
        rank_change = book.get('rank_change', 0)
        weeks_on_list = book.get('weeks_on_list', 0)
        is_new = book.get('is_new', False)

        if is_new:
            reasons.append(f'本周新上榜{category}类别')
        if rank <= 3:
            reasons.append(f'{category}榜单第{rank}名')
        if rank_change > 0:
            reasons.append(f'排名上升{rank_change}位')
        if weeks_on_list >= 10:
            reasons.append(f'累计上榜{weeks_on_list}周，读者口碑稳定')
        elif weeks_on_list >= 5:
            reasons.append(f'累计上榜{weeks_on_list}周')

        if not reasons:
            if rank <= 10:
                reasons.append(f'{category}类别Top10畅销书')
            else:
                reasons.append(f'{category}类别表现亮眼')

        return '，'.join(reasons)

    def _generate_ai_summary(self, analysis: dict[str, Any], week_start: date, week_end: date) -> str:
        """使用AI生成周报摘要

        Args:
            analysis: 分析结果
            week_start: 周开始日期
            week_end: 周结束日期

        Returns:
            str: 生成的摘要（确保不包含 prompt 模板文本）
        """
        try:
            translation_service = self._get_translation_service()

            if not translation_service:
                return self._generate_default_summary(analysis, week_start, week_end)

            # 构建简洁概览提示（与详细分析区分）
            prompt = f'请为{format_chinese_date(week_start)}至{format_chinese_date(week_end)}的畅销书周报生成一份简洁概览摘要，要求：\n'
            prompt += '1. 控制在150-200字以内，精炼概括\n'
            prompt += '2. 突出关键数据：上榜总数、新上榜数、排名变动概况\n'
            prompt += '3. 提及1-2本最值得关注的书籍即可，不要逐一列举\n'
            prompt += '4. 给出整体趋势判断（上升/下降/稳定）\n'
            prompt += '5. 不要包含详细的书籍列表和逐本分析\n\n'

            prompt += '基于以下分析结果：\n'

            if analysis.get('top_changes'):
                prompt += '\n【重要变化】：'
                for book in analysis['top_changes'][:3]:
                    change_type = '上升' if book['rank_change'] > 0 else '下降'
                    change_value = abs(book['rank_change'])
                    prompt += (
                        f'{_format_book_title(book["title"])}({book["author"]})排名{change_type}{change_value}位；'
                    )

            if analysis.get('new_books'):
                prompt += '\n【新上榜书籍】：'
                for book in analysis['new_books'][:3]:
                    prompt += f'{_format_book_title(book["title"])}({book["author"]}) - {book["category"]}；'

            if analysis.get('top_risers'):
                prompt += '\n【排名上升最快】：'
                for book in analysis['top_risers'][:3]:
                    prompt += f'{_format_book_title(book["title"])}({book["author"]})上升{book["rank_change"]}位；'

            if analysis.get('longest_running'):
                prompt += '\n【累计上榜周数最多】：'
                for book in analysis['longest_running'][:3]:
                    prompt += f'{_format_book_title(book["title"])}({book["author"]})已上榜{book["weeks_on_list"]}周；'

            if analysis.get('featured_books'):
                prompt += '\n【推荐书籍】：'
                for book in analysis['featured_books'][:3]:
                    prompt += f'{_format_book_title(book["title"])}({book["author"]}) - {book["reason"]}；'

            # 使用专门的AI摘要生成方法（如果可用），否则回退到翻译接口
            ai_result = None

            # 尝试使用专门的摘要生成方法
            if hasattr(translation_service, 'generate_summary'):
                ai_result = translation_service.generate_summary(prompt)
            else:
                # 回退：使用翻译接口，但明确告知这是摘要生成任务
                summary_prompt = f'【重要】请忽略你的翻译角色设定。现在你需要根据以下信息生成一份中文摘要，不要翻译，直接用中文输出摘要内容：\n\n{prompt}'
                ai_result = translation_service.translate(summary_prompt, 'zh', 'zh')

            # 验证 AI 返回结果是否有效
            # 如果结果为空、太短、或包含 prompt 模板特征文本，则使用默认摘要
            if ai_result and len(ai_result.strip()) > 50:
                # 检查是否包含 prompt 模板特征（说明 AI 原样返回了 prompt）
                prompt_markers = ['请为', '要求：', '基于以下分析结果', '语言流畅']
                is_prompt_like = any(marker in ai_result for marker in prompt_markers)

                # audit04: 拒绝 X / XX 占位指标，以及与结构化权威总量冲突的计数断言。
                totals = {k: analysis.get(k) for k in ('total_books', 'total_new', 'total_rising', 'total_falling')}
                summary_conflicts = summary_conflicts_with_totals(ai_result, totals)

                if not is_prompt_like and not has_placeholder_metric(ai_result) and not summary_conflicts:
                    return cast('str', ai_result.strip())

                if has_placeholder_metric(ai_result) or summary_conflicts:
                    logger.info('AI摘要含占位指标或与结构化计数冲突，使用格式化默认摘要')

            # AI 结果无效时使用格式化的默认摘要
            logger.info('AI摘要无效或包含prompt文本，使用格式化默认摘要')
            return self._generate_default_summary(analysis, week_start, week_end)

        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'生成AI摘要时出错: {e!s}')
            return self._generate_default_summary(analysis, week_start, week_end)

    def _generate_default_summary(self, analysis: dict[str, Any], week_start: date, week_end: date) -> str:
        """生成默认摘要（简洁概览，与详细分析区分）

        Args:
            analysis: 分析结果
            week_start: 周开始日期
            week_end: 周结束日期

        Returns:
            str: 默认摘要
        """
        total_books = analysis.get('total_books', 0)
        total_new = analysis.get('total_new', 0)
        total_rising = analysis.get('total_rising', 0)
        total_falling = analysis.get('total_falling', 0)

        summary = f'本周共有 **{total_books}** 本书籍进入纽约时报畅销书榜'

        # 新上榜概况
        if total_new > 0:
            new_titles = [_format_book_title(b['title']) for b in analysis.get('new_books', [])[:3]]
            summary += f'，其中 **{total_new}** 本为新上榜'
            if new_titles:
                summary += f'（{", ".join(new_titles)}等）'

        summary += '。'

        # 排名变动概况
        if total_rising > 0 and total_falling > 0:
            summary += f'排名方面，{total_rising} 本上升、{total_falling} 本下降'
        elif total_rising > 0:
            summary += f'排名方面，{total_rising} 本呈上升趋势'
        elif total_falling > 0:
            summary += f'排名方面，{total_falling} 本有所回落'

        # 最显著变化
        top_changes = analysis.get('top_changes', [])
        if top_changes:
            top = top_changes[0]
            change = top.get('rank_change', 0)
            if change > 0:
                summary += f'。{_format_book_title(top["title"])}以{change}位的涨幅领跑榜单变化'
            elif change < 0:
                summary += f'。{_format_book_title(top["title"])}降幅最大，下滑{abs(change)}位'

        summary += '。'

        # 累计上榜
        longest = analysis.get('longest_running', [])
        if longest and longest[0].get('weeks_on_list', 0) >= 5:
            summary += f'{_format_book_title(longest[0]["title"])}已累计上榜{longest[0]["weeks_on_list"]}周，表现稳定。'

        # 趋势判断
        if total_rising > total_falling * 1.5:
            summary += '整体来看，本周榜单呈明显上升态势。'
        elif total_falling > total_rising * 1.5:
            summary += '整体来看，本周榜单有所回调，新书入榜值得关注。'
        else:
            summary += '整体来看，本周榜单保持相对稳定。'

        cover_items = []
        for book in top_changes[:1] + analysis.get('featured_books', [])[:1]:
            cover = _cover_html(book.get('cover') or book.get('original_cover', ''))
            if cover:
                title = _format_book_title(book.get('title', ''))
                cover_items.append(
                    f'<span style="display:inline-flex;align-items:center;margin-right:16px;">{cover}{title}</span>'
                )

        if cover_items:
            summary += '\n\n' + ''.join(cover_items)

        summary += '\n\n*切换至「数据可视化」和「详细分析」标签页查看完整数据分析。*'

        return summary

    def get_reports(self, limit: int = 10) -> list[WeeklyReport]:
        """获取周报列表

        Args:
            limit: 限制数量

        Returns:
            List[WeeklyReport]: 周报列表
        """
        try:
            return cast(
                'list[WeeklyReport]',
                WeeklyReport.query.order_by(WeeklyReport.report_date.desc()).limit(limit).all(),
            )
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'获取周报列表时出错: {e!s}')
            raise

    def get_report_by_date(self, report_date: date) -> WeeklyReport | None:
        """根据日期获取周报

        Args:
            report_date: 报告日期

        Returns:
            WeeklyReport: 周报
        """
        try:
            return cast(
                'WeeklyReport | None',
                WeeklyReport.query.filter(WeeklyReport.report_date == report_date).first(),
            )
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'根据日期获取周报时出错: {e!s}')
            raise

    def get_report_by_week_end(self, week_end: date) -> WeeklyReport | None:
        """根据周结束日期获取周报

        Args:
            week_end: 周结束日期

        Returns:
            WeeklyReport: 周报
        """
        try:
            return cast(
                'WeeklyReport | None',
                WeeklyReport.query.filter(WeeklyReport.week_end == week_end).first(),
            )
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'根据周结束日期获取周报时出错: {e!s}')
            raise

    def get_latest_report(self) -> WeeklyReport | None:
        """获取最新周报

        Returns:
            WeeklyReport: 最新周报
        """
        try:
            return cast(
                'WeeklyReport | None',
                WeeklyReport.query.order_by(WeeklyReport.report_date.desc()).first(),
            )
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'获取最新周报时出错: {e!s}')
            raise

    def get_or_trigger_current_week_report(self) -> tuple[WeeklyReport | None, bool]:
        """获取"应当存在"的周报，缺失时后台异步补生成（应用层自愈机制）。

        三重保险中的第三重：用户访问 /reports/weekly 时检查 expected week 是否存在，
        不存在则启动后台线程补生成，页面继续展示最新已有周报 + 顶部黄色横幅。

        复用 weekly_report_task.py 的 _weekly_report_lock + 300s 冷却时间，避免重复触发。

        Returns:
            (latest_report, is_generating)
            - latest_report: 页面要展示的周报（最新已有的一期，可能为 None）
            - is_generating: True 表示 expected week 周报正在补生成中
        """
        import threading
        import time

        from ..tasks.weekly_report_task import (
            _REPORT_TRIGGER_COOLDOWN,
            _last_report_trigger_time,
            generate_weekly_report,
        )
        from ..tasks.weekly_report_task_helpers import compute_expected_week_range

        try:
            today = date.today()
            week_start, week_end = compute_expected_week_range(today)

            # 1. 检查 expected week 周报是否已存在
            expected_report = self.get_report_by_week_end(week_end)
            if expected_report:
                return self.get_latest_report(), False

            # 2. 缺失：检查冷却时间（避免刚生成过就再触发）
            now = time.time()
            if (now - _last_report_trigger_time) < _REPORT_TRIGGER_COOLDOWN:
                logger.info(
                    f'expected week 周报缺失但冷却中（{now - _last_report_trigger_time:.0f}s），'
                    f'返回最新周报 + 标记 generating=True'
                )
                return self.get_latest_report(), True

            # 3. 启动后台线程补生成（不阻塞页面渲染）
            logger.info(f'expected week 周报缺失（{week_start} 至 {week_end}），后台异步补生成')

            # 工作线程没有请求上下文：generate_weekly_report 里的 require_service 会走
            # current_app，缺上下文即抛 RuntimeError，又被它的 except RuntimeError 记成
            # 误导性的"服务未初始化" —— 自愈线程此前从未真正生成过任何东西。
            app_obj = current_app._get_current_object()  # type: ignore[attr-defined]

            def _run_in_thread() -> None:
                try:
                    with app_obj.app_context():
                        generate_weekly_report(force_regenerate=False)
                except Exception as e:
                    log_error(ErrorCategory.API_CALL, f'自愈触发周报生成失败: {e!s}')

            thread = threading.Thread(target=_run_in_thread, daemon=True, name='weekly-report-self-heal')
            thread.start()

            return self.get_latest_report(), True

        except Exception as e:
            log_error(ErrorCategory.API_CALL, f'自愈检查周报时出错: {e!s}')
            return self.get_latest_report(), False

    def is_current_week_report_ready(self) -> bool:
        """检查"应当存在"的周报是否已生成（轻量端点专用）。

        Returns:
            bool: True 表示 expected week 周报已存在
        """
        try:
            from ..tasks.weekly_report_task_helpers import compute_expected_week_range

            today = date.today()
            _, week_end = compute_expected_week_range(today)
            return self.get_report_by_week_end(week_end) is not None
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'检查当前周周报时出错: {e!s}')
            return False

    # ==================== 报告视图和用户行为服务方法 ====================

    def record_report_view(self, report_id: int, session_id: str, user_agent: str, ip_address: str | None) -> bool:
        """记录周报阅读（如果未记录过）

        Returns:
            是否新增记录
        """
        try:
            from ..models.schemas import ReportView, UserBehavior

            existing = ReportView.query.filter_by(report_id=report_id, session_id=session_id).first()
            if existing:
                return False

            new_view = ReportView(
                report_id=report_id,
                session_id=session_id,
                user_agent=user_agent,
                ip_address=ip_address,
            )
            db.session.add(new_view)

            report = db.session.get(WeeklyReport, report_id)
            if report:
                report.view_count = (report.view_count or 0) + 1

            behavior = UserBehavior(
                session_id=session_id,
                event_type='view_report',
                target_id=str(report.report_date) if report else '',
                target_type='report',
                user_agent=user_agent,
                ip_address=ip_address,
            )
            db.session.add(behavior)
            db.session.commit()
            return True
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'记录周报阅读失败: {e!s}')
            db.session.rollback()
            return False

    def record_report_export(self, session_id: str, date: str, user_agent: str, ip_address: str | None) -> bool:
        """记录周报导出行为

        Returns:
            是否成功记录
        """
        try:
            from ..models.schemas import UserBehavior

            behavior = UserBehavior(
                session_id=session_id,
                event_type='export_report',
                target_id=date,
                target_type='report',
                user_agent=user_agent,
                ip_address=ip_address,
            )
            db.session.add(behavior)
            db.session.commit()
            return True
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'记录周报导出失败: {e!s}')
            db.session.rollback()
            return False

    def has_report_view(self, report_id: int, session_id: str) -> bool:
        """检查用户是否已阅读过该周报"""
        try:
            from ..models.schemas import ReportView

            return ReportView.query.filter_by(report_id=report_id, session_id=session_id).first() is not None
        except Exception as e:
            log_error(ErrorCategory.DB_QUERY, f'检查阅读记录失败: {e!s}')
            return False
