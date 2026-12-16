"""外文书店选品周刊的来源、生成、展示和旧报保护。"""

import json
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from unittest.mock import Mock, patch

import pytest
from bs4 import BeautifulSoup
from openpyxl import load_workbook

from app import setup
from app.models.new_book import NewBook, Publisher
from app.models.schemas import WeeklyReport
from app.services.weekly_report_service import WeeklyReportService
from app.tasks.weekly_report_task_helpers import compute_expected_week_range

NAME = '外文书店·外文原版书选品周刊'
TODAY = date.today()
WEEK = compute_expected_week_range(TODAY)


def collected(*books):
    return dict(
        books=list(books), snapshot_rows=[], categories=['Fiction'], completed_category_ids=['fiction'] if books else []
    )


def aba(day=TODAY, isbn='9781954118812', rank=2, prev=9):
    return f"""<p>Based on sales for the week ending {day:%B %d, %Y}</p>
    <table><caption>Hardcover Fiction</caption><tbody><tr>
    <td class="views-field-field-rank">{rank}</td>
    <td class="views-field-field-description"><strong><a href="https://www.indiebound.org/buy-local/{isbn}">Test Novel</a></strong><br>
    Example Writer, Example Press, $35.00, {isbn}<br>Description</td>
    <td><span class="list-stats">{prev} / 4</span></td></tr></tbody></table>"""


def news(day=TODAY, host='www.publishersweekly.com', title='Rights Report: This Week'):
    return f"""<rss><channel><item><title>{title}</title>
    <link>http://{host}/pw/by-topic/rights/article/1-news.html</link>
    <pubDate>{day:%a, %d %b %Y} 00:00:00 +0000</pubDate></item></channel></rss>"""


def aap(day=TODAY):
    return f"""<article class="news"><p class="newspost-date">{day:%B %d, %Y}</p>
    <h2 class="entry-title"><a href="https://publishers.org/news/test/">AAP StatShot Report</a></h2></article>"""


@pytest.fixture
def store(app, db, monkeypatch):
    monkeypatch.setitem(app.extensions, 'book_service', Mock())
    publisher = Publisher(name='测试社', name_en='Example Press', crawler_class='Test')
    preview = NewBook(title='Next Spring', author='E', publication_date=TODAY + timedelta(days=9), publisher=publisher)
    db.session.add_all(
        [
            preview,
            NewBook(title='Hidden', author='X', publisher=publisher, publication_date=TODAY, is_displayable=False),
            NewBook(
                title='简体中文版',
                language='zh-CN',
                author='Z',
                publisher=publisher,
                publication_date=TODAY + timedelta(days=3),
            ),
        ]
    )
    db.session.commit()
    return preview


def test_weekly_job_recurs_and_uses_locked_generator(app, monkeypatch):
    monkeypatch.setitem(app.config, 'TESTING', False)
    monkeypatch.delenv('DISABLE_BACKGROUND_THREADS', raising=False)
    monkeypatch.setattr(setup, '_scheduler', None)
    with patch.object(setup, 'BackgroundScheduler') as scheduler:
        setup._start_background_tasks(app, Mock(), None, None)
        jobs = {call.kwargs['id']: call.kwargs for call in scheduler.return_value.add_job.call_args_list}
        assert 'weekly_report_init' in jobs and 'auto_sync' in jobs
        job = jobs['weekly_selection']
        trigger = job['trigger']
        first = trigger.get_next_fire_time(None, datetime(2026, 12, 14, tzinfo=UTC))
        assert first.weekday() == 4
        assert trigger.get_next_fire_time(first, first) - first == timedelta(weeks=1)
        with patch('app.tasks.weekly_report_task.generate_weekly_report') as generate:
            job['func']()
            generate.assert_called_once_with(force_regenerate=True)
            generate.return_value = None
            with patch.object(app.logger, 'warning') as warning:
                job['func']()
                assert '未更新' in warning.call_args.args[0]


def test_offline_empty_issue_never_invents_a_book_or_makes_requests(app, db):
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()), patch('requests.get') as get:
        report = service.generate_report(*WEEK)
    get.assert_not_called()
    assert '暂未取得' in report.summary
    assert json.loads(report.content)['selection']['picks'] == []


def test_weekly_task_prepares_print_and_download_rechecks_visibility(app, db, store, sources, monkeypatch):
    from fpdf import FPDF

    from app.tasks import weekly_report_task as task

    monkeypatch.setattr(task, '_last_report_trigger_time', 0)
    store.title = 'Preorder prepared for the weekly job'
    db.session.commit()
    renders = []
    output = FPDF.output

    def capture(pdf, *args, **kwargs):
        data = output(pdf, *args, **kwargs)
        renders.append(bytes(data))
        return data

    with (
        patch.object(WeeklyReportService, '_collect_weekly_data', return_value=collected()),
        patch.object(FPDF, 'output', capture),
    ):
        report = task.generate_weekly_report(force_regenerate=True)
        assert report and len(renders) == 1
        client = app.test_client()
        url = f'/reports/weekly/{report.report_date}/export?format=print'
        assert client.get(url).data == client.get(url).data == renders[0]
        assert len(renders) == 1
        store.is_displayable = False
        db.session.commit()
        with patch.object(FPDF, 'multi_cell', autospec=True, side_effect=FPDF.multi_cell) as lines:
            response = client.get(url)
        assert response.data.startswith(b'%PDF-') and response.data != renders[0]
        assert len(renders) == 2
        assert 'Preorder prepared' not in str(lines.call_args_list)
        # 目录未变，同一期的海外榜单仍可能补全。
        updated = json.loads(report.content)
        updated['selection']['picks'][0]['title'] = 'Revised title on the same date'
        report.content = json.dumps(updated)
        db.session.commit()
        assert client.get(url).data != response.data
        assert len(renders) == 3
        assert sources.call_count == 3


def test_print_generation_failure_keeps_published_issue_and_allows_retry(app, store, sources, monkeypatch):
    from app.tasks import weekly_report_task as task

    monkeypatch.setattr(task, '_last_report_trigger_time', 0)
    store.title = 'Retry after a temporary PDF failure'
    with (
        patch.object(WeeklyReportService, '_collect_weekly_data', return_value=collected()),
        patch('app.services.export_service.FPDF', side_effect=RuntimeError('font unavailable')) as render,
    ):
        report = task.generate_weekly_report(force_regenerate=True)
        assert report and render.called
    assert WeeklyReport.query.one().id == report.id
    assert app.test_client().get(f'/reports/weekly/{report.report_date}/export?format=print').data.startswith(b'%PDF-')


def test_print_download_omits_only_the_ranking_appendix_and_keeps_all_pages(app, store, sources):
    from fpdf import FPDF

    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        report = service.generate_report(*WEEK)
    body = json.loads(report.content)
    body['total_books'] = 120
    body['featured_books'] = [{'title': 'Ranking appendix', 'author': 'Author', 'reason': 'Example'}]
    body['selection']['news'] *= 15
    body['selection']['news'][-1]['title'] = 'Last story in a long issue'
    report.content = json.dumps(body)
    path = f'/reports/weekly/{report.report_date}'
    client = app.test_client()
    for fmt in ('print', 'pdf'):
        pdf = FPDF()
        with (
            patch('app.services.export_service.FPDF', return_value=pdf),
            patch.object(pdf, 'multi_cell', wraps=pdf.multi_cell) as paragraphs,
            patch.object(pdf, 'cell', wraps=pdf.cell) as labels,
        ):
            response = client.get(f'{path}/export?format={fmt}')
        assert response.mimetype == 'application/pdf' and response.data.startswith(b'%PDF-')
        edition = 'print' if fmt == 'print' else 'report'
        assert f'bookrank-weekly-{edition}-{report.report_date}.pdf' in response.headers['Content-Disposition']
        assert len(pdf.pages) >= 3
        text = ' '.join(c.args[2] for c in paragraphs.call_args_list if len(c.args) >= 3)
        assert all(s in text for s in ('Test Novel', 'Next Spring', 'Last story in a long issue', '采购', '运营'))
        assert ('Ranking appendix' in str(labels.call_args_list)) == (fmt == 'pdf')


def test_legacy_report_has_no_selection_print_link_or_mislabelled_download(app, db, store):
    from app.services.export_service import ExportService

    legacy = WeeklyReport(week_start=WEEK[0], week_end=WEEK[1], report_date=TODAY, title='Old', content='{}')
    db.session.add(legacy)
    db.session.commit()
    client = app.test_client()
    path = f'/reports/weekly/{TODAY}'
    assert b'format=print' not in client.get(path).data
    assert client.get(f'{path}/export?format=print').status_code == 404
    assert ExportService().export_weekly_report_pdf(legacy, compact=True) is None
    assert client.get(f'{path}/export').data.startswith(b'%PDF-')


def test_selection_pdf_separates_edition_advice_from_nyt_and_paginates(store, sources):
    from fpdf import FPDF

    from app.services.export_service import ExportService

    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        report = service.generate_report(*WEEK)
    content = json.loads(report.content)
    content['selection']['news'] *= 7
    report.content = json.dumps(content)
    pdf = FPDF()
    with patch('app.services.export_service.FPDF', return_value=pdf), patch.object(pdf, 'cell', wraps=pdf.cell) as cell:
        assert ExportService().export_weekly_report_pdf(report)
    assert len(pdf.pages) > 1
    labels = [call.args[2] for call in cell.call_args_list if len(call.args) >= 3]
    assert not any('纽约时报畅销书排行榜' in label for label in labels)
    assert any(('外文书店' in label and '核' in label) or 'Verify the print ISBN' in label for label in labels)


@pytest.mark.parametrize('compact', [False, True])
def test_selection_pdf_without_chinese_fonts_is_legible(store, sources, compact):
    from fpdf import FPDF

    from app.services.export_service import ExportService

    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        report = service.generate_report(*WEEK)
    pdf = FPDF()
    with (
        patch('app.services.export_service.FPDF', return_value=pdf),
        patch.object(ExportService, '_init_pdf_font', return_value=False),
        patch.object(pdf, 'multi_cell', wraps=pdf.multi_cell) as paragraphs,
    ):
        assert ExportService().export_weekly_report_pdf(report, compact=compact)
    rendered = ' '.join(str(c.args[2]) for c in paragraphs.call_args_list if len(c.args) >= 3)
    assert 'Test Novel' in rendered and 'Buying' in rendered and 'Merchandising' in rendered
    assert '???' not in rendered


def test_selection_pdf_prefers_both_local_font_styles(tmp_path, monkeypatch):
    from app.services import export_service

    font = tmp_path / 'simhei.ttf'
    font.touch()
    monkeypatch.setattr(export_service, '_BUILTIN_FONT_CANDIDATES', [font])
    pdf = Mock()
    assert export_service.ExportService()._init_pdf_font(pdf)
    assert [call.args for call in pdf.add_font.call_args_list] == [
        ('SimHei', '', str(font)),
        ('SimHei', 'B', str(font)),
    ]


def test_sources_ignore_future_stale_malformed_and_untrusted_links():
    from app.services import weekly_selection as selection

    for day in [TODAY - timedelta(days=65), TODAY + timedelta(days=1)]:
        assert not selection.parse_aba(aba(day), TODAY)
        assert not selection.parse_pw(news(day), TODAY)
        assert not selection.parse_aap(aap(day), TODAY)
    assert not selection.parse_pw(news(host='www.publishersweekly.com.invalid'), TODAY)
    assert not selection.parse_aap(aap().replace('https://publishers.org', 'javascript:alert(1)'), TODAY)
    assert not selection.parse_aba('captcha', TODAY)
    assert not selection.parse_aba(aba(rank=0), TODAY)
    assert not selection.parse_aba(aba(isbn='9781954118813'), TODAY)
    for prev in ('-', '0', 'New', '1', '9'):
        item = selection.parse_aba(aba(prev=prev), TODAY)[0]
        assert item['change'] == {'9': 7, '1': -1}.get(prev, 0)
        assert item['isbn'] == '9781954118812'


@pytest.fixture
def sources(monkeypatch):
    from app.services import weekly_selection as selection

    bodies = {'aba': aba(), 'pw': news(), 'aap': aap()}
    reader = Mock(side_effect=lambda key: bodies[key])
    monkeypatch.setattr(selection, 'download', reader)
    return reader


def test_current_issue_serves_without_nyt_and_does_not_refetch_on_read(app, db, store, sources):
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        report = service.generate_report(*WEEK)
        assert report and NAME in report.title
        assert '暂无可用' not in report.summary
        assert service.generate_report(*WEEK).id == report.id
    assert sources.call_count == 3
    before = report.content
    assert 'Hidden' not in before and '简体中文' not in before
    path = f'/reports/weekly/{report.report_date}'
    client = app.test_client()
    for ua in ('Mozilla/5.0 Windows', 'Mozilla/5.0 iPhone'):
        for lang in ('zh', 'en'):
            headers = {'User-Agent': ua}
            resp = client.get(f'{path}?lang={lang}', headers=headers)
            assert resp.status_code == 200
            soup = BeautifulSoup(resp.data, 'html.parser')
            block = soup.select_one('.selection-digest')
            assert block is not None
            link = block.select_one('a[href*="format=print"]')
            assert link and ('精简打印版' if lang == 'zh' else 'Print edition') in link.get_text()
            assert block.select_one('a[href*="format=pdf"]') and block.select_one('a[href*="format=excel"]')
            text = block.get_text(' ', strip=True)
            assert 'Test Novel' in text and '9781954118812' in text and 'Next Spring' in text
            assert 'Hidden' not in text and '简体中文' not in text
            assert 'Rights Report' in text and 'StatShot' in text
            assert block.select_one('a[href^="https://www.publishersweekly.com/"]')
            assert block.select_one(f'a[href="/new-book/{store.id}"]')
            assert ('采购' if lang == 'zh' else 'Buying') in text
            assert ('运营' if lang == 'zh' else 'Merchandising') in text
            listing = client.get(f'/reports/weekly?lang={lang}', headers=headers).get_data(as_text=True)
            assert (NAME if lang == 'zh' else 'Foreign Books Weekly') in listing
    export = client.get(f'{path}/export?format=excel')
    workbook = load_workbook(BytesIO(export.data))
    sheet = workbook['选品跟进']
    assert workbook.active == sheet and '周报' in workbook.sheetnames
    values = str(list(sheet.values))
    assert all(key in values for key in ('Test Novel', 'Next Spring', '9781954118812', 'Rights Report', '采购', '运营'))
    assert client.get(f'{path}/export?format=pdf').data.startswith(b'%PDF-')
    store.is_displayable = False
    db.session.commit()
    assert b'Next Spring' not in client.get(path).data
    assert b'Next Spring' not in report.content.encode()
    assert report.content == before and sources.call_count == 3


def test_failed_refresh_preserves_sources_and_cannot_erase_valid_issue(app, db, store, sources):
    service = WeeklyReportService(Mock())
    book = {
        'title': '中文版名',
        'title_en': 'Original Name',
        'id': '9781954118812',
        'author': 'Writer',
        'category': '精装小说',
        'rank': 4,
        'rank_change': 2,
        'weeks_on_list': 6,
    }
    with (
        patch.object(service, '_collect_weekly_data', return_value=collected(book)),
        patch.object(service, '_generate_ai_summary', return_value='Summary'),
    ):
        report = service.generate_report(*WEEK)
        content = json.loads(report.content)
        assert len([p for p in content['selection']['picks'] if p.get('isbn') == book['id']]) == 1
        sources.side_effect = TimeoutError('unavailable')
        refreshed = service.generate_report(*WEEK, force_regenerate=True)
        assert 'Rights Report' in refreshed.content
        assert WeeklyReport.query.count() == 1
    original = refreshed.content
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        assert service.generate_report(*WEEK, force_regenerate=True) is None
    assert WeeklyReport.query.one().content == original


@pytest.mark.parametrize('mobile', [True, False])
def test_issue_language_and_available_signals_survive_navigation(app, store, sources, mobile):
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        service.generate_report(*WEEK)
    client = app.test_client()
    headers = {'User-Agent': 'iPhone' if mobile else 'Windows', 'Accept-Language': 'en'}
    listing = BeautifulSoup(client.get('/reports/weekly?lang=zh', headers=headers).data, 'html.parser')
    link = listing.select_one('.m-report-card' if mobile else '.news-title a')['href']
    page = BeautifulSoup(client.get(link, headers=headers).data, 'html.parser')
    assert '海外畅销书' in page.get_text()
    assert not page.select_one('.m-report-hero-stats,button[data-tab="visualization"]')
    assert '9781954118812' in page.select_one('.selection-inquiry').get_text()


def test_paper_and_hardback_get_distinct_actions(store, sources):
    from app.services import weekly_selection as selection

    records = [
        dict(
            title='Soft',
            category_name='Paperback Fiction',
            rank=3,
            rank_change=2,
            isbn13='9780593689004',
            author='Test',
        ),
        dict(
            title='Hard',
            category_name='Hardcover Fiction',
            rank=1,
            rank_change=2,
            isbn13='9781250284549',
            author='Test',
        ),
    ]
    digest = selection.collect(TODAY, records, {})
    digest['releases'] = []
    advice = {row['title']: row['merch'] for row in selection.reading_rows(digest)}
    assert '平装' in advice['Soft'] and '精装' in advice['Hard']


def test_archive_never_fetches_todays_sources(store, sources):
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        report = service.generate_report(WEEK[0] - timedelta(days=35), WEEK[1] - timedelta(days=35))
    sources.assert_not_called()
    assert 'selection' not in json.loads(report.content)
    assert '畅销书周报' in report.title


def test_all_feeds_offline_preserves_last_verified_issue(store, sources):
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        before = service.generate_report(*WEEK).content
        sources.side_effect = TimeoutError('offline')
        assert service.generate_report(*WEEK, force_regenerate=True) is None
    assert WeeklyReport.query.one().content == before


@pytest.mark.parametrize('agent', ['iPhone', 'Windows'])
def test_issue_counts_do_not_mix_one_nyt_list_with_other_sources(app, store, sources, agent):
    service = WeeklyReportService(Mock())
    book = dict(
        id='9781250284549',
        title='Selected',
        author='A',
        category='精装小说',
        rank=3,
        rank_change=2,
        weeks_on_list=1,
        is_new=False,
    )
    with patch.object(service, '_collect_weekly_data', return_value=collected(book)):
        report = service.generate_report(*WEEK)
    client = app.test_client()
    headers = {'User-Agent': agent}
    page = BeautifulSoup(
        client.get(f'/reports/weekly/{report.report_date}?lang=zh', headers=headers).data, 'html.parser'
    )
    assert len(page.select('#selection-picks .selection-item')) == 2
    assert not page.select_one('.m-report-hero-stats, .news-hero-highlights')
    assert page.select_one('.tab-btn[data-tab="analysis"], .m-report-change-item')


def test_other_categories_compare_demand_before_trial_order(store, sources):
    from app.services import weekly_selection as selection

    digest = selection.collect(
        TODAY,
        [dict(title='Poems', category_name='Poetry', rank=2, rank_change=5, isbn13='9780593689004', author='A')],
        {},
    )
    digest['releases'] = []
    book = next(row for row in selection.reading_rows(digest) if row['title'] == 'Poems')
    assert '试单' in book['buy'] and '加购' in book['merch']


def test_mobile_card_opens_a_friday_issue_before_the_sunday_end_date(app, db, store):
    report = WeeklyReport(
        week_start=TODAY - timedelta(days=4),
        week_end=TODAY + timedelta(days=2),
        report_date=TODAY,
        title='Friday issue',
        content='{}',
    )
    db.session.add(report)
    db.session.commit()
    with patch.object(WeeklyReportService, 'get_or_trigger_current_week_report', return_value=(report, False)):
        client = app.test_client()
        headers = {'User-Agent': 'Mozilla/5.0 iPhone'}
        page = BeautifulSoup(client.get('/reports/weekly', headers=headers).data, 'html.parser')
        link = page.select_one('a.m-report-card')['href']
        assert b'Friday issue' in client.get(link, headers=headers).data


def test_snapshot_links_are_not_turned_into_formulas(app, store, sources):
    sources.side_effect = lambda key: {'pw': news(title='=TREND(1)'), 'aba': aba(), 'aap': aap()}[key]
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        report = service.generate_report(*WEEK)
    data = app.test_client().get(f'/reports/weekly/{report.report_date}/export?format=excel').data
    ws = load_workbook(BytesIO(data))['选品跟进']
    cell = next(cell for row in ws for cell in row if cell.value == '=TREND(1)')
    assert cell.data_type == 's'


def test_snapshot_metadata_for_original_edition_without_series_or_duplicates(store, sources):
    from app.services import weekly_selection as selection

    sources.return_value = ''
    sources.side_effect = None
    base = dict(
        title='Original',
        author='A',
        category_name='精装小说',
        list_published_date=TODAY.isoformat(),
        rank_change=-2,
        rank=5,
        isbn13='9780593689004',
    )
    books = [
        base,
        dict(base, rank=8),
        dict(base, title='Series', category_id='series-books'),
        dict(base, title='No known ISBN', isbn13=None, rank_change=0),
        dict(base, title='Steady', isbn13='9781250284549', rank_change=0),
    ]
    digest = selection.collect(TODAY, books, {})
    assert len(digest['picks']) == 3
    digest['releases'] = []
    rows = selection.reading_rows(digest)
    original = next(row for row in rows if row['title'] == 'Original')
    assert original['isbn'] == base['isbn13'] and original['day'] == TODAY.isoformat()
    assert '精装小说' in original['note'] and '退货' in original['buy']
    assert 'ISBN' in next(row['buy'] for row in rows if row['title'] == 'No known ISBN')
    assert '28' in next(row['buy'] for row in rows if row['title'] == 'Steady')
    assert 'Original' in selection.overview(dict(digest, picks=[original]), True)


def test_bad_markup_does_not_supply_arbitrary_references():
    from app.services import weekly_selection as selection

    assert not selection.parse_aba(aba().replace(TODAY.strftime('%B'), 'Oops'), TODAY)
    invalid = '<table></table><table><caption>Series</caption></table><table><caption>Novels</caption><tr></tr></table>'
    assert len(selection.parse_aba(invalid + aba(), TODAY)) == 1
    assert not selection.parse_pw(news().replace('pubDate', 'wrong'), TODAY)
    assert not selection.parse_pw(news(title='Other content'), TODAY)
    assert not selection.parse_pw(news().replace('/pw/', '/unrelated/'), TODAY)
    assert not selection.parse_pw('<!DOCTYPE rss>' + news(), TODAY)
    assert not selection.parse_aap('<article class="news"></article>', TODAY)


def test_bounded_fetch_does_not_follow_redirects_or_hit_real_web(app, monkeypatch):
    from app.services import weekly_selection as selection

    monkeypatch.setitem(app.config, 'WEEKLY_LIVE_CHECK', True)
    with app.app_context(), patch.object(selection.requests, 'get') as request:
        response = request.return_value.__enter__.return_value
        response.status_code = 302
        with pytest.raises(ValueError):
            selection.download('aba')
        assert request.call_args.kwargs['allow_redirects'] is False
        assert request.call_args.kwargs['timeout']
        response.status_code = 200
        response.iter_content.return_value = [b'x' * selection.MAX_BYTES, b'x']
        with pytest.raises(ValueError):
            selection.download('aba')
        response.iter_content.return_value = [b'\xef\xbb\xbfFirst', b' issue']
        assert selection.download('aba') == 'First issue'


def test_releases_are_rechecked_and_fail_independently(store, db):
    from app.services import weekly_selection as selection

    store.publication_date = TODAY
    db.session.commit()
    digest = dict(picks=[], news=[], releases=[dict(id=store.id, day=str(TODAY), section='recent')])
    assert '榜单暂缺' in selection.overview(digest)
    assert '样书' in selection.reading_rows(digest)[0]['buy']
    store.publication_date = TODAY + timedelta(days=8)
    db.session.commit()
    assert not selection.reading_rows(digest)
    assert not selection.reading_rows({})
    with patch('app.services.weekly_selection.foreign_catalogue', side_effect=RuntimeError('offline')):
        assert not selection.reading_rows(digest)
        assert selection.release_refs(*WEEK, TODAY, digest) == digest['releases']
        assert selection.release_refs(*WEEK, TODAY, {'releases': None}) == []


def test_buyers_see_catalogue_isbn_and_a_deadline_based_on_issue_date(store, db, sources):
    from app.services import weekly_selection as selection

    store.isbn13 = '9781250391247'
    db.session.commit()
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        issue = json.loads(service.generate_report(*WEEK).content)['selection']
    soon = next(row for row in selection.reading_rows(issue) if row['section'] == 'upcoming')
    assert soon['isbn'] == '9781250391247'
    assert '纸书' in soon['buy'] and '截单' in soon['buy'] and '9 天' in soon['note']
    store.publication_date += timedelta(days=21)
    store.isbn13 = '9781250391248'
    db.session.commit()
    issue['releases'][0]['day'] = store.publication_date.isoformat()
    later = next(row for row in selection.reading_rows(issue) if row['section'] == 'upcoming')
    assert not later['isbn'] and '30 天' in later['note']
    assert later['buy'] != soon['buy']


def test_bestseller_signal_includes_edition_and_selling_context(store, sources):
    from app.services import weekly_selection as selection

    issue = selection.collect(TODAY, [], {})
    issue['releases'] = []
    entry = selection.reading_rows(issue)[0]
    assert 'Example Writer, Example Press' in entry['note']
    assert '精装小说' in entry['note']
    assert '上升 7 位' in selection.overview(issue)
    assert 'Hardcover Fiction' in selection.reading_rows(issue, english=True)[0]['note']


def test_empty_placeholder_can_recover_with_independent_sources(app, db, store, sources):
    start, end = WEEK
    existing = WeeklyReport(
        week_start=start, week_end=end, report_date=TODAY, title='Old', summary='Empty', content='{"total_books":0}'
    )
    db.session.add(existing)
    db.session.commit()
    service = WeeklyReportService(Mock())
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        updated = service.generate_report(start, end, force_regenerate=True)
        assert updated and 'Test Novel' in updated.content
        assert WeeklyReport.query.count() == 1


def test_current_issue_upgrade_preserves_nyt_snapshot_and_reader_history(db, store, sources):
    original = {'total_books': 43, 'top_changes': [{'title': 'Retained', 'rank': 1}]}
    existing = WeeklyReport(
        week_start=WEEK[0],
        week_end=WEEK[1],
        report_date=TODAY,
        view_count=12,
        title='Original issue',
        summary='Previous facts',
        content=json.dumps(original),
    )
    db.session.add(existing)
    db.session.commit()
    service = WeeklyReportService(Mock())
    original_id = existing.id
    with patch.object(service, '_collect_weekly_data', return_value=collected()):
        service.generate_report(*WEEK, force_regenerate=True)
    saved = WeeklyReport.query.one()
    assert (saved.id, saved.view_count, saved.report_date) == (original_id, 12, TODAY)
    content = json.loads(saved.content)
    assert content.pop('selection')['picks'][0]['title'] == 'Test Novel'
    assert content == original
    assert saved.summary == 'Previous facts'


def test_real_collection_keeps_english_edition_and_excludes_monthly_and_series(app, store, sources, monkeypatch):
    from app.services.export_service import ExportService

    monkeypatch.setitem(
        app.config,
        'CATEGORIES',
        {
            'hardcover-fiction': '精装小说',
            'series-books': '儿童与青少年系列',
            'business-books': '商业',
        },
    )
    source = Mock()

    def fetch(key, **kwargs):
        return [
            Mock(
                id=key,
                title='Original ' + key,
                title_zh='译名',
                author='Writer',
                publisher='Press',
                rank=2,
                rank_last_week='5',
                weeks_on_list=4,
                isbn13='9781250284549' if key == 'hardcover-fiction' else '',
                isbn10='',
                cover='',
                _original_cover='',
                published_date=TODAY.isoformat(),
            )
        ]

    source.get_books_by_category.side_effect = fetch
    report = WeeklyReportService(source).generate_report(*WEEK)
    parsed = json.loads(report.content)
    assert parsed['total_books'] == 3
    picks = [row for row in parsed['selection']['picks'] if row['source'] == 'NYT']
    assert [row['title'] for row in picks] == ['Original hardcover-fiction']
    assert picks[0]['change'] == 3
    assert ExportService().export_weekly_report_pdf(report).getvalue().startswith(b'%PDF-')
