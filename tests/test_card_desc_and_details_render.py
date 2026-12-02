"""卡片简介完整展示 + 详情页"详细信息"面板渲染（前端三问题的回归锁）。

对应两个前端缺陷：

**封面下方简介被截断**（`templates/index.html` + `static/js/index.js` + CSS）
  服务端按 `[:80]` 截断、客户端按 `slice(0, 100)` 截断，再叠加 `.card-desc` 的
  `-webkit-line-clamp: 2`，三层一起把长简介砍成开头一句。修复后简介整段下发。

**详情页"详细信息"内容缺失**（`templates/book_detail.html`）
  原实现是 `{% if details_zh %} … {% elif details %} … {% endif %}`，**没有 else 分支**，
  且 `details_zh` 只做真值判断不做 trim/占位串归一化。于是
  `details_zh='   '`（只有空白）会渲染出一个空的中文块并吞掉英文分支，
  `details='No detailed description available.'` 时整个面板空白 —— 页面看起来就是
  "详细介绍没出来"。

这里刻意从**渲染结果**断言（简介文本是否完整出现、面板是否有可见正文），
而不是断言模板字符串，避免把实现细节当成契约。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from bs4 import BeautifulSoup

from app.models.book import Book
from app.services.book_language_pack import BookLanguagePack

CSS_DIR = Path(__file__).resolve().parent.parent / 'static' / 'css'
JS_DIR = Path(__file__).resolve().parent.parent / 'static' / 'js'
MISSING_RANKING_TRANSLATIONS = json.loads(
    (Path(__file__).resolve().parent / 'fixtures' / 'ranking-missing-translations-20261031.json').read_text(
        encoding='utf-8'
    )
)['books']
MISSING_RANKING_TITLES = json.loads(
    (Path(__file__).resolve().parent / 'fixtures' / 'ranking-missing-titles-20261102.json').read_text(encoding='utf-8')
)['books']

#: 明显超过旧的 80 字服务端截断阈值，用来证明没有按长度砍
LONG_DESCRIPTION = (
    '这是一段刻意写得很长的图书简介，用来验证封面下方的简介不再被截断。'
    '它包含足够多的字数，使得任何按固定字数裁剪的实现都会在中间断开，'
    '而完整渲染的实现会把最后这句话也原样呈现出来。'
)
LONG_DESCRIPTION_TAIL = '而完整渲染的实现会把最后这句话也原样呈现出来。'


def _make_book(**overrides):
    defaults = {
        'id': '9780143127550',
        'title': 'Test Book',
        'author': 'Test Author',
        'publisher': 'Test Publisher',
        'cover': '',
        'list_name': 'Hardcover Fiction',
        'category_id': 'hardcover-fiction',
        'category_name': 'Hardcover Fiction',
        'rank': 1,
        'weeks_on_list': 3,
        'rank_last_week': '2',
        'published_date': '2024-01-14',
        'description': 'A test description',
        'details': 'Test details',
        'publication_dt': '2023-10-01',
        'page_count': '320',
        'language': 'en',
        'buy_links': [],
        'isbn13': '9780143127550',
        'isbn10': '014312755X',
        'price': '28.00',
        'title_zh': None,
        'description_zh': None,
        'details_zh': None,
    }
    defaults.update(overrides)
    return Book(**defaults)


def _mock_book_service(books):
    svc = MagicMock()
    svc.get_books_by_category.return_value = books
    svc.get_cache_time.return_value = '2024-01-14'
    svc.get_latest_cache_time.return_value = '2024-01-14'
    svc.search_books.return_value = []
    return svc


@pytest.fixture
def book_service(app):
    """临时注册 book_service，测完无条件还原。

    注意别依赖 session 级 app 上的残留注册表：`test_main_routes_extended.py`
    的 TestWeeklyReports 会把 book_service pop 掉且不还原，跨文件跑时后续
    依赖真实服务注册表的用例会静默渲染成错误页。
    """
    original = app.extensions.get('book_service')
    try:
        yield lambda books: app.extensions.__setitem__('book_service', _mock_book_service(books))
    finally:
        if original is None:
            app.extensions.pop('book_service', None)
        else:
            app.extensions['book_service'] = original


def _details_panel(html: str):
    """取详情页 #panel-details 的可见正文，以及英文原文折叠块内的文本。

    布局改版（详情页首屏压缩）后，**没有实质详情时 `#panel-details` 与「详细信息」
    标签都不再渲染** —— 一个点了没内容的空标签页对用户没有价值，且详情端点曾用
    「语言标记」（'英文'）当正文渲染出「详细信息: 英文」。因此本函数对"无详情"的页面
    返回 panel=None，由调用方按各自的契约断言（要么有内容，要么整块缺失）。
    """
    soup = BeautifulSoup(html, 'html.parser')
    panel = soup.find(id='panel-details')
    if panel is None:
        return soup, None, '', ''
    toggled = panel.find(class_='lang-toggle-content')
    toggled_text = toggled.get_text(strip=True) if toggled else ''
    # 可见正文 = 面板全文 - 默认折叠（display:none）的英文块
    visible = panel.get_text(' ', strip=True)
    if toggled_text:
        visible = visible.replace(toggled_text, ' ', 1).strip()
    return soup, panel, visible, toggled_text


class TestCardDescriptionNotTruncated:
    """问题一：封面下方的图书简介必须完整展示。"""

    @patch('app.routes.main.enrich_book_details')
    @patch('app.routes.main.merge_or_translate_book')
    def test_long_chinese_description_rendered_in_full(self, mock_merge, mock_fetch, client, book_service):
        book = _make_book(description=LONG_DESCRIPTION, description_zh=LONG_DESCRIPTION)
        book_service([book])

        html = client.get('/?category=hardcover-fiction&lang=zh').get_data(as_text=True)

        assert LONG_DESCRIPTION in html, '简介应按原文完整下发，不应按字数截断'
        assert LONG_DESCRIPTION_TAIL in html, '简介结尾必须出现在页面上（旧的 [:80] 截断会砍掉它）'

    @patch('app.routes.main.enrich_book_details')
    @patch('app.routes.main.merge_or_translate_book')
    def test_english_description_rendered_in_full(self, mock_merge, mock_fetch, client, book_service):
        long_en = (
            'A deliberately long English summary used to prove that the card no longer '
            'truncates the description at a fixed character count, so that this trailing '
            'sentence still shows up on the rendered page.'
        )
        book = _make_book(description=long_en)
        book_service([book])

        html = client.get('/?category=hardcover-fiction&lang=en').get_data(as_text=True)

        assert long_en in html
        assert 'still shows up on the rendered page.' in html

    @patch('app.routes.main.enrich_book_details')
    @patch('app.routes.main.merge_or_translate_book')
    def test_placeholder_summary_is_not_rendered_as_description(self, mock_merge, mock_fetch, client, book_service):
        """'No summary available.' 是抓取侧的"没有"标记，不该当成简介正文。"""
        book = _make_book(description='No summary available.')
        book_service([book])

        html = client.get('/?category=hardcover-fiction&lang=en').get_data(as_text=True)

        soup = BeautifulSoup(html, 'html.parser')
        card_descs = [el.get_text(strip=True) for el in soup.select('.card-desc')]
        assert 'No summary available.' not in card_descs

    @pytest.mark.parametrize(
        ('category', 'isbn', 'title', 'description'),
        [
            (
                'hardcover-fiction',
                '9781668251065',
                'PECK & PECK',
                'In 1982, a recent college graduate named Batter Gray winds up in the middle of '
                'internecine wars at a prestigious poetry journal.',
            ),
            (
                'hardcover-fiction',
                '9781464244698',
                'HEXED',
                'The sixth book in the Never After series. A forbidden love develops between '
                "the underboss to a mafia syndicate and his fiancee's cousin.",
            ),
            (
                'hardcover-fiction',
                '9781464244681',
                'CROSSED',
                'The fifth book in the Never After series. Father Cade becomes a priest in '
                'a Vermont town, where he is tempted by Amaya.',
            ),
            (
                'hardcover-nonfiction',
                '9781538784723',
                'IN THE SHADOW OF EIGHT',
                'A dark tell-all by one of the sextuplets from the reality TV series “Jon & Kate Plus 8.”',
            ),
            (
                'hardcover-nonfiction',
                '9798217059706',
                'VIBE',
                'The author of “Think Again” delves into what might reinforce the strengths or exacerbate '
                'the weaknesses of bonds within relationships.',
            ),
            (
                'hardcover-nonfiction',
                '9780063384538',
                'OUT OF THE SHADOWS',
                'A former senior U.S. intelligence official gives his account of investigations into '
                'unidentified anomalous phenomena and non-human intelligent life.',
            ),
            (
                'hardcover-nonfiction',
                '9780063490031',
                'UNITING THE STATES',
                'A co-host of “Fox & Friends” portrays contributions made by six key people around '
                'the time of the formation of our country.',
            ),
            (
                'hardcover-nonfiction',
                '9781324123637',
                'THE GAME',
                'The rise of the National Football League over the last four decades told through '
                'the stories of some of the players, teams, coaches and controversies.',
            ),
            (
                'hardcover-nonfiction',
                '9780063454958',
                'ETHEL KENNEDY',
                'The daughter of Ethel Kennedy depicts her mother’s working-class background, '
                'marriage to Robert F. Kennedy and work in human rights.',
            ),
            (
                'hardcover-nonfiction',
                '9781400260270',
                'LOOKING FOR TERRY',
                'The Hall of Fame quarterback who became a N.F.L. broadcaster describes '
                'personal difficulties he encountered.',
            ),
            (
                'picture-books',
                '9781967836888',
                'PATCH WORK',
                'Embracing what makes you unique. (Ages 4 to 8)',
            ),
        ],
        ids=[
            'peck-peck',
            'hexed',
            'crossed',
            'in-the-shadow-of-eight',
            'vibe',
            'out-of-the-shadows',
            'uniting-the-states',
            'the-game',
            'ethel-kennedy',
            'looking-for-terry',
            'patch-work',
        ],
    )
    def test_new_arrival_card_descriptions_from_language_pack(
        self, client, book_service, db, category, isbn, title, description
    ):
        """各分类实际漏译的新上榜图书须能离线补齐中文简介并渲染到卡片。"""
        book = _make_book(id=isbn, isbn13=isbn, category_id=category, title=title, description=description)
        pack_path = CSS_DIR.parent / 'data' / 'book_language_pack.zh.json'
        BookLanguagePack(pack_path).hydrate_books([book])
        book_service([book])

        html = client.get(f'/?category={category}&lang=zh').get_data(as_text=True)

        desc = BeautifulSoup(html, 'html.parser').select_one('.card-desc')
        assert desc is not None
        assert re.search(r'[\u4e00-\u9fff]', desc.get_text()), f'{title} 的卡片简介仍是英文'
        assert desc.get_text(strip=True) == book.description_zh

    @pytest.mark.parametrize('record', MISSING_RANKING_TRANSLATIONS, ids=lambda record: record['isbn'])
    def test_20261031_first_week_ranking_descriptions_render_in_chinese(self, client, book_service, db, record):
        """冻结的 16 本首周上榜书须通过真实首页模板显示离线中文简介。"""
        assert record['weeks_on_list'] == 1
        assert record['description_zh'] is None
        book = _make_book(
            id=record['isbn'],
            isbn13=record['isbn'],
            category_id=record['category'],
            title=record['title'],
            author=record['author'],
            description=record['description'],
            weeks_on_list=record['weeks_on_list'],
        )
        pack_path = CSS_DIR.parent / 'data' / 'book_language_pack.zh.json'
        BookLanguagePack(pack_path).hydrate_books([book])
        book_service([book])

        response = client.get(f'/?category={record["category"]}&lang=zh')

        assert response.status_code == 200
        desc = BeautifulSoup(response.get_data(as_text=True), 'html.parser').select_one('.card-desc')
        assert desc is not None
        assert re.search(r'[\u4e00-\u9fff]', desc.get_text()), f'{record["title"]} 的卡片简介仍是英文'
        assert desc.get_text(strip=True) == record['expected_description_zh']
        assert desc.get_text(strip=True) == book.description_zh
        assert book.description == record['description']
        assert book.title == record['title']

    @pytest.mark.parametrize(
        ('category', 'isbn', 'title', 'description', 'previous_zh', 'expected_zh'),
        [
            (
                'childrens-middle-grade-hardcover',
                '9781419770555',
                'SPOOKY RIVERS',
                'The histories of 25 mysterious rivers around the world. (Ages 8 to 11)',
                '《神秘河流》（原',
                '世界各地 25 条神秘河流的历史。（适读年龄：8 至 11 岁）',
            ),
            (
                'picture-books',
                '9781442402973',
                'CREEPY CARROTS!',
                'A rabbit’s comeuppance. (Ages 4 to 8)',
                '《诡异的胡萝卜！》（CREEPY CARROTS!）',
                '一只兔子自食其果的故事。（适读年龄：4 至 8 岁）',
            ),
            (
                'picture-books',
                '9781442402980',
                'CREEPY PAIR OF UNDERWEAR',
                "Jasper Rabbit deals with a pair of glowing underwear that won't go away. (Ages 4 to 8)",
                '《恐怖的发光内衣》（CREEPY PAIR OF UNDERWEAR）',
                '兔子贾斯珀要应付一条发光、怎么也甩不掉的内裤。（适读年龄：4 至 8 岁）',
            ),
            (
                'series-books',
                '9781419782695',
                'DIARY OF A WIMPY KID',
                'The travails and challenges of adolescence. (Ages 9 to 12)',
                '《小懦夫的日记》（Diary of a Wimpy Kid）',
                '本书描绘了青少年时期所面临的种种困境与挑战（适合9至12岁读者阅读）。',
            ),
            (
                'picture-books',
                '9780062954541',
                'THE BAD SEED PRESENTS: THE GOOD, THE BAD, AND THE SPOOKY',
                'Bad Seed seeks the perfect Halloween costume. (Ages 4 to 8)',
                '《坏种子的故事：善良、邪恶与诡异》（The Bad Seed Presents: The Good, the Bad, and the Spooky）',
                '坏种子寻找完美的万圣节服装。（适读年龄：4 至 8 岁）',
            ),
            (
                'young-adult-hardcover',
                '9780316608312',
                'DEVOURED',
                'Vanessa secretly hones her werewolf skills to exact revenge on the Wolf Queen’s court. (Ages 14 to 18)',
                '乔丹·斯蒂芬妮·格雷（Jordan Stephanie Gray）是一位备受瞩目的青年作家，其作品以紧张刺激的剧情和深刻的人物塑造而著称。',
                '凡妮莎暗中磨炼自己的狼人本领，准备向狼女王的宫廷复仇。（适读年龄：14 至 18 岁）',
            ),
            (
                'young-adult-hardcover',
                '9798217449484',
                'WONDROUS',
                'Alice returns to Wonderland to find out there are other Alices there! (Ages 12 and up)',
                '希瑟·福塞特（Heather Fawcett）是一位备受赞誉的儿童文学作家，她的作品以丰富的想象力、细腻的情感描写和深刻的主题而著称。',
                '爱丽丝重返仙境，却发现那里还有其他爱丽丝！（适读年龄：12 岁及以上）',
            ),
            (
                'trade-fiction-paperback',
                '9781538784051',
                'VERITY',
                'Lowen Ashleigh is hired by the husband of an injured writer to complete her popular series and uncovers a horrifying truth; the basis of the movie.',
                '洛文·阿什利受一名受伤作家的丈夫雇佣，来完成她的热门剧集，并揭露了一个可怕的真相。',
                '洛文·阿什利受一位受伤作家的丈夫雇用，续写她的畅销系列小说，却揭开了一个可怕的真相。本书是电影改编的原著。',
            ),
            (
                'paperback-nonfiction-monthly',
                '9781250448194',
                'ENSHITTIFICATION',
                "The author of “The Reverse Centaur's Guide to Life After AI” describes how decisions by tech leaders made services worse.",
                '《技术领导者的错误决策如何毁掉服务体验》',
                "《The Reverse Centaur's Guide to Life After AI》的作者讲述科技行业领导者的决策如何让服务变差。",
            ),
        ],
        ids=[
            'spooky-rivers',
            'creepy-carrots',
            'creepy-underwear',
            'diary-of-a-wimpy-kid',
            'bad-seed',
            'devoured',
            'wondrous',
            'verity',
            'enshittification',
        ],
    )
    def test_reviewed_description_corrections_reach_cached_cards(
        self, client, book_service, db, category, isbn, title, description, previous_zh, expected_zh
    ):
        """已有书名、作者简介或缺句旧值不能挡住已审核的中文简介修正。"""
        book = _make_book(
            id=isbn,
            isbn13=isbn,
            category_id=category,
            title=title,
            description=description,
            description_zh=previous_zh,
        )
        pack_path = CSS_DIR.parent / 'data' / 'book_language_pack.zh.json'
        BookLanguagePack(pack_path).hydrate_books([book])
        book_service([book])

        html = client.get(f'/?category={category}&lang=zh').get_data(as_text=True)
        desc = BeautifulSoup(html, 'html.parser').select_one('.card-desc')

        assert desc is not None
        assert desc.get_text(strip=True) == expected_zh
        assert book.description_zh == expected_zh


def test_desktop_ranking_card_keeps_one_focusable_native_link(client):
    book = {'title': 'Keyboard Book', 'author': 'A', 'isbn13': '9780306406157', 'rank': 1}
    with patch('app.routes.main._get_books_for_category', return_value=([book], None)):
        html = client.get('/?lang=en').get_data(as_text=True)
    card = BeautifulSoup(html, 'html.parser').select_one('#books-grid .card')
    link = card.select_one('a.card-link[href]')
    assert card.select('a[href], button, input, select, textarea, [tabindex]') == [link]
    assert not card.has_attr('tabindex')
    assert link.get('tabindex', '0') == '0'
    css = (CSS_DIR / 'charts.css').read_text(encoding='utf-8')
    for body in re.findall(r'\.card-link\s*\{([^}]+)\}', css):
        assert not re.search(r'display:\s*(contents|none)\b', body), 'Chrome需要链接自身有布局盒才能接收键盘焦点'


class TestCardDescCssDoesNotClamp:
    """问题一的 CSS 侧：`.card-desc` 不得再钳制行数。"""

    @staticmethod
    def _strip_comments(css_text: str) -> str:
        """注释里会提到 `-webkit-line-clamp`（说明修复缘由），比较前先去掉。"""
        return re.sub(r'/\*.*?\*/', '', css_text, flags=re.DOTALL)

    @staticmethod
    def _rule_body(css_text: str, selector: str) -> str:
        match = re.search(re.escape(selector) + r'\s*\{([^}]*)\}', css_text)
        assert match, f'{selector} 规则不存在，测试本身可能失效'
        return match.group(1)

    def test_components_card_desc_has_no_line_clamp(self):
        body = self._rule_body(
            self._strip_comments((CSS_DIR / 'components.css').read_text(encoding='utf-8')), '.card-desc'
        )
        assert 'line-clamp' not in body
        assert 'overflow: hidden' not in body

    def test_index_card_desc_has_no_line_clamp(self):
        css_text = self._strip_comments((CSS_DIR / 'index.css').read_text(encoding='utf-8'))
        # index.css 里 .card-desc 有多处（基础 + 移动端断点），逐条检查
        bodies = re.findall(r'\.card-desc\s*\{([^}]*)\}', css_text)
        assert bodies, '.card-desc 规则不存在，测试本身可能失效'
        for body in bodies:
            assert 'line-clamp' not in body
            assert 'overflow: hidden' not in body

    def test_compact_view_keeps_its_clamp(self):
        """紧凑五列是用户主动选择的密度档，钳制是有意保留的 —— 别顺手删掉。"""
        css_text = self._strip_comments((CSS_DIR / 'charts.css').read_text(encoding='utf-8'))
        rule = re.search(
            r'\[data-grid-view="compact"\]\s+\.card\s+\.card-desc\s*\{([^}]*)\}',
            css_text,
        )
        assert rule, '紧凑模式的 .card-desc 规则不存在'
        assert 'line-clamp' in rule.group(1)


class TestCardDescJsNeverTruncates:
    """问题一的前端层：**JS 按字数截断简介**（这一层曾被整批漏掉）。

    服务端 `[:80]` 与 CSS `-webkit-line-clamp` 都修好之后，页面上简介仍只显示开头一句：
    `index.js` 在 JSON 重渲染时 `desc.slice(0, 100) + '...'`、翻译回填时 `limit = 80`，
    `book-i18n.js` 更新卡片简介时又传了 `80` —— 三处叠加把长简介砍成约 100 字，
    实测渲染出的正文长度是 103 字符（100 + '...'）。

    这里从"源码里不能再出现针对简介的字数截断"来锁，避免再从任一入口回归。
    """

    def test_index_js_does_not_truncate_description(self):
        src = (JS_DIR / 'index.js').read_text(encoding='utf-8')
        assert not re.search(r'desc\.slice\(\s*0\s*,', src), '卡片简介又出现按字数截断（slice）'
        assert not re.search(r'desc\.length\s*>\s*\d+', src), '卡片简介又出现按长度加省略号'

    def test_book_i18n_does_not_pass_truncate_for_description(self):
        src = (JS_DIR / 'book-i18n.js').read_text(encoding='utf-8')
        assert not re.search(r'DESC_SELECTORS\)\s*,\s*data\.description\s*,\s*\d+', src), (
            '更新卡片简介时又传了字数上限，长简介会被砍短'
        )


class TestCompactGridWeeksPlacement:
    """紧凑五列排版约定（2026-09-17 调整）：

    周数回到**封面右上角**（与精选三列一致），meta 行的 chip 不再重复出现；
    封面图让出顶部 20px 作为徽标落位带，徽标不压封面。
    """

    @staticmethod
    def _charts() -> str:
        return re.sub(r'/\*.*?\*/', '', (CSS_DIR / 'charts.css').read_text(encoding='utf-8'), flags=re.DOTALL)

    @staticmethod
    def _targets_compact(selector: str) -> bool:
        """选择器是否**正向**命中紧凑模式。

        必须先剥掉 `:not([data-grid-view="compact"])` —— 反选里含有完全相同的子串，
        直接做 `in` 判断会把"精选三列"的规则误判成"紧凑模式"的规则。
        """
        positive = selector.replace(':not([data-grid-view="compact"])', '')
        return '[data-grid-view="compact"]' in positive

    def test_compact_keeps_five_line_clamp(self):
        rule = re.search(r'\[data-grid-view="compact"\]\s+\.card\s+\.card-desc\s*\{([^}]*)\}', self._charts())
        assert rule, '紧凑模式的 .card-desc 规则不存在'
        assert '-webkit-line-clamp: 5' in rule.group(1), '紧凑模式简介应为 5 行'

    def test_compact_does_not_hide_cover_weeks(self):
        for match in re.finditer(r'([^{}]+)\{([^{}]*)\}', self._charts()):
            selector, body = match.group(1), match.group(2)
            if 'display: none' in body and '.cover-weeks' in selector:
                assert not self._targets_compact(selector), (
                    f'紧凑模式又把封面右上角的周数徽标隐藏了: {selector.strip()[:140]}'
                )

    def test_compact_hides_the_meta_row_weeks_chip(self):
        assert re.search(
            r'\[data-grid-view="compact"\]\s+\.card-pub-isbn-item\.weeks\s*\{[^}]*display:\s*none',
            self._charts(),
        ), '紧凑模式应隐藏 meta 行的周数 chip，避免与封面徽标一处两现'

    def test_compact_cover_image_leaves_the_badge_strip(self):
        for match in re.finditer(r'([^{}]+)\{([^{}]*)\}', self._charts()):
            selector, body = match.group(1), match.group(2)
            if 'cover-frame img' in selector and self._targets_compact(selector):
                assert 'margin-top: 0' not in body, (
                    f'紧凑模式取消了封面顶部落位带，徽标会压到封面上: {selector.strip()[:140]}'
                )


class TestBookDetailDetailsPanel:
    """问题二：详情页"详细信息"面板必须始终有可见内容。"""

    def _render(self, client, book_service, lang: str = 'zh', **overrides) -> str:
        """渲染详情页。

        `lang` 必须显式带上：`_get_locale()` 的优先级是 URL 参数 > Cookie > Accept-Language，
        不带参数时语言取决于环境残留（cookie / 前序用例），空态文案的断言会随跑法不同而红绿
        —— 手工挑子集跑时实测渲染出英文 "No detailed description available"。
        """
        book_service([_make_book(**overrides)])
        with (
            patch('app.routes.main.enrich_book_details'),
            patch('app.routes.main.merge_or_translate_book'),
        ):
            response = client.get(f'/book/0?category=hardcover-fiction&lang={lang}')
        assert response.status_code == 200
        return response.get_data(as_text=True)

    def test_whitespace_only_details_zh_does_not_blank_the_panel(self, client, book_service):
        """回归：details_zh='   ' 曾渲染出一个空中文块并吞掉英文分支。"""
        html = self._render(
            client,
            book_service,
            details='The real detailed description from Google Books.',
            details_zh='   ',
        )
        _, _, visible, _ = _details_panel(html)
        assert 'The real detailed description from Google Books.' in visible

    @pytest.mark.parametrize(
        ('lang', 'placeholder'),
        [('zh', '暂无详细介绍'), ('en', 'No detailed description available')],
    )
    def test_missing_details_renders_no_details_tab(self, client, book_service, lang, placeholder):
        """回归（布局改版后更新）：占位串不算详情。

        旧实现无条件渲染 `#panel-details`，面板里塞一句空态文案；用户点开一个只有
        「暂无详细介绍」的标签页没有任何价值，而占位串本身也不该被当成正文渲染出来。
        现在改为整块（标签按钮 + 面板）都不出现 —— 这仍然满足"面板不得为空白"的原始意图
        （没有面板 ≠ 一个空白面板），且占位串一律不出现在可见正文里。
        """
        html = self._render(
            client, book_service, lang=lang, details='No detailed description available.', details_zh=None
        )
        soup, panel, _, _ = _details_panel(html)
        assert panel is None, '占位串不构成详情，不该渲染「详细信息」面板'
        assert soup.find(id='tab-details') is None, '也不该渲染「详细信息」标签按钮'
        assert 'No detailed description available.' not in soup.get_text(' ', strip=True)

    def test_english_placeholder_is_not_rendered_as_content(self, client, book_service):
        html = self._render(client, book_service, details='No detailed description available.', details_zh=None)
        soup, panel, _, _ = _details_panel(html)
        assert panel is None
        assert 'No detailed description available.' not in soup.get_text(' ', strip=True)

    def test_chinese_details_are_primary_with_english_toggle(self, client, book_service):
        html = self._render(
            client,
            book_service,
            details='English original details.',
            details_zh='中文详细介绍内容。',
        )
        soup, _, visible, toggled_text = _details_panel(html)
        assert '中文详细介绍内容。' in visible
        assert 'English original details.' in toggled_text, '英文原文应保留在折叠块内'
        assert soup.find(id='tab-details') is not None, '有详情时"详细信息"标签页应出现'

    def test_english_only_details_are_shown_without_toggle(self, client, book_service):
        html = self._render(client, book_service, details='English only details.', details_zh=None)
        soup, _, visible, toggled_text = _details_panel(html)
        assert 'English only details.' in visible
        assert toggled_text == '', '没有中文译文时不该出现"查看英文原文"折叠块'

    def test_no_details_hides_the_tab(self, client, book_service):
        html = self._render(client, book_service, details='', details_zh=None)
        soup, panel, _, _ = _details_panel(html)
        assert soup.find(id='tab-details') is None
        assert panel is None, '没有详情时不该留下一个空面板'


class TestRankingTitleTranslations:
    @pytest.mark.parametrize('record', MISSING_RANKING_TITLES, ids=lambda record: record['isbn'])
    @pytest.mark.parametrize('lang', ['zh', 'en'])
    @pytest.mark.parametrize('mobile', [False, True], ids=['desktop', 'mobile'])
    def test_missing_ranking_titles_render_in_selected_language(self, client, book_service, db, record, lang, mobile):
        """真实缺译书名通过离线语言包补齐，两个模板均保留英文原名。"""
        book = _make_book(
            id=record['isbn'],
            isbn13=record['isbn'],
            category_id=record['category'],
            title=record['title'],
            title_zh=record['title_zh'],
            author=record['author'],
            description=record['description'] or '',
            description_zh=record['description_zh'],
        )
        BookLanguagePack(CSS_DIR.parent / 'data' / 'book_language_pack.zh.json').hydrate_books([book])
        book_service([book])
        user_agent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile' if mobile else 'Mozilla/5.0'

        response = client.get(f'/?category={record["category"]}&lang={lang}', headers={'User-Agent': user_agent})

        assert response.status_code == 200
        soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
        heading = soup.select_one('.m-book-title' if mobile else '.card-title')
        assert heading is not None
        expected = record['expected_title_zh'] if lang == 'zh' else record['title']
        assert heading.get_text(strip=True) == expected
        assert book.title == record['title']
        assert book.title_zh == record['expected_title_zh']
        payload = book.to_dict()
        assert payload['title'] == record['title']
        assert payload['title_zh'] == record['expected_title_zh']
        if lang == 'zh':
            original = soup.select_one('.m-book-original-title' if mobile else '.card-original-title')
            assert original is not None
            assert original.get_text(strip=True) == record['title']


class TestIndexCoverIsProxied:
    """首页卡片封面不得把境外图床地址直接交给浏览器（国内直连即占位图）。"""

    @patch('app.routes.main.enrich_book_details')
    @patch('app.routes.main.merge_or_translate_book')
    def test_homepage_card_cover_is_rewritten_to_same_origin_proxy(self, mock_merge, mock_fetch, client, book_service):
        nyt = 'https://static01.nyt.com/bestsellers/images/9780316608329.jpg'
        book_service([_make_book(cover='', _original_cover=nyt)])

        html = client.get('/?category=hardcover-fiction').get_data(as_text=True)

        soup = BeautifulSoup(html, 'html.parser')
        img = soup.select_one('#books-grid img')
        assert img is not None
        assert img['src'].startswith('/cover?src='), f'首页封面应改走同源代理，实际为 {img["src"]}'
        assert not img['src'].startswith('https://'), '浏览器不应直接请求境外图床'
        scripts = ' '.join(tag.get('src') or '' for tag in soup.select('script[src]'))
        assert re.search(r'cover(?:\.[a-f0-9]+)?\.min\.js|js/cover\.js', scripts), (
            f'首页必须加载 cover.js，否则冷缓存占位图不会重试。实际 script src: {scripts}'
        )


class TestBookDetailCoverIsProxied:
    """问题三的渲染侧：详情页封面不得把境外图床地址直接交给浏览器。"""

    def test_original_cover_is_rewritten_to_same_origin_proxy(self, client, book_service):
        book_service([_make_book(cover='', _original_cover='https://storage.googleapis.com/du-prd/books/images/x.jpg')])
        with (
            patch('app.routes.main.enrich_book_details'),
            patch('app.routes.main.merge_or_translate_book'),
        ):
            html = client.get('/book/0?category=hardcover-fiction').get_data(as_text=True)

        soup = BeautifulSoup(html, 'html.parser')
        img = soup.select_one('.detail-cover img')
        assert img is not None
        # 关键不变量：浏览器只请求同源地址。原始外链被整体编码进 src 参数是预期行为
        # （服务端要拿它回源），所以这里断言"src 是同源相对路径"而不是"不含境外域名"。
        assert img['src'].startswith('/cover?src='), f'封面应改走同源代理，实际为 {img["src"]}'
        assert not img['src'].startswith('https://'), '浏览器不应直接请求境外图床'
        assert img['data-original'].startswith('/cover?src='), '回退链上的原始封面同样要过代理'


class TestCardShowsPlainIsbn:
    """列表卡片显示明文 ISBN 的回归锁。

    背景：#248 以"避免噪音"为由把 ISBN 从列表卡片移除（首页卡片、新书速递卡片，以及
    SSR 用的 `new_book_card` 宏），只保留 `data-isbn` 属性。用户实际反馈是
    "原来卡片上有 ISBN 现在怎么没了"——静默去掉用户看得见的信息，不是降噪。

    三条渲染路径各锁一条：
    - 首页 SSR：断言**渲染结果**（真实 client.get）
    - `new_book_card` 宏：断言宏源码（它是多个页面的 SSR 卡片来源，而 `{% from %}` 导入
      的宏不共享调用方上下文，单独渲染拿不到 `_()` / `url_for`，只好在源码层锁；
      该文件对 CSS/JS 也是这么做的）
    - 新书速递 AJAX 卡片：`tests/test_frontend_newbooks_state.mjs` 里执行真实内联脚本后断言
    """

    @patch('app.routes.main.enrich_book_details')
    @patch('app.routes.main.merge_or_translate_book')
    def test_homepage_card_renders_plain_isbn(self, mock_merge, mock_fetch, client, book_service):
        book = _make_book()
        book_service([book])

        html = client.get('/?category=hardcover-fiction&lang=zh').get_data(as_text=True)

        assert 'card-pub-isbn-item isbn' in html, '首页卡片丢失了 ISBN 元素（#248 曾整块删掉）'
        assert book.isbn13 in html, '首页卡片应显示明文 ISBN，而不只是 data-isbn 属性'

    def test_new_book_card_macro_keeps_plain_isbn(self):
        macro_src = (Path(__file__).resolve().parent.parent / 'templates' / '_macros.html').read_text(encoding='utf-8')
        macro = macro_src.split('{% macro new_book_card(book) %}', 1)[1].split('{% endmacro %}', 1)[0]

        assert 'class="book-isbn"' in macro, 'new_book_card 宏丢失了明文 ISBN 段落（#248 曾删掉）'
        assert 'book.isbn13' in macro and 'book.isbn10' in macro, '宏里应同时覆盖 ISBN-13 与回退的 ISBN-10'


MISSING_RANKING_20261111 = json.loads(
    (Path(__file__).resolve().parent / 'fixtures' / 'ranking-missing-translations-20261111.json').read_text(
        encoding='utf-8'
    )
)['books']
PUBLISHER_DESCRIPTIONS_20261111 = {
    row['isbn']: row['description_zh']
    for row in json.loads(
        (
            Path(__file__).resolve().parent / 'fixtures' / 'ranking-description-publisher-sources-20261111.json'
        ).read_text(encoding='utf-8')
    )
}


@pytest.mark.parametrize('record', MISSING_RANKING_20261111, ids=lambda record: record['isbn'])
@pytest.mark.parametrize('mobile', [False, True], ids=['desktop', 'mobile'])
def test_november_snapshot_translations_render_by_isbn(client, book_service, db, record, mobile):
    expected_description = PUBLISHER_DESCRIPTIONS_20261111.get(record['isbn'], record['expected_description_zh'])
    book = _make_book(
        id=record['isbn'],
        isbn13=record['isbn'],
        category_id=record['category'],
        title=record['title'],
        author=record['author'],
        description=record['description'],
    )
    BookLanguagePack(CSS_DIR.parent / 'data' / 'book_language_pack.zh.json').hydrate_books([book])
    assert book.title_zh == record['expected_title_zh']
    assert book.description_zh == expected_description
    book_service([book])
    user_agent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile' if mobile else 'Mozilla/5.0'
    response = client.get(f'/?category={record["category"]}&lang=zh', headers={'User-Agent': user_agent})
    assert response.status_code == 200
    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
    assert (
        soup.select_one('.m-book-title' if mobile else '.card-title').get_text(strip=True)
        == record['expected_title_zh']
    )
    desc = soup.select_one('.m-book-card-desc' if mobile else '.card-desc')
    if expected_description:
        assert desc is not None
        assert desc.get_text(strip=True).startswith(expected_description[:80] if mobile else expected_description)
    else:
        assert desc is not None
        assert desc.get_text(strip=True) == '暂无简介'


def test_homepage_marks_missing_description_for_translation(client, book_service):
    book = _make_book(title_zh='已有书名', description='English summary', description_zh=None)
    book_service([book])
    response = client.get('/?category=hardcover-fiction&lang=zh')
    card = BeautifulSoup(response.get_data(as_text=True), 'html.parser').select_one('article.card')
    assert card is not None
    assert card.get('data-needs-translation') == '1'


def test_mobile_homepage_marks_untranslated_book_for_on_demand_translation(client, book_service):
    book = _make_book(title='English title', title_zh=None, description='English summary', description_zh=None)
    book_service([book])
    user_agent = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile'
    response = client.get('/?category=hardcover-fiction&lang=zh', headers={'User-Agent': user_agent})
    card = BeautifulSoup(response.get_data(as_text=True), 'html.parser').select_one('a.m-book-card')
    assert card is not None
    assert card.get('data-isbn') == book.isbn13
    assert card.get('data-needs-translation') == '1'
