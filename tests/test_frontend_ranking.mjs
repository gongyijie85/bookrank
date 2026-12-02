import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../static/js/index.js', import.meta.url), 'utf8');

function renderer(view, overrides = {}) {
    const container = { innerHTML: '', addEventListener() {} };
    // 切语言时 rerenderCurrentBooks() 优先读内存 booksData，为空才回落到 SSR 内嵌的
    // `#initial-books-data`。夹具不给这个节点，语言重渲染路径就永远走不到（静默 return），
    // 于是"重渲染后卡片是否还完整"这类断言全部变成空转。
    const initialBooksNode = overrides.initialBooks
        ? { textContent: JSON.stringify(overrides.initialBooks) }
        : null;
    const appConfig = Object.assign(
        { defaultCover: '/static/default-cover.png', currentCategory: 'hardcover-fiction' },
        overrides.appConfig || {}
    );
    const context = vm.createContext({
        console,
        localStorage: overrides.localStorage || { getItem: () => 'en' },
        window: {
            APP_CONFIG: appConfig,
            addEventListener(type, fn) { this['_on' + type] = fn; },
            location: { href: '', pathname: '/', search: '', reload() { this._reloaded = true; } },
        },
        document: {
            getElementById: id => (id === view ? container : (id === 'initial-books-data' ? initialBooksNode : null)),
            querySelector: () => null,
            addEventListener() {},
        },
        esc: value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;'),
        URLSearchParams,
        t: (key, lang, values = {}) => `${key} ${values.n ?? ''}`,
    });
    vm.runInContext(source, context);
    return { context, container };
}

test('category rerender shows translated details excerpt when the NYT summary is absent', () => {
    const { context, container } = renderer('books-grid', { localStorage: { getItem: () => 'zh' } });
    context.updateBooksOnPage([{
        rank: 1, title: 'A book', title_zh: '一本书', author: 'A',
        description: '', description_zh: '', description_excerpt_zh: '详情摘录：可靠的中文资料。',
    }], 'business-books', null);
    assert.match(container.innerHTML, /<p class="card-desc">详情摘录：可靠的中文资料。<\/p>/);
});

test('the desktop ItemList follows the rendered category, language and empty results', () => {
    const { context, container } = renderer('books-grid');
    const script = { textContent: '{"itemListElement":[{"position":99}]}' };
    const original = context.document.getElementById;
    context.document.getElementById = id => id === 'ranking-item-list' ? script : original(id);
    context.URL = URL;
    const href = 'https://example.org/book/0?category=history&source_isbn=9780143127550&lang=en&return_to=%2F';
    container.querySelectorAll = () => [{ querySelector: () => ({ href }) }];
    const book = { isbn13: '9780143127550', title: 'Book B', title_zh: '乙书', author: 'Author B', rank: 1 };
    context.updateBooksOnPage([book], 'history', null);
    const item = JSON.parse(script.textContent).itemListElement[0].item;
    assert.equal(item.name, 'Book B');
    assert.equal(item.isbn, book.isbn13);
    assert.equal(item.url, 'https://example.org/book/0?category=history&source_isbn=9780143127550');
    context.window._onlanguagechange({ detail: {language:'zh'} });
    context.updateBooksOnPage([book], 'history', null);
    assert.equal(JSON.parse(script.textContent).itemListElement[0].item.name, '乙书');
    container.querySelectorAll = () => [];
    context.updateBooksOnPage([], 'history', null);
    assert.deepEqual(JSON.parse(script.textContent).itemListElement, []);
});

test('category rerender does not show English text as a Chinese summary', () => {
    const { context, container } = renderer('books-grid', { localStorage: { getItem: () => 'zh' } });
    context.updateBooksOnPage([{
        rank: 1, title: 'A book', title_zh: '一本书', author: 'A', description: 'An English summary.',
    }], 'young-adult-hardcover', null);
    assert.match(container.innerHTML, /<p class="card-desc">暂无中文简介<\/p>/);
    assert.doesNotMatch(container.innerHTML, /<p class="card-desc">An English summary\.<\/p>/);
});

// 只覆盖真实存在的容器：#209 用「网格密度」切换取代了列表视图，模板里已无
// id="books-list"，而 index.js 的渲染目标只有 books-grid。此前这里按两个视图参数化，
// books-list 那条永远拿到空 innerHTML 而失败（test:frontend 未进 CI，所以一直没被发现）。
for (const view of ['books-grid']) {
    test(`${view}: search and language rerender preserve original rank and destination`, () => {
        const { context, container } = renderer(view);
        const books = [{
            rank: 8, source_index: 7, source_category: 'hardcover-nonfiction',
            title: 'A filtered book', author: 'An author', previous_rank: 10, weeks_on_list: 12,
        }];
        context.updateBooksOnPage(books, 'hardcover-fiction', null);
        assert.match(container.innerHTML, /data-index="7"/);
        assert.match(container.innerHTML, /data-category="hardcover-nonfiction"/);
        assert.match(container.innerHTML, /card_rank_aria 8/);
        assert.match(container.innerHTML, />↑ Up 2<\/span>/);
        assert.match(container.innerHTML, /<h3[^>]*>A filtered book<\/h3>/);
        context.updateBooksOnPage([{ ...books[0], source_index: undefined }], 'hardcover-fiction', null);
        assert.match(container.innerHTML, /data-index="7"/);
    });
}

test('returning books and unknown history are not marked as new', () => {
    const { context } = renderer('books-grid');
    assert.match(context.renderRankChange({ rank_last_week: '0', weeks_on_list: 84 }, 4, 'en', 'rank-change'), /RETURN/);
    assert.match(context.renderRankChange({ rank_last_week: '0', weeks_on_list: 1 }, 4, 'en', 'rank-change'), />\+ NEW<\/span>/);
    assert.equal(context.renderRankChange({ rank_last_week: 'Unknown', weeks_on_list: 12 }, 4, 'en', 'rank-change'), '');
    assert.match(context.renderRankChange({ previous_rank: 4 }, 4, 'en', 'rank-change'), />— Unchanged<\/span>/);
});

test('cover weeks badge is shown only for a positive history count', () => {
    const { context } = renderer('books-grid');
    assert.match(context.renderCoverWeeks({ weeks_on_list: 12 }, 'zh'), /cover-weeks/);
    assert.match(context.renderCoverWeeks({ weeks_on_list: 12 }, 'zh'), />12<\/strong><span>card_weeks_suffix<\/span>/);
    assert.doesNotMatch(context.renderCoverWeeks({ weeks_on_list: 12 }, 'zh'), /cover-weeks-label|累计上榜周数/);
    assert.equal(context.renderCoverWeeks({ weeks_on_list: 0 }, 'zh'), '');
    assert.equal(context.renderCoverWeeks({ weeks_on_list: 'Unknown' }, 'en'), '');
});

test('category rerender proxies NYT covers even when BookRankCover is missing', () => {
    // 分类切换走 /api/category-books 再由本函数重绘卡片。BookRankCover 若尚未挂上
    // （脚本顺序、移动端、测试夹具），身份回退会把 static01.nyt.com 原样写入 img src，
    // 国内用户这一屏封面就会变成占位图。回退必须自己走 /cover 代理。
    const { context, container } = renderer('books-grid');
    assert.equal(context.window.BookRankCover, undefined);
    const nyt = 'https://static01.nyt.com/bestsellers/images/9780316608329.jpg';
    context.updateBooksOnPage([{
        rank: 1,
        title: 'Covered',
        author: 'A',
        cover: nyt,
        _original_cover: nyt,
    }], 'hardcover-fiction', null);
    assert.match(container.innerHTML, /src="\/cover\?src=https%3A%2F%2Fstatic01\.nyt\.com/);
    assert.doesNotMatch(container.innerHTML, /src="https:\/\/static01\.nyt\.com/);
    assert.match(container.innerHTML, /data-original="\/cover\?src=/);
});

test('category rerender leaves already-local cover paths unwrapped', () => {
    const { context, container } = renderer('books-grid');
    context.updateBooksOnPage([{
        rank: 1,
        title: 'Cached',
        author: 'A',
        cover: '/cache/images/abc.jpg',
        _original_cover: 'https://static01.nyt.com/x.jpg',
    }], 'hardcover-fiction', null);
    assert.match(container.innerHTML, /src="\/cache\/images\/abc\.jpg"/);
    assert.doesNotMatch(container.innerHTML, /src="\/cover\?src=.*cache\/images/);
});

test('card navigation uses source category and leaves native links alone', () => {
    const { context } = renderer('books-grid');
    context.window.location.search = '?lang=en&view=compact&search=rain&page=3';
    const attributes = { 'data-index': '7', 'data-category': 'hardcover-nonfiction', 'data-isbn': '014312755X' };
    const card = { getAttribute: key => attributes[key] };
    context.handleCardClick({ target: { closest: selector => selector.startsWith('.card[') ? card : null } });
    const target = new URL(context.window.location.href, 'https://bookrank.test');
    assert.equal(target.pathname, '/book/7');
    assert.equal(target.searchParams.get('source_isbn'), '014312755X');
    assert.equal(target.searchParams.get('category'), 'hardcover-nonfiction');
    assert.equal(target.searchParams.get('return_to'), '/?lang=en&view=compact&search=rain&page=3');
    context.window.location.href = '';
    context.handleCardClick({ target: { closest: selector => selector === 'a[href]' ? {} : null } });
    assert.equal(context.window.location.href, '');
});

test('category change from an active search state navigates to category-only URL', () => {
    // 搜索是跨全部分类的临时视图：旧输入框与空状态条不会随 AJAX 重绘清除，
    // 所以从搜索/错误状态换分类必须整页跳转到仅分类的 URL（丢弃 search 参数）。
    const { context } = renderer('books-grid', { appConfig: { searchQuery: '不存在', searchUnavailableCount: 0 } });
    context.changeCategory('business-books');
    assert.equal(context.window.location.href, '/?category=business-books');
});

test('popstate restores URL state by reloading instead of pushing again', () => {
    // 前进/后退不再走 changeCategory（其内部 pushState 会新增历史条目），
    // 而是整页重载当前 URL 还原状态。
    const { context } = renderer('books-grid');
    const popstate = context.window._onpopstate;
    assert.equal(typeof popstate, 'function');
    popstate();
    assert.equal(context.window.location._reloaded, true);
});

// ---------------------------------------------------------------------------
// 明文 ISBN：产品契约，别再删（#248 删过一次，用户问"卡片上 ISBN 怎么没了"才暴露）
//
// 卡片有两条渲染路径，两条都必须显示明文 ISBN：
//   1) SSR —— templates/index.html 的 .card-pub-isbn-item.isbn（已有回归锁，
//      见 tests/test_card_desc_and_details_render.py::TestCardShowsPlainIsbn）
//   2) 客户端重渲染 —— 本文件的 updateBooksOnPage()。切语言（languagechange →
//      rerenderCurrentBooks）与切换分类（/api/category-books）都走这条，
//      SSR 里好好的 ISBN 会被它整块重写成"只有出版社"。
//
// data-isbn 属性和可见 ISBN **不能互相替代**：前者供 BookI18n 注册，
// 用户在卡片上看不到它。
// ---------------------------------------------------------------------------

/** 该单测里所有卡片断言都基于同一个书对象，字段与 /api/category-books 的真实载荷一致。 */
function isbnBook(overrides = {}) {
    return {
        rank: 1,
        title: 'BURN OF THE EVERFLAME',
        author: 'Penn Cole',
        publisher: 'Atria',
        isbn13: '9781668200223',
        isbn10: '',
        weeks_on_list: 1,
        ...overrides,
    };
}

test('language rerender keeps the plain ISBN visible on home cards', () => {
    // 用户报的症状：首页卡片只有 "Penn Cole / Atria"，看不到 ISBN。
    // SSR 与 #initial-books-data 都带 isbn13（线上实测），丢它的是这条客户端模板。
    const books = [isbnBook()];
    const { context, container } = renderer('books-grid', { initialBooks: books });
    context.rerenderCurrentBooks('zh');
    assert.match(container.innerHTML, /class="card-pub-isbn-item isbn"/);
    assert.match(container.innerHTML, /9781668200223/);
    assert.match(container.innerHTML, /ISBN-13: 9781668200223/);
});

test('category switch rerender keeps the plain ISBN visible too', () => {
    // 同一条模板也服务于分类切换（AJAX 结果直接重绘），修一处必须两处都覆盖。
    const { context, container } = renderer('books-grid');
    context.updateBooksOnPage([isbnBook()], 'hardcover-fiction', null);
    assert.match(container.innerHTML, /class="card-pub-isbn-item isbn"/);
    assert.match(container.innerHTML, /9781668200223/);
});

test('isbn10 is used when isbn13 is missing', () => {
    // 与 templates/index.html 的 {% if book.isbn13 %}…{% elif book.isbn10 %} 一致。
    const { context, container } = renderer('books-grid');
    context.updateBooksOnPage([isbnBook({ isbn13: '', isbn10: '0316608327' })], 'hardcover-fiction', null);
    assert.match(container.innerHTML, /class="card-pub-isbn-item isbn"/);
    assert.match(container.innerHTML, /0316608327/);
    assert.match(container.innerHTML, /ISBN-10: 0316608327/);
});

test('a card with only an ISBN still shows the meta line', () => {
    // 元信息行的入场条件也必须把 ISBN 算进去：出版社缺失但 ISBN 存在的书，
    // 此前整块 <p class="card-pub-isbn"> 都不会输出，ISBN 自然也没了。
    const { context, container } = renderer('books-grid');
    context.updateBooksOnPage(
        [isbnBook({ publisher: '', weeks_on_list: 0 })],
        'hardcover-fiction',
        null
    );
    assert.match(container.innerHTML, /<p class="card-pub-isbn">/);
    assert.match(container.innerHTML, /class="card-pub-isbn-item isbn"/);
    assert.match(container.innerHTML, /9781668200223/);
});

test('an unknown publisher does not suppress the ISBN', () => {
    // 占位出版社被过滤掉时，ISBN 仍然要出现（两者是同一条行里的独立判断）。
    const { context, container } = renderer('books-grid');
    context.updateBooksOnPage(
        [isbnBook({ publisher: 'Unknown Publisher' })],
        'hardcover-fiction',
        null
    );
    assert.doesNotMatch(container.innerHTML, /card-pub-isbn-item publisher/);
    assert.match(container.innerHTML, /class="card-pub-isbn-item isbn"/);
});

test('cards without any identifier keep the meta line unchanged', () => {
    // 反向用例：既无 ISBN 也无出版社、无周数时，不该凭空造出一个空的行。
    const { context, container } = renderer('books-grid');
    context.updateBooksOnPage(
        [isbnBook({ publisher: '', isbn13: '', isbn10: '', weeks_on_list: 0 })],
        'hardcover-fiction',
        null
    );
    assert.doesNotMatch(container.innerHTML, /class="card-pub-isbn"/);
});

function suggestionPage({ lang = 'en', query = 'John', history = [], initialBooks = [], windowBooks, deniedStorage = false, urlLang = lang, htmlLang = lang } = {}) {
    const suggestions = { innerHTML: '', style: {}, addEventListener(type, fn) { this[type] = fn; } };
    const search = { value: query };
    const documentElement = { lang: htmlLang === 'zh' ? 'zh-CN' : htmlLang, getAttribute(name) { return name === 'lang' ? this.lang : null; } };
    const context = vm.createContext({
        console, URLSearchParams,
        localStorage: { getItem(key) {
            if (deniedStorage) throw Object.assign(new Error('Storage denied'), { name: 'SecurityError' });
            return key === 'bookrank_search_history' ? JSON.stringify(history) : lang;
        } },
        window: { APP_CONFIG: { currentCategory: 'hardcover-fiction', defaultCover: '/static/default-cover.png' }, booksData: windowBooks, addEventListener() {}, location: { pathname: '/', search: urlLang ? '?lang=' + urlLang : '', href: 'https://bookrank.example/' } },
        document: { documentElement, getElementById: id => id === 'search-suggestions' ? suggestions : id === 'search-input' ? search : id === 'initial-books-data' ? { textContent: JSON.stringify(initialBooks) } : null, querySelector: () => null, addEventListener() {} },
        esc: value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
    });
    vm.runInContext(readFileSync(new URL('../static/js/translations.js', import.meta.url), 'utf8'), context);
    vm.runInContext(source, context);
    return { context, suggestions, search };
}

test('search suggestions translate real book and history headings in English and Chinese', () => {
    const books = [{ title: 'John at Home', title_zh: '约翰的家', author: 'A Writer' }];
    for (const lang of ['en', 'zh']) {
        const { context, suggestions, search } = suggestionPage({ lang, windowBooks: books, history: [{ query: 'A saved search' }] });
        vm.runInContext('renderSearchSuggestions()', context);
        const headings = [...suggestions.innerHTML.matchAll(/class="suggestions-header">([^<]+)</g)].map(match => match[1]);
        assert.equal(headings.length, 2);
        if (lang === 'en') {
            assert.match(headings[0], /book.*results/i);
            assert.equal(headings[1], 'Search History');
            assert.doesNotMatch(suggestions.innerHTML, /图书结果|搜索历史/);
        } else {
            assert.deepEqual(headings, ['图书结果', '搜索历史']);
        }
        search.value = '';
        vm.runInContext('renderSearchSuggestions()', context);
        assert.match(suggestions.innerHTML, lang === 'en' ? /Search History/ : /搜索历史/);
    }
});

test('SSR books provide search suggestions before any category AJAX request, limited to five', () => {
    const { context, suggestions } = suggestionPage({ initialBooks: Array.from({ length: 7 }, (_, i) => ({ title: 'John ' + i, author: 'Writer' })) });
    vm.runInContext('renderSearchSuggestions()', context);
    assert.equal(suggestions.style.display, 'block');
    assert.equal([...suggestions.innerHTML.matchAll(/class="suggestion-item"/g)].length, 5);
    assert.match(suggestions.innerHTML, /John 0/);
    assert.doesNotMatch(suggestions.innerHTML, /John 5|John 6/);
});

test('ranking suggestions match titles, authors and whole ISBNs and submit a searchable value', () => {
    const book = { title: 'A Journey', title_zh: '一次旅行', author: 'J. K. Lee', author_zh: '李小明',
        isbn13: '978-0-306-40615-7', isbn10: '0 143 12755 X', description: 'unlisted keyword' };
    for (const [query, expected] of [
        ['旅行', '一次旅行'], ['a jour', '一次旅行'], ['J. K.', '一次旅行'], ['小明', '一次旅行'],
        ['978 0 306 40615 7', '9780306406157'], ['0-143-12755-x', '014312755X'],
        ['unlisted', null], ['640615', null], ['Journey 一次', null],
    ]) {
        const { context, suggestions, search } = suggestionPage({ lang: 'zh', query, initialBooks: [book] });
        context.localStorage.setItem = () => {};
        let submitted = null;
        context.applyFilters = () => { submitted = search.value; };
        context.renderSearchSuggestions();
        if (expected === null) {
            assert.equal(suggestions.style.display, 'none', query);
            continue;
        }
        const selected = /data-search-query="([^"]+)"/.exec(suggestions.innerHTML)?.[1];
        assert.ok(selected, query);
        suggestions.click({ target: { closest: selector => selector.includes('suggestion-item')
            ? { getAttribute: () => selected } : null } });
        assert.equal(submitted, expected, query);
    }
});

test('language rerender keeps the monthly hint hidden for cross-category search results', () => {
    const { context } = renderer('books-grid', {
        initialBooks: [isbnBook({ published_date: '2025-12-01' })],
        appConfig: { currentCategory: 'business-books', monthlyCategories: ['business-books'], searchQuery: 'journey' },
    });
    const getElement = context.document.getElementById;
    const hint = { hidden: true, textContent: '' };
    context.document.getElementById = id => id === 'monthly-list-hint' ? hint : getElement(id);
    context.rerenderCurrentBooks('zh');
    assert.equal(hint.hidden, true);
    assert.equal(hint.textContent, '');
});

test('homepage source initializes and renders with denied storage using valid URL or HTML language', () => {
    for (const [urlLang, htmlLang, expected] of [['en', 'zh', 'en'], ['', 'zh', 'zh'], ['invalid', 'en', 'en']]) {
        const { context, suggestions } = suggestionPage({ deniedStorage: true, urlLang, htmlLang, initialBooks: [{ title: 'John', author: 'Writer' }] });
        assert.equal(vm.runInContext('currentLanguage', context), expected);
        vm.runInContext('renderSearchSuggestions()', context);
        assert.match(suggestions.innerHTML, /John/);
    }
});

for (const mode of ['search', 'cache', 'fetch']) {
    test(`category navigation keeps valid language and view in the ${mode} path`, async () => {
        const { context } = renderer('books-grid', { appConfig: { searchQuery: mode === 'search' ? 'rain' : '' } });
        context.window.location.search = '?lang=en&view=compact&search=rain&page=3';
        let destination = '';
        context.window.history = { pushState(_state, _title, url) { destination = url; } };
        let requests = 0;
        context.fetch = async () => {
            requests++;
            return { ok: true, json: async () => ({ success: true, data: { books: [], update_time: null, update_frequency: 'weekly', list_published_date: null } }) };
        };
        if (mode === 'cache') {
            vm.runInContext("categoryCache.set('business-books', [{ title: 'Cached book', title_zh: '缓存图书', author: 'Writer' }], null, 'weekly', null)", context);
        }
        await context.changeCategory('business-books');
        assert.equal(requests, mode === 'fetch' ? 1 : 0, mode + ': request count confirms the intended navigation path');
        const url = new URL(context.window.location.href || destination, 'https://bookrank.example');
        assert.equal(url.searchParams.get('category'), 'business-books', mode);
        assert.equal(url.searchParams.get('lang'), 'en', mode);
        assert.equal(url.searchParams.get('view'), 'compact', mode);
        assert.equal(url.searchParams.has('search'), false, mode + ': category switch retains existing search reset behavior');
        assert.equal(url.searchParams.has('page'), false, mode + ': page starts over with the new category');
    });
}

function browserHistory(context, search) {
    const pushes = [];
    context.window.location.search = search;
    context.window.location.href = 'https://bookrank.example/' + search;
    context.window.history = {
        pushState(_state, _title, target) {
            const url = new URL(target, context.window.location.href);
            context.window.location.href = url.href;
            context.window.location.pathname = url.pathname;
            context.window.location.search = url.search;
            pushes.push(url.pathname + url.search);
        },
    };
    return pushes;
}

function categoryTitlePage(cachedBooks, lang = 'zh', version = 3) {
    const storage = new Map([['app_language', lang]]);
    for (const [category, books] of Object.entries(cachedBooks)) {
        storage.set('bookrank_category_' + category, JSON.stringify({
            version, timestamp: Date.now(), books,
            updateTime: null, updateFrequency: 'weekly', listPublishedDate: null,
        }));
    }
    const a = isbnBook({ title: 'A ORIGINAL', title_zh: '甲书新译名' });
    const b = isbnBook({ title: 'B ORIGINAL', title_zh: '乙书新译名', isbn13: '9780000000002' });
    const page = renderer('books-grid', {
        initialBooks: [a],
        localStorage: {
            getItem: key => storage.get(key) ?? null,
            setItem: (key, value) => storage.set(key, value),
            removeItem: key => storage.delete(key),
        },
    });
    browserHistory(page.context, '?category=hardcover-fiction&lang=' + lang);
    page.context.window.currentCategory = 'hardcover-fiction';
    const requests = [];
    page.context.fetch = async url => {
        const category = new URL(url, 'https://bookrank.example').searchParams.get('category');
        requests.push(category);
        const books = category === 'hardcover-fiction' ? [a] : [b];
        return { ok: true, json: async () => ({ success: true, data: {
            books, update_time: null, update_frequency: 'weekly', list_published_date: null,
        } }) };
    };
    return { ...page, requests, a, b };
}

test('old category cache cannot hide newly recovered Chinese descriptions', async () => {
    const page = categoryTitlePage({
        'business-books': [isbnBook({ title: 'B ORIGINAL', title_zh: '旧书名', description: '', description_zh: null })],
    }, 'zh', 1);
    let requests = 0;
    page.context.fetch = async () => {
        requests++;
        return { ok: true, json: async () => ({ success: true, data: {
            books: [isbnBook({ title: 'B ORIGINAL', title_zh: '新书名', description_zh: '新补充的中文简介。' })],
            update_time: null, update_frequency: 'weekly', list_published_date: null,
        } }) };
    };
    await page.context.changeCategory('business-books');
    assert.equal(requests, 1);
    assert.match(page.container.innerHTML, /<p class="card-desc">新补充的中文简介。<\/p>/);
});

test('returning from category B cannot replace translated SSR A with an old untranslated cache', async () => {
    const { context, container, requests } = categoryTitlePage({
        'hardcover-fiction': [isbnBook({ title: 'A ORIGINAL', title_zh: null })],
        'business-books': [isbnBook({ title: 'B ORIGINAL', title_zh: '乙书新译名' })],
    });
    context.rerenderCurrentBooks('zh');
    assert.match(container.innerHTML, /<h3[^>]*>甲书新译名<\/h3>/);
    await context.changeCategory('business-books');
    assert.match(container.innerHTML, /<h3[^>]*>乙书新译名<\/h3>/);
    await context.changeCategory('hardcover-fiction');
    assert.match(container.innerHTML, /<h3[^>]*>甲书新译名<\/h3>/);
    assert.deepEqual(requests, ['hardcover-fiction']);
    for (const [language, expected] of [['en', 'A ORIGINAL'], ['zh', '甲书新译名'], ['en', 'A ORIGINAL']]) {
        context.window._onlanguagechange({ detail: { language } });
        assert.match(container.innerHTML, new RegExp('<h3[^>]*>' + expected + '</h3>'));
    }
});

for (const lang of ['zh', 'en']) {
    for (const title of [null, '   ']) {
        test(`old category B cache with ${JSON.stringify(title)} translation fetches current bilingual titles in ${lang}`, async () => {
            const { context, container, requests } = categoryTitlePage({
                'business-books': [isbnBook({ title: 'B ORIGINAL', title_zh: title })],
            }, lang);
            await context.changeCategory('business-books');
            assert.deepEqual(requests, ['business-books']);
            assert.match(container.innerHTML, new RegExp('<h3[^>]*>' + (lang === 'zh' ? '乙书新译名' : 'B ORIGINAL') + '</h3>'));
            context.window._onlanguagechange({ detail: { language: 'zh' } });
            assert.match(container.innerHTML, /<h3[^>]*>乙书新译名<\/h3>/);
            context.window._onlanguagechange({ detail: { language: 'en' } });
            assert.match(container.innerHTML, /<h3[^>]*>B ORIGINAL<\/h3>/);
            context.window._onlanguagechange({ detail: { language: 'zh' } });
            assert.match(container.innerHTML, /<h3[^>]*>乙书新译名<\/h3>/);
        });
    }
}

test('an untranslated memory cache is refreshed before rendering a category', async () => {
    const { context, container, requests } = categoryTitlePage({});
    vm.runInContext("categoryCache.set('business-books', [{ title: 'B ORIGINAL', title_zh: null }], null, 'weekly', null)", context);
    await context.changeCategory('business-books');
    assert.deepEqual(requests, ['business-books']);
    assert.match(container.innerHTML, /<h3[^>]*>乙书新译名<\/h3>/);
});

test('an English-only API response renders once and retries translation data on the next category visit', async () => {
    const { context, container, a } = categoryTitlePage({});
    let requests = 0;
    context.fetch = async url => {
        requests++;
        const books = url.includes('business-books')
            ? [isbnBook({ title: 'B ORIGINAL', title_zh: null })]
            : [a];
        return { ok: true, json: async () => ({ success: true, data: {
            books, update_time: null, update_frequency: 'weekly', list_published_date: null,
        } }) };
    };
    await context.changeCategory('business-books');
    assert.equal(requests, 1, 'missing translations must not trigger an immediate request loop');
    assert.match(container.innerHTML, /<h3[^>]*>B ORIGINAL<\/h3>/);
    await context.changeCategory('hardcover-fiction');
    await context.changeCategory('business-books');
    assert.equal(requests, 3, 'revisiting a category must retry its untranslated cached data');
    assert.match(container.innerHTML, /<h3[^>]*>B ORIGINAL<\/h3>/);
});

function renderedDetailUrl(container) {
    const link = container.innerHTML.match(/<a class="card-link" href="([^"]+)"/);
    assert.ok(link, 'the actual dynamic card must contain its native detail link');
    return new URL(link[1].replaceAll('&amp;', '&'), 'https://bookrank.example');
}

test('language redraw after switching to an empty ranking keeps it empty', async () => {
    const { context, container } = renderer('books-grid', { initialBooks: [isbnBook()] });
    browserHistory(context, '?lang=en');
    context.fetch = async () => ({ ok: true, json: async () => ({ success: true, data: { books: [] } }) });
    await context.changeCategory('business-books');
    assert.equal(container.innerHTML, '');
    context.rerenderCurrentBooks('zh');
    assert.equal(container.innerHTML, '');
});

test('dynamic card links select a valid ISBN or stable ID', () => {
    const { context, container } = renderer('books-grid');
    for (const [isbn13, isbn10, expected] of [
        ['978-0-306-40615-7', '014312755X', '9780306406157'],
        ['bad', '0 143 12755 x', '014312755X'],
        ['', 'bad', null],
    ]) {
        context.updateBooksOnPage([isbnBook({ isbn13, isbn10, id: 'stable-book' })], 'hardcover-fiction', null);
        const params = renderedDetailUrl(container).searchParams;
        assert.equal(params.get('source_isbn'), expected);
        assert.equal(params.get('source_id'), expected ? null : 'stable-book');
    }
    context.updateBooksOnPage([isbnBook({ isbn13: '', isbn10: '', id: ' ' })], 'hardcover-fiction', null);
    assert.doesNotMatch(container.innerHTML, /href="\/book\//);
    assert.match(container.innerHTML, /aria-disabled="true"/);
    const attributes = { 'data-index': '4', 'data-category': 'fiction' };
    const card = { getAttribute: key => attributes[key] };
    const click = () => context.handleCardClick({ target: { closest: selector => selector.startsWith('.card[') ? card : null } });
    click();
    assert.equal(context.window.location.href, '');
    attributes['data-source-id'] = 'stable-book';
    click();
    assert.equal(new URL(context.window.location.href, 'https://bookrank.example').searchParams.get('source_id'), 'stable-book');
});

for (const mode of ['cache', 'fetch']) {
    for (const search of ['?lang=en&view=compact', '?category=hardcover-fiction&lang=en&view=compact&search=rain&page=3']) {
        test(`dynamic ${mode} cards return to the selected category from ${search}`, async () => {
            const { context, container } = renderer('books-grid');
            const pushes = browserHistory(context, search);
            const books = [isbnBook({ title: 'ATOMIC HABITS', title_zh: '原子习惯' })];
            let requests = 0;
            context.fetch = async () => {
                requests++;
                return { ok: true, json: async () => ({ success: true, data: { books } }) };
            };
            if (mode === 'cache') {
                context.cachedBooks = books;
                vm.runInContext("categoryCache.set('business-books', cachedBooks, null, 'weekly', null)", context);
            }

            await context.changeCategory('business-books');
            assert.equal(requests, mode === 'cache' ? 0 : 1, mode + ': request count confirms the intended card-render path');

            const detail = renderedDetailUrl(container);
            const back = new URL(detail.searchParams.get('return_to'), 'https://bookrank.example');
            assert.equal(back.searchParams.get('category'), 'business-books');
            assert.equal(back.searchParams.get('lang'), 'en');
            assert.equal(back.searchParams.get('view'), 'compact');
            assert.equal(back.searchParams.has('search'), false, 'category switches keep the existing search reset');
            assert.equal(back.searchParams.has('page'), false, 'category switches keep the existing page reset');
            assert.equal(detail.searchParams.get('lang'), 'en');
            assert.equal(detail.searchParams.get('category'), 'business-books');
            assert.equal(detail.searchParams.get('return_to'), context.window.location.pathname + context.window.location.search);
            assert.deepEqual(pushes, ['/?category=business-books&lang=en&view=compact']);
        });
    }
}

test('dynamic search cards retain the full current return context without replacing the source category', () => {
    const { context, container } = renderer('books-grid');
    const search = '?category=hardcover-fiction&lang=en&view=compact&search=rain&page=3';
    const pushes = browserHistory(context, search);
    context.updateBooksOnPage([isbnBook({ source_index: 7, source_category: 'hardcover-nonfiction' })], 'hardcover-fiction', null);
    const detail = renderedDetailUrl(container);
    assert.equal(detail.pathname, '/book/7');
    assert.equal(detail.searchParams.get('category'), 'hardcover-nonfiction');
    assert.equal(detail.searchParams.get('return_to'), '/' + search);
    assert.deepEqual(pushes, []);
});

test('failed category requests leave the current URL and history unchanged', async () => {
    const { context } = renderer('books-grid');
    const pushes = browserHistory(context, '?category=hardcover-fiction&lang=en&view=compact');
    const before = context.window.location.href;
    const originalGet = context.document.getElementById;
    context.document.getElementById = id => id === 'category-select' ? { value: 'hardcover-fiction' } : originalGet(id);
    context.document.querySelectorAll = () => [];
    context.console = { ...console, error() {} };
    context.showToast = () => {};
    context.fetch = async () => ({ ok: false });
    await context.changeCategory('business-books');
    assert.equal(context.window.location.href, before);
    assert.deepEqual(pushes, []);
});

test('popstate reloads the restored category context without adding a history entry', () => {
    const { context } = renderer('books-grid');
    const pushes = browserHistory(context, '?category=business-books&lang=en&view=compact');
    context.window._onpopstate();
    assert.equal(context.window.location._reloaded, true);
    assert.deepEqual(pushes, []);
});

// 收藏格式应与现有 API 一致；运行实际函数，避免只匹配源码中的正则文本。
function favoriteFormatVM(end, isbn, lang = 'zh') {
    const attributes = new Map([['data-isbn', isbn], ['aria-pressed', 'false']]);
    const classes = new Set();
    const button = {
        dataset: {}, disabled: false, title: '',
        getAttribute: name => attributes.get(name) ?? null,
        setAttribute: (name, value) => attributes.set(name, String(value)),
        removeAttribute: name => attributes.delete(name),
        classList: {
            contains: name => classes.has(name),
            add: name => classes.add(name),
            remove: name => classes.delete(name),
        },
        querySelector: () => null,
        addEventListener() {},
    };
    const file = end === 'desktop' ? '../static/js/base.js' : '../static/mobile/js/mobile.js';
    const actualSource = readFileSync(new URL(file, import.meta.url), 'utf8');
    const startMarker = end === 'desktop' ? '// ===== Favorite Functions =====' : '    function normalizeIsbn';
    const endMarker = end === 'desktop' ? '// ===== Filter Functions =====' : '    function initFavoriteRemove';
    const start = actualSource.indexOf(startMarker);
    const stop = actualSource.indexOf(endMarker, start);
    assert.ok(start >= 0 && stop > start, 'the shipped favorite functions must be present');
    const api = {}, calls = [];
    const network = async (url, options = {}) => {
        calls.push({ url, method: options.method || 'GET' });
        return { ok: true, json: async () => ({ success: true, data: { favorites: [], total: 0 } }) };
    };
    const document = {
        documentElement: { getAttribute: () => lang },
        querySelectorAll: selector => selector.includes('favorite') ? [button] : [],
        querySelector: () => null,
    };
    const expose = end === 'desktop'
        ? 'Object.assign(api, {normalizeIsbn, hydrate: hydrateFavorites, toggle: () => toggleFavorite(button, button.getAttribute("data-isbn"))});'
        : 'Object.assign(api, {normalizeIsbn, hydrate: initMobileFavorites, toggle: () => toggleMobileFavorite(button)});';
    vm.runInNewContext(actualSource.slice(start, stop) + '\n' + expose, {
        api, button, document, fetch: network, csrfFetch: network,
        window: {}, getCurrentLang: () => lang, showToast() {}, toast() {},
        setTimeout() {}, clearTimeout() {},
    });
    return { api, button, calls };
}

for (const end of ['desktop', 'mobile']) {
    test(`${end}: favorite ISBN format preserves existing accepted forms without checksum tightening`, () => {
        const { api } = favoriteFormatVM(end, '9780306406157');
        assert.equal(api.normalizeIsbn('978-0-306-40615-7'), '9780306406157');
        assert.equal(api.normalizeIsbn('979 1234567890'), '9791234567890');
        assert.equal(api.normalizeIsbn('0-143-12755-x'), '014312755X');
        assert.equal(api.normalizeIsbn('0316608327'), '0316608327');
    });

    test(`${end}: favorite ISBN rejects thirteen digits outside the API prefix contract`, () => {
        const { api } = favoriteFormatVM(end, '1234567890123');
        for (const invalid of ['1234567890123', '9771234567890', '123-4567890123']) {
            assert.equal(Boolean(api.normalizeIsbn(invalid)), false, invalid);
        }
    });

    for (const lang of ['zh', 'en']) {
        test(`${end}/${lang}: hydration disables malformed ISBN with a label before the GET resolves`, async () => {
            const { api, button, calls } = favoriteFormatVM(end, '1234567890123', lang);
            api.hydrate();
            assert.equal(button.disabled, true);
            assert.match(button.getAttribute('aria-label'), lang === 'en' ? /Invalid ISBN|Invalid or missing ISBN/ : /ISBN.*无效/);
            await new Promise(resolve => setImmediate(resolve));
            assert.equal(button.disabled, true);
            api.toggle();
            await new Promise(resolve => setImmediate(resolve));
            assert.equal(calls.filter(call => call.method === 'POST' || call.method === 'DELETE').length, 0);
            assert.equal(button.getAttribute('aria-pressed'), 'false');
        });
    }

    test(`${end}: direct repeated clicks on malformed ISBN send no mutations`, async () => {
        const { api, button, calls } = favoriteFormatVM(end, '1234567890123');
        api.toggle();
        api.toggle();
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(calls.filter(call => call.method === 'POST' || call.method === 'DELETE').length, 0);
        assert.equal(button.disabled, true);
        assert.equal(button.getAttribute('aria-pressed'), 'false');
    });
}


test('initial Chinese rerender keeps missing title eligible for on-demand translation', () => {
    const { context, container } = renderer('books-grid', {
        initialBooks: [
            { isbn13: '9781639739134', title: 'A COURT OF SPLINTERED HARMONY', title_zh: null, author: 'Writer' },
            { isbn13: '9781682818084', title: 'THRESHING DAY', title_zh: '试炼之日', author: 'Writer' },
        ],
        localStorage: { getItem: () => 'zh' },
    });
    context.window._onlanguagechange({ detail: { language: 'zh' } });
    const cards = container.innerHTML.match(/<article[\s\S]*?<\/article>/g);
    assert.equal(cards.length, 2);
    assert.match(cards[0], /data-needs-translation="1"/);
    assert.doesNotMatch(cards[1], /data-needs-translation/);
    context.window._onlanguagechange({ detail: { language: 'en' } });
    assert.doesNotMatch(container.innerHTML, /data-needs-translation/);
});


test('on-demand translation survives an English-Chinese rerender', async () => {
    const { context, container } = renderer('books-grid', {
        initialBooks: [{
            isbn13: '9781639739134', title: 'A COURT OF SPLINTERED HARMONY',
            title_zh: null, description: 'An English description.', description_zh: null, author: 'Writer',
        }],
        localStorage: { getItem: () => 'zh' },
    });
    const titleElement = { textContent: '', setAttribute() {} };
    const descElement = { textContent: '' };
    const card = {
        getAttribute: name => name === 'data-isbn' ? '9781639739134' : null,
        removeAttribute() {},
        querySelector(selector) {
            if (selector === 'h3.card-title') return titleElement;
            if (selector === 'p.card-desc, p.list-item-desc') return descElement;
            return null;
        },
    };
    context.document.documentElement = { getAttribute: () => 'zh-CN' };
    context.document.querySelectorAll = () => [card];
    context.setTimeout = callback => callback();
    context.fetch = async () => ({ ok: true, json: async () => ({
        data: { book: { title_zh: '模拟译名', description_zh: '模拟简介' } },
    }) });
    context.initOnDemandTranslation();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(titleElement.textContent, '模拟译名');
    assert.equal(descElement.textContent, '模拟简介');
    context.window._onlanguagechange({ detail: { language: 'en' } });
    assert.match(container.innerHTML, /<h3[^>]*>A COURT OF SPLINTERED HARMONY<\/h3>/);
    context.window._onlanguagechange({ detail: { language: 'zh' } });
    assert.match(container.innerHTML, /<h3[^>]*>模拟译名<\/h3>/);
    assert.match(container.innerHTML, /<p class="card-desc">模拟简介<\/p>/);
});


test('switching an initially English page to Chinese starts on-demand translation once', async () => {
    let language = 'en';
    const { context, container } = renderer('books-grid', {
        initialBooks: [{
            isbn13: '9781639739134', title: 'A COURT OF SPLINTERED HARMONY',
            title_zh: null, description: 'An English description.', author: 'Writer',
        }],
        localStorage: { getItem: () => language },
    });
    const titleElement = { textContent: '', setAttribute() {} };
    const card = {
        getAttribute: name => name === 'data-isbn' ? '9781639739134' : null,
        removeAttribute() {},
        querySelector: selector => selector === 'h3.card-title' ? titleElement : null,
    };
    context.document.readyState = 'complete';
    context.document.documentElement = { getAttribute: () => language };
    context.document.querySelectorAll = () => container.innerHTML.includes('data-needs-translation="1"') ? [card] : [];
    context.setTimeout = callback => callback();
    const requests = [];
    context.fetch = async url => {
        requests.push(url);
        return { ok: true, json: async () => ({ data: { book: { title_zh: '模拟译名' } } }) };
    };
    language = 'zh';
    context.window._onlanguagechange({ detail: { language: 'zh' } });
    context.window._onlanguagechange({ detail: { language: 'zh' } });
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(requests, ['/api/translate/book/9781639739134']);
    assert.equal(titleElement.textContent, '模拟译名');
    context.window._onlanguagechange({ detail: { language: 'zh' } });
    assert.match(container.innerHTML, /<h3[^>]*>模拟译名<\/h3>/);
});


function translationLifecyclePage({ deferFirst = false } = {}) {
    const first = { isbn13: '9781639739134', title: 'FIRST BOOK', description: 'First description', author: 'Writer' };
    const second = { isbn13: '9780000000002', title: 'SECOND BOOK', description: 'Second description', author: 'Writer' };
    let language = 'zh';
    const page = renderer('books-grid', {
        initialBooks: [first],
        localStorage: { getItem: () => language, setItem() {}, removeItem() {} },
    });
    let markup = '';
    let cards = [];
    Object.defineProperty(page.container, 'innerHTML', {
        get() { return markup; },
        set(value) {
            cards.forEach(card => { card.isConnected = false; });
            markup = value;
            cards = [...value.matchAll(/<article[\s\S]*?<\/article>/g)].map(match => {
                const html = match[0];
                const isbn = /data-isbn="([^"]*)"/.exec(html)?.[1] || '';
                const title = {
                    textContent: /<h3[^>]*>([^<]*)<\/h3>/.exec(html)?.[1] || '',
                    setAttribute() {},
                    insertAdjacentElement(_where, element) { card.original = element; },
                };
                const desc = { textContent: /<p class="card-desc">([^<]*)<\/p>/.exec(html)?.[1] || '' };
                const card = {
                    isbn, title, desc, original: null, isConnected: true, needsTranslation: html.includes('data-needs-translation="1"'),
                    getAttribute: key => key === 'data-isbn' ? isbn : null,
                    removeAttribute(key) { if (key === 'data-needs-translation') this.needsTranslation = false; },
                    querySelector(selector) {
                        if (selector === 'h3.card-title') return title;
                        if (selector === 'p.card-desc, p.list-item-desc') return desc;
                        if (selector === '.card-original-title') return this.original;
                        return null;
                    },
                };
                return card;
            });
        },
    });
    page.context.document.readyState = 'complete';
    page.context.document.documentElement = { getAttribute: () => language };
    page.context.document.createElement = () => ({ className: '', textContent: '' });
    page.context.document.querySelectorAll = selector => selector.includes('data-needs-translation')
        ? cards.filter(card => card.needsTranslation) : cards;
    page.context.document.querySelector = selector => {
        const isbn = /^article\[data-isbn="([^"]+)"\]$/.exec(selector)?.[1];
        return isbn ? cards.find(card => card.isbn === isbn) || null : null;
    };
    page.context.setTimeout = callback => callback();
    page.context.window.currentCategory = 'hardcover-fiction';
    page.context.window.history = { pushState() {} };
    const requests = [];
    let resolveFirst;
    const translated = isbn => ({ ok: true, json: async () => ({
        success: true, data: { book: { title_zh: isbn === first.isbn13 ? '第一本' : '第二本', description_zh: '中文简介' } },
    }) });
    page.context.fetch = url => {
        if (url.startsWith('/api/category-books?')) {
            return Promise.resolve({ ok: true, json: async () => ({
                success: true, data: { books: [second], update_time: null, update_frequency: 'weekly', list_published_date: null },
            }) });
        }
        const isbn = url.split('/').pop();
        requests.push(isbn);
        if (deferFirst && isbn === first.isbn13 && !resolveFirst) {
            return new Promise(resolve => { resolveFirst = () => resolve(translated(isbn)); });
        }
        return Promise.resolve(translated(isbn));
    };
    return {
        ...page, requests, first, second,
        get cards() { return cards; },
        start() { page.context.window._onlanguagechange({ detail: { language } }); },
        setLanguage(next) { language = next; page.context.window._onlanguagechange({ detail: { language } }); },
        resolveFirst() { resolveFirst(); },
    };
}

test('switching category starts translation for new untranslated cards', async () => {
    const page = translationLifecyclePage();
    page.start();
    await new Promise(resolve => setImmediate(resolve));
    await page.context.changeCategory('business-books');
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13, page.second.isbn13]);
    assert.equal(page.cards[0].title.textContent, '第二本');
});

test('on-demand translation retains the original title on the visible desktop card', async () => {
    const page = translationLifecyclePage();
    page.start();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(page.cards[0].title.textContent, '第一本');
    assert.equal(page.cards[0].original.textContent, 'FIRST BOOK');
});

test('Chinese ranking search uses cached translations even after changing language', async () => {
    const page = translationLifecyclePage();
    page.context.window.APP_CONFIG.searchQuery = 'writer';
    page.start();
    page.setLanguage('en');
    page.setLanguage('zh');
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, []);
});

test('a category change during a pending translation queues the new category without overlap', async () => {
    const page = translationLifecyclePage({ deferFirst: true });
    page.start();
    await page.context.changeCategory('business-books');
    assert.deepEqual(page.requests, [page.first.isbn13]);
    page.resolveFirst();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13, page.second.isbn13]);
    assert.equal(page.cards[0].title.textContent, '第二本');
});

test('a language rerender during a pending translation updates the live card without duplicate requests', async () => {
    const page = translationLifecyclePage({ deferFirst: true });
    page.start();
    page.setLanguage('en');
    page.setLanguage('zh');
    page.resolveFirst();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13]);
    assert.equal(page.cards[0].title.textContent, '第一本');
});

test('a book missing only its Chinese description remains eligible for translation', () => {
    const page = renderer('books-grid', {
        initialBooks: [{ isbn13: '9781639739134', title: 'FIRST', title_zh: '第一本', description: 'Summary', description_zh: null, author: 'Writer' }],
        localStorage: { getItem: () => 'zh' },
    });
    page.context.window._onlanguagechange({ detail: { language: 'zh' } });
    assert.match(page.container.innerHTML, /data-needs-translation="1"/);
});


test('service unavailable schedules one bounded delayed retry without duplicate loops', async () => {
    const page = translationLifecyclePage();
    const retries = [];
    page.context.setTimeout = (callback, delay) => delay === 20000 ? retries.push(callback) : callback();
    page.context.fetch = url => {
        page.requests.push(url.split('/').pop());
        return Promise.resolve({ ok: false, status: 503 });
    };
    page.start();
    page.context.initOnDemandTranslation();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13]);
    assert.equal(retries.length, 1);
    retries[0]();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13, page.first.isbn13]);
    assert.equal(retries.length, 1);
    assert.equal(page.cards[0].needsTranslation, true);
});

test('translation continues when a delayed retry succeeds', async () => {
    const page = translationLifecyclePage();
    const retries = [];
    page.context.setTimeout = (callback, delay) => delay === 20000 ? retries.push(callback) : callback();
    page.context.fetch = url => {
        page.requests.push(url.split('/').pop());
        if (page.requests.length === 1) return Promise.resolve({ ok: false, status: 503 });
        return Promise.resolve({ ok: true, json: async () => ({
            success: true, data: { book: { title_zh: '恢复的书名', description_zh: '恢复的简介' } },
        }) });
    };
    page.start();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(retries.length, 1);
    retries[0]();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13, page.first.isbn13]);
    assert.equal(page.cards[0].desc.textContent, '恢复的简介');
});

for (const status of [401, 429, 500]) {
    test(`translation status ${status} does not schedule a delayed retry`, async () => {
        const page = translationLifecyclePage();
        const retries = [];
        page.context.setTimeout = (callback, delay) => delay === 20000 ? retries.push(callback) : callback();
        page.context.fetch = url => {
            page.requests.push(url.split('/').pop());
            return Promise.resolve({ ok: false, status });
        };
        page.start();
        await new Promise(resolve => setImmediate(resolve));
        assert.deepEqual(page.requests, [page.first.isbn13]);
        assert.equal(retries.length, 0);
    });
}

test('a delayed retry skips a card removed during category switching', async () => {
    const page = translationLifecyclePage();
    const retries = [];
    page.context.setTimeout = (callback, delay) => delay === 20000 ? retries.push(callback) : callback();
    page.context.fetch = url => {
        if (url.startsWith('/api/category-books?')) {
            return Promise.resolve({ ok: true, json: async () => ({ success: true, data: {
                books: [page.second], update_time: null, update_frequency: 'weekly', list_published_date: null,
            } }) });
        }
        const isbn = url.split('/').pop();
        page.requests.push(isbn);
        if (isbn === page.first.isbn13) return Promise.resolve({ ok: false, status: 503 });
        return Promise.resolve({ ok: true, json: async () => ({
            success: true, data: { book: { title_zh: '第二本', description_zh: '第二本简介' } },
        }) });
    };
    page.start();
    await new Promise(resolve => setImmediate(resolve));
    await page.context.changeCategory('business-books');
    retries[0]();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13, page.second.isbn13]);
    assert.equal(page.cards[0].desc.textContent, '第二本简介');
});

test('partial result preserves the pending description without an immediate retry', async () => {
    const page = translationLifecyclePage();
    page.context.fetch = url => {
        page.requests.push(url.split('/').pop());
        return Promise.resolve({ ok: true, json: async () => ({
            success: true, data: { book: { title_zh: '第一本' }, untranslated_fields: ['description_zh'] },
        }) });
    };
    page.start();
    page.context.initOnDemandTranslation();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(page.requests, [page.first.isbn13]);
    assert.equal(page.cards[0].title.textContent, '第一本');
    assert.equal(page.cards[0].needsTranslation, true);
});
