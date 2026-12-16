"""外文书店周刊。生成时读取固定公开来源，阅读和导出只使用本地数据。"""

import logging
import re
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup
from flask import current_app

from ..utils.api_helpers import validate_isbn

logger = logging.getLogger(__name__)

NAME = '外文书店·外文原版书选品周刊'
SOURCES = {
    'aba': 'https://www.indiebound.org/bestseller-list-v2',
    'pw': 'https://www.publishersweekly.com/pw/feeds/recent/index.xml',
    'aap': 'https://publishers.org/news/',
}
MAX_BYTES = 1_000_000
ABA_CATEGORIES = {
    'Hardcover Fiction': '精装小说',
    'Hardcover Nonfiction': '精装非虚构',
    'Paperback Fiction': '平装小说',
    'Paperback Nonfiction': '平装非虚构',
    'Mass Market Paperback': '大众平装',
    'Early & Middle Grade': '初级与中级读物',
    'Young Adult': '青少年读物',
    "Children's Illustrated": '儿童绘本',
    "Children's Interest": '儿童兴趣读物',
}
Row = dict[str, Any]


def download(source: str) -> str:
    if current_app.testing and not current_app.config.get('WEEKLY_LIVE_CHECK'):
        return ''
    with requests.get(
        SOURCES[source],
        headers={'User-Agent': 'BookRank/1.0 (weekly book selection)'},
        timeout=(3, 5),
        stream=True,
        allow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise ValueError('Source unavailable')
        body = bytearray()
        for chunk in response.iter_content(32768):
            if len(body) + len(chunk) > MAX_BYTES:
                raise ValueError('Source too large')
            body.extend(chunk)
        return body.decode('utf-8-sig')


def _text(value: str) -> str:
    return ' '.join(re.sub(r'[\x00-\x1f]', ' ', value).split())[:220]


def _date(value: str) -> date | None:
    try:
        return datetime.strptime(value.strip(), '%B %d, %Y').date()
    except ValueError:
        return None


def _isbn(value: str) -> str:
    if not (validate_isbn(value) and re.fullmatch(r'97[89][0-9]{10}', value)):
        return ''
    return value if sum(int(n) * (1 if i % 2 == 0 else 3) for i, n in enumerate(value)) % 10 == 0 else ''


def parse_aba(body: str, today: date) -> list[Row]:
    """只使用公布销售周和具体书号的独立书店榜单，不把系列榜当单一版本。"""
    soup = BeautifulSoup(body, 'html.parser')
    match = re.search(r'week ending ([A-Za-z]+ \d{1,2}, \d{4})', soup.get_text(' ', strip=True), re.I)
    day = _date(match[1]) if match else None
    if not day or not 0 <= (today - day).days <= 21:
        return []
    picks: list[Row] = []
    for table in soup.select('table'):
        caption = table.find('caption')
        if not caption:
            continue
        category = _text(caption.get_text())
        if not category or 'series' in category.lower():
            continue
        for row in table.select('tr'):
            cell = row.select_one('.views-field-field-rank')
            description = row.select_one('.views-field-field-description')
            anchor = description.select_one('a[href]') if description else None
            if not cell or not description or not anchor:
                continue
            rank = cell.get_text(strip=True)
            isbn = _isbn(str(anchor.get('href')).rstrip('/').split('/')[-1])
            title = _text(anchor.get_text(' ', strip=True))
            if not (isbn and title and rank.isdigit() and 1 <= int(rank) <= 40):
                continue
            stats = row.select_one('.list-stats')
            previous = stats.get_text(strip=True).split('/')[0].strip() if stats else ''
            delta = int(previous) - int(rank) if previous.isdigit() and 0 < int(previous) <= 40 else 0
            # 仅取与链接书号一致的署名、厂牌行，不摘录宣传文案和零售价。
            credit = next((line for line in description.stripped_strings if line.endswith(isbn)), '')
            credit = re.split(r',\s*\$', credit.removesuffix(isbn).rstrip(' ,'), maxsplit=1)[0]
            picks.append(
                dict(
                    title=title,
                    credit=_text(credit),
                    category=category,
                    isbn=isbn,
                    rank=int(rank),
                    change=delta,
                    day=day.isoformat(),
                    source='ABA',
                    url=SOURCES['aba'],
                )
            )
    return picks


def _news(source: str, title: str, link: str, day: date | None, today: date) -> Row | None:
    if not day or not 0 <= (today - day).days <= 30 or not title.strip():
        return None
    host = 'www.publishersweekly.com' if source == 'PW' else 'publishers.org'
    url = urlsplit(link.strip())
    if url.scheme not in ('https', 'http') or url.netloc != host:
        return None
    if not url.path.startswith('/pw/' if source == 'PW' else '/news/'):
        return None
    return dict(title=_text(title), url='https://' + host + url.path, source=source, day=day.isoformat())


def parse_pw(body: str, today: date) -> list[Row]:
    if not body or re.search(r'<!DOCTYPE|<!ENTITY', body, re.I):
        return []
    rows = []
    for node in ElementTree.fromstring(body).findall('./channel/item'):
        try:
            day = parsedate_to_datetime(node.findtext('pubDate') or '').date()
        except (TypeError, ValueError, OverflowError):
            continue
        title = node.findtext('title') or ''
        if not re.search(
            r'rights report|award|bestsell|book lists?|trend|sales|deals?|acquir|adaptation|prize|manga|translation',
            title,
            re.I,
        ):
            continue
        story = _news('PW', title, node.findtext('link') or '', day, today)
        if story:
            rows.append(story)
    return rows


def parse_aap(body: str, today: date) -> list[Row]:
    rows = []
    for article in BeautifulSoup(body, 'html.parser').select('article.news'):
        stamp = article.select_one('.newspost-date')
        anchor = article.select_one('.entry-title a[href]')
        if not stamp or not anchor:
            continue
        story = _news('AAP', anchor.get_text(' ', strip=True), str(anchor['href']), _date(stamp.get_text()), today)
        if story:
            rows.append(story)
    return rows


def _choose(books: list[Row], limit: int) -> list[Row]:
    """同一书号只出现一次，先让不同分类各出一本。"""
    seen = set()
    categories = set()
    selected: list[Row] = []
    others: list[Row] = []
    for book in sorted(books, key=lambda b: (-b['change'], b['rank'])):
        key = book['isbn'] or (book['title'].casefold(), book.get('author'))
        if key in seen:
            continue
        seen.add(key)
        (others if book['category'] in categories else selected).append(book)
        categories.add(book['category'])
    return (selected + others)[:limit]


def collect(today: date, books: list[Row], previous: Row) -> Row:
    """单个站点失效只影响该来源。保留同一期已核实的条目及其原始日期。"""
    feeds = {}
    unavailable = []
    for key, parse in [('aba', parse_aba), ('pw', parse_pw), ('aap', parse_aap)]:
        try:
            feeds[key] = parse(download(key), today)
        except Exception as exc:
            logger.warning('周刊来源 %s 暂不可用 (%s)', key, type(exc).__name__)
            feeds[key] = []
        if not feeds[key]:
            unavailable.append(key.upper())
            section = 'picks' if key == 'aba' else 'news'
            feeds[key] = [row for row in previous.get(section, []) if row['source'] == key.upper()]
    ny = []
    for book in books:
        if (
            book.get('update_frequency', 'weekly') != 'weekly'
            or not book.get('rank')
            or book.get('category_id') == 'series-books'
        ):
            continue
        ny.append(
            dict(
                title=book.get('title_en') or book['title'],
                author=book['author'],
                category=book.get('category_name') or book.get('category', ''),
                category_en=current_app.config['CATEGORY_NAMES_EN'].get(book.get('category_id')),
                isbn=_isbn(book.get('isbn13') or book.get('id') or ''),
                rank=book['rank'],
                change=book.get('rank_change', 0),
                source='NYT',
                day=book.get('list_published_date') or '',
                url='https://www.nytimes.com/books/best-sellers/',
            )
        )
    # 保留两份榜单的原始归属，不把两个榜的排名或名次变化相加。
    picks = _choose(feeds['aba'], 3)
    seen = {p['isbn'] for p in picks}
    picks += _choose([row for row in ny if not row['isbn'] or row['isbn'] not in seen], 5 - len(picks))
    news = {}
    for key, count in [('pw', 2), ('aap', 1)]:
        unique = {entry['url']: entry for entry in feeds[key]}
        for item in sorted(unique.values(), key=lambda row: row['day'], reverse=True)[:count]:
            news[item['url']] = item
    return {'as_of': today.isoformat(), 'picks': picks, 'news': list(news.values()), 'unavailable': unavailable}


def foreign_catalogue():
    from sqlalchemy import func

    from ..models.new_book import NewBook
    from .new_book.query_service import NewBookQueryService

    columns = NewBook.__table__.c
    query = NewBookQueryService._exclude_hidden_site_primary_books(
        NewBook.query.filter(columns.is_displayable.is_(True))
    )
    language = func.lower(func.trim(func.coalesce(columns.language, '')))
    return query.filter(
        ~language.in_(['zh', 'chi', 'zho', 'chinese', '中文', '汉语', '简体中文', '繁体中文']),
        ~language.like('zh-%'),
        ~language.like('zh/_%', escape='/'),
        ~columns.title.contains('中文版'),
        func.length(func.trim(columns.title)) > 0,
    )


def release_refs(start: date, end: date, today: date, previous: Row) -> list[Row]:
    """快照只存书目编号和当时的出版日。阅读、导出时另行确认仍可公开。"""
    from ..models.new_book import NewBook
    from ..models.schemas import db

    books = NewBook.__table__.c
    day = books.publication_date
    try:
        query = foreign_catalogue().with_entities(books.id, day)
        recent = query.filter(day.between(start, min(end, today))).order_by(day.desc(), books.id).limit(3).all()
        upcoming = query.filter(day > today, day <= today + timedelta(weeks=6)).order_by(day, books.id).limit(3).all()
        return [
            {'id': row.id, 'day': row.publication_date.isoformat(), 'section': section}
            for section, rows in (('recent', recent), ('upcoming', upcoming))
            for row in rows
        ]
    except Exception as exc:
        db.session.rollback()
        logger.warning('周刊书目采集失败 (%s)', type(exc).__name__)
        refs = previous.get('releases')
        return refs if isinstance(refs, list) else []


def overview(issue: Row, english: bool = False) -> str:
    picks = issue['picks']
    if picks:
        lead = picks[0]
        if english:
            category = lead.get('category_en') or lead['category']
            return f'Check stock for {lead["title"]} first. It ranks #{lead["rank"]} in {lead["source"]} · {category}. Check the edition and lead time before reordering.'
        category = ABA_CATEGORIES.get(lead['category'], lead['category'])
        gain = f'，上升 {lead["change"]} 位' if lead['change'] > 0 else ''
        return f'《{lead["title"]}》在 {lead["source"]} {category}榜排第 {lead["rank"]}{gain}。先核对本店同版库存、近七天销量和补货周期。'
    if issue['news'] or issue['releases']:
        return (
            'Review release dates and publishing news. No ranking is available.'
            if english
            else '本期先看出版档期和行业消息。海外榜单暂缺，不据此判断销量。'
        )
    return 'No verified updates for this issue.' if english else '本期暂未取得可核实的更新。'


def _releases(issue: Row) -> list[Row]:
    from ..models.new_book import NewBook, Publisher

    refs = issue['releases']
    if not refs:
        return []
    columns = NewBook.__table__.c
    try:
        books = (
            foreign_catalogue()
            .with_entities(
                columns.id,
                columns.title,
                columns.author,
                columns.isbn13,
                columns.publication_date,
                Publisher.__table__.c.name_en.label('press'),
            )
            .filter(columns.id.in_([ref['id'] for ref in refs]))
            .all()
        )
    except Exception as exc:
        logger.warning('周刊书目暂不可用 (%s)', type(exc).__name__)
        return []
    by_id = {row.id: row for row in books}
    rows = []
    for ref in refs:
        book = by_id.get(ref['id'])
        if book and str(book.publication_date) == ref['day'] and not validate_isbn(book.title):
            rows.append(
                dict(
                    **ref,
                    title=book.title,
                    author=book.author,
                    source=book.press,
                    isbn=_isbn(book.isbn13 or ''),
                    url=f'/new-book/{book.id}',
                )
            )
    return rows


def _advice(row: Row, en: bool) -> tuple[str, str]:
    if row['section'] == 'news':
        if row['source'] == 'AAP':
            return (
                (
                    'Compare paperbacks and hardbacks after freight and returns.',
                    'Test self-reading and gift editions separately.',
                )
                if en
                else (
                    '按同书平装、精装复核到仓价和退货损耗，不把美国市场收入当成本店销量。',
                    '做一组自读版和礼品版对比，分开看加购与成交。',
                )
            )
        if 'rights' in row['title'].lower():
            return (
                (
                    'Track imprint, territory and announced editions. Wait for a print ISBN.',
                    'Test the topic using related books already in stock.',
                )
                if en
                else (
                    '登记版权方、出版地区和预计档期，等纸书 ISBN 确认后再询价。',
                    '从报道里挑一个题材，用在库同类书试发书单。',
                )
            )
        return (
            (
                'Cross-check titles against active editions and current stock.',
                'Test a three-title shelf and review add-to-cart rates after a week.',
            )
            if en
            else (
                '从原文挑出与店内品类重合的书，核查在售版本与库存。',
                '用三本在库书做主题书单，七天后对比每百次访问的加购数。',
            )
        )
    if row['section'] == 'upcoming':
        if row['days'] > 21:
            return (
                (
                    'Request a sample and print specifications. Check again three weeks before release.',
                    'Test demand with a related title. Count enquiries before opening preorders.',
                )
                if en
                else (
                    '先索取样章和纸书规格，出版前三周复核档期和首印配额。',
                    '用同题材在库书测试读者兴趣，登记预约人数再决定是否开预售。',
                )
            )
        return (
            ('Confirm print ISBN, order deadline and inbound date.', 'Collect enquiries before promising delivery.')
            if en
            else (
                '向出版社核对纸书 ISBN、首批截单日、起订量和到仓日。',
                '先收集预售意向，海外出版日不可直接承诺为到货日。',
            )
        )
    if row['section'] == 'recent':
        return (
            ('Request a sample and landed price.', 'Compare the edition and reading level with a similar title.')
            if en
            else ('先询样书、含税到仓价和可供量，核对是否为重版。', '对照同题材常销书，展示内页、装帧和阅读难度。')
        )
    if not row['isbn']:
        return (
            ('Verify the print edition and ISBN before requesting a quote.', 'Check which edition readers ask for.')
            if en
            else ('先确认语种、装帧和纸书 ISBN，再向供货方询价。', '收集读者对版本的询问，分开记录精装和平装。')
        )
    if row['change'] > 0:
        category = row['category'].casefold()
        if 'paperback' in category or '平装' in category:
            return (
                (
                    'Check paperback price and stock against other editions.',
                    'Compare the paperback price and size with the hardback. Track conversion by ISBN.',
                )
                if en
                else (
                    '对照同书精装价与现货，核实平装版到仓价、开本和供货周期。',
                    '在详情页标出平装版价差和尺寸，按书号对比一周成交率。',
                )
            )
        if 'hardcover' in category or '精装' in category:
            return (
                (
                    'Check shipping weight and damage allowance before a small trial.',
                    'Show hardcover binding and jacket details. Track gift enquiries.',
                )
                if en
                else (
                    '核实精装重量、运费和破损补偿，结合近七天动销评估小批试单。',
                    '拍精装书脊、护封和内页，记录一周内的送礼咨询和加购数。',
                )
            )
        return (
            (
                'Compare seven-day demand with the prior four weeks before a trial order.',
                'Test a rising-title feature and track add-to-carts per 100 visits.',
            )
            if en
            else (
                '对照近七天与过去四周的有货日均销量，需求跟涨再评估试单。',
                '做一期上升书目推荐，七天后看每百次访问的加购数。',
            )
        )
    if row['change'] < 0:
        return (
            (
                'Review available and incoming stock before reordering.',
                'Check conversion and returns before adding traffic.',
            )
            if en
            else ('先核库存、在途和退货，暂缓仅凭榜单追加采购。', '先查转化和退货原因，再决定是否继续推广。')
        )
    return (
        (
            'Compare days of stock with lead time and confirmed inbound stock.',
            'Test an edition comparison for readers and gift buyers.',
        )
        if en
        else ('按同版近 28 天净销和有货天数算库存可售天数，对照交期与在途。', '比较自读和送礼两种场景，分别跟踪转化。')
    )


def reading_rows(issue: Row, english: bool = False) -> list[Row]:
    """网页、PDF 和采购跟进表共用相同的选品依据和建议。"""
    if not issue:
        return []
    rows = []
    for item in issue['picks']:
        delta = item['change']
        category = (
            (item.get('category_en') or item['category'])
            if english
            else ABA_CATEGORIES.get(item['category'], item['category'])
        )
        note = f'{item["source"]} · {category} #{item["rank"]}'
        if delta:
            note += f' ({delta:+d})'
        credit = item.get('credit') or item.get('author')
        if credit:
            note += ' · ' + credit
        rows.append(dict(**item, section='picks', note=note))
    for item in _releases(issue):
        note = f'{item["author"]} · {item["source"]}'
        if item['section'] == 'upcoming':
            days = (date.fromisoformat(item['day']) - date.fromisoformat(issue['as_of'])).days
            item['days'] = days
            note += f' · {days} days from issue' if english else f' · 出刊时距出版 {days} 天'
        rows.append(dict(**item, note=note))
    for item in issue['news']:
        source = 'Publishers Weekly' if item['source'] == 'PW' else 'Association of American Publishers'
        rows.append(dict(**item, note=source, section='news'))
    for row in rows:
        row['buy'], row['merch'] = _advice(row, english)
    return rows
