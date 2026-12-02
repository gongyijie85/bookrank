/* ============================================
   BookRank 首页交互逻辑 (Notion 设计系统)
   ============================================ */

// 模块级状态：当前加载的图书数据 + 分类
// 用于切换语言时本地重渲染（无需重新请求 API）
let booksData = [];
let currentCategory = '';
let onDemandTranslationActive = false;
let onDemandTranslationPending = false;
let onDemandTranslationCards = new Set();

// 启动时从服务端嵌入的 JSON 节点读取初始数据（首页 SSR 渲染时已生成）
(function initModuleState() {
    var node = document.getElementById('initial-books-data');
    if (node) {
        try {
            booksData = JSON.parse(node.textContent || '[]');
        } catch (e) {
            console.warn('initModuleState: 解析 initial-books-data 失败', e);
        }
    }
    if (window.APP_CONFIG && window.APP_CONFIG.currentCategory) {
        currentCategory = window.APP_CONFIG.currentCategory;
    }
})();

// 语言控制变量（统一读取：app_language 优先，兼容旧 bookrank_language 键）
let currentLanguage = (function () {
    const urlLang = new URLSearchParams(window.location.search).get('lang');
    if (urlLang === 'zh' || urlLang === 'en') { return urlLang; }
    let saved = null;
    try {
        saved = localStorage.getItem('app_language') || localStorage.getItem('bookrank_language');
    } catch (e) {
        // 隐私模式或禁用存储：忽略已保存偏好
    }
    if (saved === 'zh' || saved === 'en') { return saved; }
    const htmlLang = document.documentElement.lang || '';
    if (htmlLang === 'zh' || htmlLang === 'zh-CN') { return 'zh'; }
    if (htmlLang === 'en') { return 'en'; }
    return 'en';
})();

/**
 * 封面地址规范化。优先用 cover.js 挂上的 BookRankCover.toSrc；
 * 脚本未加载时不能身份回退——那会把 static01.nyt.com 等境外图床写进 img src，
 * 国内用户这一屏封面就会变成占位图。回退规则必须与 cover.js / cover_urls.py 一致。
 */
function coverToSrc(raw) {
    if (window.BookRankCover && typeof window.BookRankCover.toSrc === 'function') {
        return window.BookRankCover.toSrc(raw);
    }
    const value = raw == null ? '' : String(raw).trim();
    if (!value) return '';
    if (value.indexOf('/static/') === 0 || value.indexOf('/cache/images/') === 0 || value.indexOf('/cover') === 0) {
        return value;
    }
    return '/cover?src=' + encodeURIComponent(value);
}

function updateLanguageButtons(lang) {
    const zhBtn = document.getElementById('lang-zh');
    const enBtn = document.getElementById('lang-en');
    if (zhBtn) {
        zhBtn.classList.toggle('active', lang === 'zh');
        zhBtn.setAttribute('aria-pressed', lang === 'zh');
    }
    if (enBtn) {
        enBtn.classList.toggle('active', lang === 'en');
        enBtn.setAttribute('aria-pressed', lang === 'en');
    }
}

// ========== 搜索功能 ==========

function saveSearchHistory(query) {
    if (!query || !query.trim()) return;
    try {
        let history = JSON.parse(localStorage.getItem('bookrank_search_history') || '[]');
        history = history.filter(item => item.query !== query.trim());
        history.unshift({
            query: query.trim(),
            timestamp: Date.now()
        });
        history = history.slice(0, 20);
        localStorage.setItem('bookrank_search_history', JSON.stringify(history));
    } catch (e) {
        console.error('保存搜索历史失败:', e);
    }
}

function renderSearchSuggestions() {
    const suggestionsEl = document.getElementById('search-suggestions');
    const searchInput = document.getElementById('search-input');
    if (!suggestionsEl || !searchInput) return;

    const query = searchInput.value.trim();
    let history = [];
    try {
        history = JSON.parse(localStorage.getItem('bookrank_search_history') || '[]');
    } catch (e) {
        // 空历史或脏数据：视为无历史继续
    }

    if (query) {
        const books = (Array.isArray(booksData) && booksData.length > 0) ? booksData : (window.booksData || []);
        const isbnQuery = rankingIsbn(query);
        const textQuery = query.toLowerCase();
        const results = books.filter(book => {
            if (isbnQuery) {
                return [book.isbn13, book.isbn10].some(value => rankingIsbn(value) === isbnQuery);
            }
            return [book.title, book.title_zh, book.author, book.author_zh]
                .some(value => typeof value === 'string' && value.toLowerCase().includes(textQuery));
        }).slice(0, 5);

        if (results.length === 0 && history.length === 0) {
            suggestionsEl.style.display = 'none';
            return;
        }

        let html = '';
        if (results.length > 0) {
            html += `<div class="suggestions-header">${esc(t('search_books', currentLanguage))}</div>`;
            html += '<ul class="suggestions-list">';
            results.forEach(book => {
                const title = currentLanguage === 'zh' ? (book.title_zh || book.title) : (book.title || book.title_zh);
                const selectedQuery = isbnQuery || title || rankingIsbn(book.isbn13, book.isbn10) || query;
                html += `
                    <li class="suggestion-item" data-search-query="${esc(selectedQuery)}">
                        <svg class="icon" width="16" height="16"><use href="#icon-search"/></svg>
                        <span>${esc(title || selectedQuery)}</span>
                    </li>`;
            });
            html += '</ul>';
        }

        if (history.length > 0) {
            html += `<div class="suggestions-header">${esc(t('search_history', currentLanguage))}</div>`;
            html += '<ul class="suggestions-list">';
            history.slice(0, 5).forEach(item => {
                html += `
                    <li class="suggestion-item" data-search-query="${esc(item.query)}">
                        <svg class="icon" width="16" height="16"><use href="#icon-clock"/></svg>
                        <span>${esc(item.query)}</span>
                        <svg class="icon delete-history" width="14" height="14" data-delete-query="${esc(item.query)}"><use href="#icon-x"/></svg>
                    </li>`;
            });
            html += '</ul>';
        }

        suggestionsEl.innerHTML = html;
        suggestionsEl.style.display = 'block';
    } else if (history.length > 0) {
        let html = `<div class="suggestions-header">${esc(t('search_history', currentLanguage))}</div>`;
        html += '<ul class="suggestions-list">';
        history.slice(0, 10).forEach(item => {
            html += `
                <li class="suggestion-item" data-search-query="${esc(item.query)}">
                    <svg class="icon" width="16" height="16"><use href="#icon-clock"/></svg>
                    <span>${esc(item.query)}</span>
                    <svg class="icon delete-history" width="14" height="14" data-delete-query="${esc(item.query)}"><use href="#icon-x"/></svg>
                </li>`;
        });
        html += '</ul>';
        suggestionsEl.innerHTML = html;
        suggestionsEl.style.display = 'block';
    } else {
        suggestionsEl.style.display = 'none';
    }
}

function deleteHistoryItem(query) {
    try {
        let history = JSON.parse(localStorage.getItem('bookrank_search_history') || '[]');
        history = history.filter(item => item.query !== query);
        localStorage.setItem('bookrank_search_history', JSON.stringify(history));
        renderSearchSuggestions();
    } catch (e) {
        console.error('删除搜索历史失败:', e);
    }
}

function applySearch(query) {
    const searchInput = document.getElementById('search-input');
    if (searchInput) {
        searchInput.value = query;
    }
    const suggestionsEl = document.getElementById('search-suggestions');
    if (suggestionsEl) {
        suggestionsEl.style.display = 'none';
    }
    saveSearchHistory(query);
    applyFilters();
}

// ========== 收藏功能 ==========

// ========== 分享功能 ==========

function shareBook(title, author) {
    if (navigator.share) {
        navigator.share({
            title: `${title} - BookRank`,
            text: `我在 BookRank 发现了好书: ${title} (${author})`,
            url: window.location.href
        }).catch(() => {});
    } else {
        const text = `${title} - ${author}`;
        navigator.clipboard.writeText(text).then(() => {
            showToast('已复制到剪贴板', 'success');
        }).catch(() => {
            showToast('复制失败', 'error');
        });
    }
}

// ========== UI 辅助函数 ==========

/**
 * v0.9.55: 共享分类映射表的本地别名（指向 window.CATEGORIES.getLabel）
 * 之前由 translations.js 暴露为全局函数；现在改从 categories.js 共享模块取
 */
function getCategoryLabel(categoryId, lang) {
    if (typeof window !== 'undefined' && window.CATEGORIES && window.CATEGORIES.getLabel) {
        return window.CATEGORIES.getLabel(categoryId, lang);
    }
    return categoryId;
}

/**
 * v0.9.55: 8 个 skeleton 骨架卡 HTML（与真实卡片等高、动画流畅）
 * 用于分类切换的"按需加载"过程，避免出现空白闪烁
 */
function buildSkeletonCardsHTML(count) {
    var n = count || 8;
    var html = '';
    for (var i = 0; i < n; i++) {
        html += '<article class="card card-skeleton" aria-hidden="true">'
              + '    <div class="skeleton skeleton-image"></div>'
              + '    <div class="skeleton-content">'
              + '        <div class="skeleton skeleton-title"></div>'
              + '        <div class="skeleton skeleton-author"></div>'
              + '        <div class="skeleton skeleton-tag"></div>'
              + '    </div>'
              + '</article>';
    }
    return html;
}

function showSkeleton() {
    var grid = document.getElementById('books-grid');
    if (grid) grid.innerHTML = buildSkeletonCardsHTML(8);
}

function hideSkeleton() {
    // 实际渲染由 updateBooksOnPage 完成；这里只做兜底清理
    var skeletons = document.querySelectorAll('.card-skeleton');
    skeletons.forEach(function(el) { if (el.parentNode) el.parentNode.removeChild(el); });
}

function showLoading(text) {
    const overlay = document.getElementById('loading-overlay');
    const textEl = document.getElementById('loading-text');
    if (overlay) overlay.style.display = 'flex';
    if (textEl && text) textEl.textContent = text;
}

function hideLoading() {
    const overlay = document.getElementById('loading-overlay');
    if (overlay) overlay.style.display = 'none';
}


// ========== 初始化 ==========

document.addEventListener('DOMContentLoaded', function() {
    updateLanguageButtons(currentLanguage);

    if (currentLanguage === 'zh') {
        if (typeof BookI18n !== 'undefined') {
            BookI18n.applyLanguage('zh');
        }
    }
});

// ========== 原有功能保持不变 ==========

/**
 * v0.9.55: 分类缓存（localStorage 持久层 + 内存热层）
 * 内存热层：本次会话内已加载的分类瞬时切换不消耗 NYT API
 * localStorage 持久层：跨会话 24h 内切换同分类也走缓存
 */
const _memoryCategoryCache = new Map();
const _CATEGORY_CACHE_VERSION = 3;

function hasTranslatedCategoryTitles(books) {
    return Array.isArray(books) && books.every(book =>
        book && typeof book.title_zh === 'string' && book.title_zh.trim().length > 0
    );
}

const categoryCache = {
    get: function(category) {
        // 1) 内存热层（本次会话）
        if (_memoryCategoryCache.has(category)) {
            const cached = _memoryCategoryCache.get(category);
            if (cached.version === _CATEGORY_CACHE_VERSION && hasTranslatedCategoryTitles(cached.books)) return cached;
            _memoryCategoryCache.delete(category);
        }
        // 2) localStorage 持久层（24h 跨会话）
        try {
            const key = `bookrank_category_${category}`;
            const data = localStorage.getItem(key);
            if (data) {
                const parsed = JSON.parse(data);
                const hasMetadata = ['updateTime', 'updateFrequency', 'listPublishedDate']
                    .every(field => Object.prototype.hasOwnProperty.call(parsed, field));
                // 缺译数据下次访问时重取，避免 24h 旧缓存盖过服务端新补齐的书名。
                if (parsed.version === _CATEGORY_CACHE_VERSION && Date.now() - parsed.timestamp < 86400000 &&
                    hasTranslatedCategoryTitles(parsed.books) && hasMetadata) {
                    // 命中后回填内存热层，下次切换瞬时
                    _memoryCategoryCache.set(category, parsed);
                    return parsed;
                }
                localStorage.removeItem(key);
            }
        } catch (e) { /* 忽略 */ }
        return null;
    },
    set: function(category, books, updateTime, updateFrequency, listPublishedDate) {
        const data = {
            version: _CATEGORY_CACHE_VERSION,
            timestamp: Date.now(),
            books: books,
            updateTime: updateTime,
            updateFrequency: updateFrequency,
            listPublishedDate: listPublishedDate
        };
        // 内存热层立即写入
        _memoryCategoryCache.set(category, data);
        // localStorage 持久化（24h TTL）
        try {
            const key = `bookrank_category_${category}`;
            localStorage.setItem(key, JSON.stringify(data));
        } catch (e) { /* 忽略 */ }
    },
};

/**
 * 当前页面是否处于搜索 / 加载错误状态。
 * 搜索是跨全部分类的临时视图：此时用下拉切换分类，旧输入框与状态条不会随
 * AJAX 重绘而清除，必须整页跳转到仅分类的 URL 才能复位。
 */
function hasActiveSearchOrErrorState() {
    if (window.APP_CONFIG && window.APP_CONFIG.searchQuery) return true;
    return !!document.querySelector(
        '.search-state[data-search-state="empty"],' +
        '.search-state[data-search-state="partial"],' +
        '.search-state[data-search-state="failed"],' +
        '.search-state[data-search-state="load-failed"]'
    );
}

/**
 * v0.9.55: 切换分类 - 优先走缓存，未命中才请求 API
 */
async function changeCategory(category) {
    // 保留当前有效的 lang/view 上下文；fresh URLSearchParams 仍会丢弃 search/page 等其它过滤条件
    const currentParams = new URLSearchParams(window.location.search);
    const keepLang = currentParams.get('lang');
    const keepView = currentParams.get('view');
    const isZhEn = v => v === 'zh' || v === 'en';
    const isValidView = v => v === 'grid' || v === 'list' || v === 'compact';

    // 从搜索/错误状态切换分类：整页跳转到仅分类的 URL（丢弃 search 参数），
    // 使搜索输入框与状态条复位。首个切换即整页跳转，故本次页面加载内的
    // APP_CONFIG.searchQuery 随即清空，不会把后续普通切换误判为搜索态。
    if (hasActiveSearchOrErrorState()) {
        const params = new URLSearchParams();
        params.set('category', category);
        if (isZhEn(keepLang)) { params.set('lang', keepLang); }
        if (isValidView(keepView)) { params.set('view', keepView); }
        window.location.href = window.location.pathname + '?' + params.toString();
        return;
    }
    if (category === window.currentCategory) return;

    // 命中缓存：本地已有数据 → 直接渲染，不显示 skeleton
    const cached = categoryCache.get(category);
    if (cached && Array.isArray(cached.books) && cached.books.length > 0) {
        const cachedBooks = cached.books;
        window.currentCategory = category;
        window.booksData = cachedBooks;
        currentCategory = category;
        booksData = cachedBooks;

        if (typeof BookI18n !== 'undefined') {
            BookI18n.clear();
            BookI18n.registerAll(cachedBooks);
        }
        const params = new URLSearchParams();
        params.set('category', category);
        if (isZhEn(keepLang)) { params.set('lang', keepLang); }
        if (isValidView(keepView)) { params.set('view', keepView); }
        const newUrl = window.location.pathname + '?' + params.toString();
        window.history.pushState({ category }, '', newUrl);
        updateBooksOnPage(
            cachedBooks,
            category,
            cached.updateTime,
            cached.updateFrequency,
            cached.listPublishedDate
        );
        if (currentLanguage === 'zh' && typeof BookI18n !== 'undefined') {
            BookI18n.applyLanguage('zh');
        }
        return;
    }

    // 未命中缓存：显示 skeleton 占位 + 全屏 loading
    showSkeleton();
    showLoading('加载中...');

    try {
        const response = await fetch(`/api/category-books?category=${encodeURIComponent(category)}&view=cards`, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        });

        if (!response.ok) {
            throw new Error('网络请求失败');
        }

        const data = await response.json();

        if (!data.success) {
            throw new Error(data.message || data.error || '加载失败');
        }

        const apiData = data.data || data;
        const books = apiData.books || [];

        // 写入缓存（内存 + localStorage）
        categoryCache.set(
            category,
            books,
            apiData.update_time,
            apiData.update_frequency,
            apiData.list_published_date
        );

        window.currentCategory = category;
        window.booksData = books;
        currentCategory = category;     // 模块级，供 rerenderCurrentBooks 使用
        booksData = books;             // 模块级，供 rerenderCurrentBooks 使用

        if (typeof BookI18n !== 'undefined') {
            BookI18n.clear();
            BookI18n.registerAll(books);
        }

        const params = new URLSearchParams();
        params.set('category', category);
        if (isZhEn(keepLang)) { params.set('lang', keepLang); }
        if (isValidView(keepView)) { params.set('view', keepView); }
        const newUrl = window.location.pathname + '?' + params.toString();
        window.history.pushState({ category }, '', newUrl);

        updateBooksOnPage(books, category, apiData.update_time, apiData.update_frequency, apiData.list_published_date);

        hideLoading();

        if (currentLanguage === 'zh' && typeof BookI18n !== 'undefined') {
            BookI18n.applyLanguage('zh');
        }

    } catch (error) {
        console.error('分类切换失败:', error);
        showToast(t('toast_category_load_failed', currentLanguage), 'error');
        hideSkeleton();
        hideLoading();
        document.getElementById('category-select').value = window.currentCategory;
    }
}

/**
 * 根据当前语言解析图书分类标签
 * 优先级：1) book 数据自带的中英文名 → 2) CATEGORY_LABELS 映射表 → 3) 默认兜底
 * @param {Object} book - 图书数据对象
 * @param {string} categoryId - 服务端 CATEGORIES 的 key
 * @param {string} lang - 'zh' | 'en'
 * @returns {string} 分类标签文本
 */
function resolveCategoryLabel(book, categoryId, lang) {
    if (lang === 'zh') {
        return book.category_name
            || (typeof getCategoryLabel === 'function' ? getCategoryLabel(categoryId, 'zh') : null)
            || '虚构类';
    }
    return book.list_name
        || book.category_name
        || (typeof getCategoryLabel === 'function' ? getCategoryLabel(categoryId, 'en') : null)
        || 'Fiction';
}

/**
 * 用指定语言重渲染当前已加载的图书（grid + list 视图）
 * 切换语言时被 languagechange 监听器调用，不重新请求 API
 * booksData 由 SSR 初始化，切换分类后（含空榜）使用当前分类的数据。
 * @param {string} lang - 'zh' | 'en'
 */
function rerenderCurrentBooks(lang) {
    var books = booksData;
    if (!Array.isArray(books)) {
        return;
    }
    var category = currentCategory || (window.APP_CONFIG && window.APP_CONFIG.currentCategory) || 'hardcover-fiction';
    var timeEl = document.querySelector('.page-subtitle time');
    var updateTime = timeEl ? timeEl.getAttribute('datetime') : null;
    try {
        updateBooksOnPage(books, category, updateTime);
    } catch (e) {
        console.error('[rerenderCurrentBooks] FAILED:', e.message);
    }
}

/**
 * 把分类下拉框的 option 文本切换到指定语言
 * @param {string} lang - 'zh' | 'en'
 */
function updateCategorySelectOptions(lang) {
    var selectEl = document.getElementById('category-select');
    if (!selectEl || typeof getCategoryLabel !== 'function') return;
    Array.from(selectEl.options).forEach(function(opt) {
        opt.textContent = getCategoryLabel(opt.value, lang);
    });
}

/**
 * 按当前语言格式化更新时间
 * 中文：原样保留（YYYY-MM-DD HH:mm:ss）
 * 英文：月日年 + 12 小时制（Jun 3, 2026 8:08 AM）
 * @param {string} isoTime - 'YYYY-MM-DD HH:mm:ss'
 * @param {string} lang - 'zh' | 'en'
 * @returns {string} 格式化后的时间字符串
 */
function formatLocalTime(isoTime, lang) {
    if (!isoTime) return '';
    if (lang === 'zh') return isoTime;

    var parts = String(isoTime).match(/^(\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
    if (!parts) return isoTime;

    var months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    var year = parts[1];
    var month = months[parseInt(parts[2], 10) - 1] || parts[2];
    var day = parseInt(parts[3], 10);
    var hour24 = parseInt(parts[4], 10);
    var min = parts[5];
    var ampm = hour24 >= 12 ? 'PM' : 'AM';
    var hour12 = hour24 % 12 || 12;
    return month + ' ' + day + ', ' + year + ' ' + hour12 + ':' + min + ' ' + ampm;
}

function getCategoryUpdateFrequency(category, explicitFrequency) {
    if (explicitFrequency) return String(explicitFrequency).toLowerCase();
    const monthly = window.APP_CONFIG && Array.isArray(window.APP_CONFIG.monthlyCategories)
        ? window.APP_CONFIG.monthlyCategories
        : [];
    return monthly.includes(category) ? 'monthly' : 'weekly';
}

function getListPublishedDate(books, explicitDate) {
    if (explicitDate) return explicitDate;
    if (!Array.isArray(books)) return '';
    const book = books.find(item => item && item.published_date && item.published_date !== 'Unknown');
    return book ? book.published_date : '';
}

function updateMonthlyListHint(category, books, updateFrequency, listPublishedDate, lang) {
    const hintEl = document.getElementById('monthly-list-hint');
    if (!hintEl) return;

    const frequency = getCategoryUpdateFrequency(category, updateFrequency);
    if (window.APP_CONFIG?.searchQuery || frequency !== 'monthly') {
        hintEl.hidden = true;
        hintEl.textContent = '';
        return;
    }

    const publishedDate = getListPublishedDate(books, listPublishedDate);
    hintEl.textContent = publishedDate
        ? t('monthly_list_with_date', lang, { date: publishedDate })
        : t('monthly_list', lang);
    hintEl.hidden = false;
}

function renderRankChange(book, rank, lang, className) {
    const previous = Number(book.previous_rank ?? book.rank_last_week ?? 0);
    if (previous > 0) {
        const change = previous - rank;
        if (change === 0) {
            const label = lang === 'zh' ? '排名持平' : 'Rank unchanged';
            const text = lang === 'zh' ? '— 持平' : '— Unchanged';
            return `<span class="${className} stable" data-zh="— 持平" data-en="— Unchanged" aria-label="${esc(label)}">${text}</span>`;
        }
        const direction = change > 0 ? 'up' : 'down';
        const abs = Math.abs(change);
        const label = t(change > 0 ? 'card_rank_up_aria' : 'card_rank_down_aria', lang, { n: abs });
        const visible = lang === 'zh'
            ? `${change > 0 ? '↑' : '↓'} ${change > 0 ? '上升' : '下降'} ${abs}`
            : `${change > 0 ? '↑' : '↓'} ${change > 0 ? 'Up' : 'Down'} ${abs}`;
        const dZh = change > 0 ? `↑ 上升 ${abs}` : `↓ 下降 ${abs}`;
        const dEn = change > 0 ? `↑ Up ${abs}` : `↓ Down ${abs}`;
        return `<span class="${className} ${direction}" data-zh="${esc(dZh)}" data-en="${esc(dEn)}" aria-label="${esc(label)}">${visible}</span>`;
    }
    const weeks = Number(book.weeks_on_list) || 0;
    if (book.is_new ?? (previous === 0 && weeks === 1)) {
        const badge = lang === 'zh' ? '+ 新' : '+ NEW';
        return `<span class="${className} new" data-zh="+ 新" data-en="+ NEW" aria-label="${esc(t('card_new_aria', lang))}">${badge}</span>`;
    }
    if (book.is_returning ?? (previous === 0 && weeks > 1)) {
        const label = lang === 'zh' ? '重返榜单' : 'Returning to the list';
        const badge = lang === 'zh' ? '↩ 重返' : '↩ RETURN';
        return `<span class="${className} returning" data-zh="↩ 重返" data-en="↩ RETURN" aria-label="${esc(label)}">${badge}</span>`;
    }
    return '';
}

function renderCoverWeeks(book, lang) {
    const weeks = Number(book.weeks_on_list) || 0;
    if (weeks <= 0) return '';
    const label = t('weeks_on_list', lang);
    const valueLabel = t('card_weeks_suffix', lang, { n: weeks });
    const suffix = valueLabel.replace(String(weeks), '').trim();
    return `<span class="cover-weeks" role="img" aria-label="${esc(label)}: ${weeks}${esc(suffix)}">
                <span class="cover-weeks-value"><strong>${weeks}</strong><span>${esc(suffix)}</span></span>
            </span>`;
}

/**
 * 卡片上的明文 ISBN。
 *
 * 首页卡片必须在页面上直接显示 ISBN —— 这是产品契约，曾被 #248 以"降噪"为由删除，
 * 用户主动问"卡片上 ISBN 怎么没了"才暴露。SSR（templates/index.html）已恢复，
 * 这里补的是**客户端重渲染**这条路：切语言（rerenderCurrentBooks）与切分类
 * （/api/category-books）都会整块重写卡片，模板漏了 ISBN 就会把 SSR 里好好的
 * ISBN 抹掉，curl 静态 HTML 看不出来。
 *
 * 优先级与 templates/index.html 的 `{% if book.isbn13 %}…{% elif book.isbn10 %}`
 * 保持一致，标题属性也用同样的字面量 —— 不走 t()，避免与模板两侧语义分叉。
 *
 * 注意 data-isbn 属性**不能**替代这个 span：那是给 BookI18n 注册用的，
 * 用户在卡片上看不到。
 * @param {object} book - 图书数据（含 isbn13 / isbn10）
 * @returns {string} ISBN span 的 HTML，无 ISBN 时为空串
 */
function renderCardIsbn(book) {
    if (book.isbn13) {
        return `<span class="card-pub-isbn-item isbn" title="ISBN-13: ${esc(book.isbn13)}">${esc(book.isbn13)}</span>`;
    }
    if (book.isbn10) {
        return `<span class="card-pub-isbn-item isbn" title="ISBN-10: ${esc(book.isbn10)}">${esc(book.isbn10)}</span>`;
    }
    return '';
}

function rankingIsbn(...values) {
    for (const value of values) {
        if (typeof value !== 'string') continue;
        const isbn = value.replace(/[\s-]/g, '').toUpperCase();
        if (/^(?:97[89]\d{10}|\d{9}[\dX])$/.test(isbn)) return isbn;
    }
    return '';
}

function rankingDetailUrl(index, category, isbn, sourceId) {
    if (!isbn && !sourceId) return '';
    const urlLang = new URLSearchParams(window.location.search).get('lang');
    const lang = [urlLang, window.__APP_LANG__, currentLanguage].find(value => value === 'zh' || value === 'en');
    const params = new URLSearchParams({ category, lang: lang || 'en', return_to: window.location.pathname + window.location.search });
    if (isbn) params.set('source_isbn', isbn);
    else params.set('source_id', sourceId);
    return `/book/${encodeURIComponent(index)}?${params}`;
}

function updateRankingItemList(books, grid, lang) {
    const script = document.getElementById('ranking-item-list');
    if (!script) return;
    const cards = grid.querySelectorAll('article.card');
    const itemListElement = books.map((book, index) => {
        const item = { '@type': 'Book', name: lang === 'zh' ? (book.title_zh || book.title) : book.title };
        if (book.author) item.author = { '@type': 'Person', name: book.author };
        const isbn = rankingIsbn(book.isbn13, book.isbn10);
        if (isbn) item.isbn = isbn;
        if (book.cover) item.image = book.cover;
        const link = cards[index].querySelector('a.card-link[href]');
        if (link) {
            const url = new URL(link.href);
            url.searchParams.delete('lang');
            url.searchParams.delete('return_to');
            item.url = url.href;
        }
        return { '@type': 'ListItem', position: index + 1, item };
    });
    script.textContent = JSON.stringify({ '@context': 'https://schema.org', '@type': 'ItemList', itemListElement });
}

function updateBooksOnPage(books, category, updateTime, updateFrequency, listPublishedDate) {
    const isZh = currentLanguage === 'zh';
    const defaultCover = window.APP_CONFIG.defaultCover;
    const lang = currentLanguage;  // 显式捕获当前语言，供所有内嵌字符串使用

    const selectEl = document.getElementById('category-select');
    if (selectEl) {
        selectEl.value = category;
    }

    const timeWrap = document.querySelector('.page-subtitle .update-time-wrap');
    const timeEl = document.querySelector('.page-subtitle time');
    if (timeWrap && timeEl) {
        // 时间戳未知时绝不回退到 "刚刚"：只保留隐藏的 time 元素，
        // 后续分类更新拿到真实时间戳后再显示；再次缺失则重新隐藏。
        if (updateTime) {
            timeEl.setAttribute('datetime', updateTime);
            timeEl.textContent = t('time_updated_at', lang, { time: formatLocalTime(updateTime, lang) });
            timeWrap.hidden = false;
        } else {
            timeEl.removeAttribute('datetime');
            timeEl.textContent = '';
            timeWrap.hidden = true;
        }
    }

    updateMonthlyListHint(category, books, updateFrequency, listPublishedDate, lang);

    const gridEl = document.getElementById('books-grid');
    if (gridEl) {
        gridEl.innerHTML = books.map((book, index) => {
            const rank = Number(book.rank) || index + 1;
            const sourceIndex = book.source_index ?? rank - 1;
            const sourceCategory = book.source_category || category;
            const sourceIsbn = rankingIsbn(book.isbn13, book.isbn10);
            const sourceId = !sourceIsbn && typeof book.id === 'string' ? book.id.trim() : '';
            const detailUrl = rankingDetailUrl(sourceIndex, sourceCategory, sourceIsbn, sourceId);
            const cover = book.cover && book.cover !== defaultCover
                ? book.cover
                : (book._original_cover || defaultCover);
            const title = isZh ? (book.title_zh || book.title) : book.title;
            const desc = isZh
                ? (book.description_zh || book.description_excerpt_zh || '')
                : (book.description || book.description_excerpt || '');
            const noDescription = isZh && book.description ? '暂无中文简介' : t('no_description', lang);
            // 分类标签：优先双语映射表 → book 数据 → 默认
            const catLabel = resolveCategoryLabel(book, category, lang);
            const originalCover = coverToSrc(book._original_cover);
            return `
            <article class="card card-animate"
                     data-isbn="${sourceIsbn}"
                     ${sourceId ? `data-source-id="${esc(sourceId)}"` : ''}
                     data-index="${sourceIndex}"
                     data-category="${esc(sourceCategory)}"
                     ${isZh && (!book.title_zh || (book.description && !book.description_zh)) ? 'data-needs-translation="1"' : ''}
                     aria-label="${esc(title)} - ${esc(t('card_rank_aria', lang, { n: rank }))}">
                <a class="card-link" ${detailUrl ? `href="${esc(detailUrl)}"` : 'role="link" aria-disabled="true"'}>
                <div class="card-image">
                    <div class="cover-frame">
                        <img src="${esc(coverToSrc(cover) || defaultCover)}"
                             alt="${esc(t('card_cover_alt', lang, { title }))}"
                             loading="lazy"
                             width="280"
                             height="240"
                             data-original="${esc(originalCover)}"
                             data-fallback="${defaultCover}">
                        ${renderCoverWeeks(book, lang)}
                    </div>
                    <span class="card-category-tag">${esc(catLabel)}</span>
                    <span class="card-badge ${rank === 1 ? 'gold' : rank === 2 ? 'silver' : rank === 3 ? 'bronze' : 'other'}"
                          aria-label="${esc(t('card_badge_aria', lang, { n: rank }))}">
                        ${rank}
                    </span>
                    ${renderRankChange(book, rank, lang, 'rank-change')}
                    </div>
                    <div class="card-content">
                    <h3 class="card-title" title="${esc(title)}">${esc(title)}</h3>
          ${isZh && book.title_zh && book.title && book.title_zh !== book.title ? `<p class="card-original-title">${esc(book.title)}</p>` : ''}
                    <p class="card-author">${esc(book.author)}</p>
                    ${(book.publisher || book.isbn13 || book.isbn10 || book.weeks_on_list) ? `
                    <p class="card-pub-isbn">
                        ${book.publisher && ['Unknown', 'Unknown Publisher', '未知', '未知出版社'].indexOf(book.publisher) === -1 ? `<span class="card-pub-isbn-item publisher" title="${esc(t('book_publisher', lang))}: ${esc(book.publisher)}">${esc(book.publisher)}</span>` : ''}
                        ${renderCardIsbn(book)}
                        ${book.weeks_on_list ? `<span class="card-pub-isbn-item weeks" title="${esc(t('weeks_on_list', lang))}">${esc(t('card_weeks_suffix', lang, { n: book.weeks_on_list }))}</span>` : ''}
                    </p>` : ''}
                    <p class="card-desc">${esc(desc || noDescription)}</p>
                    ${detailUrl ? '' : `<small>${isZh ? '详情暂不可用' : 'Details unavailable'}</small>`}
                </div>
                </a>
            </article>
        `}).join('');
    }


    if (gridEl) updateRankingItemList(books, gridEl, lang);
    const exportActions = document.querySelector('.home-toolbar');
    if (exportActions) {
        const infoEl = exportActions.querySelector('.export-info');
        if (infoEl) {
            // 共 N 本图书 / {count} books total
            const countText = t('books_count', lang, { count: books.length });
            infoEl.innerHTML = countText.replace(/(\d+)/, '<strong>$1</strong>');
        }
    }
    if (isZh && document.readyState !== 'loading') {
        initOnDemandTranslation();
    }
}

window.addEventListener('popstate', function() {
    // 前进/后退只还原 URL 状态，不再调用 changeCategory —— 它内部会 pushState
    // 再次压入历史条目。整页重载当前 URL（浏览器已切到目标条目的地址）即可还原，
    // 不会新增历史记录。
    window.location.reload();
});


document.addEventListener('DOMContentLoaded', function() {
    const searchInput = document.getElementById('search-input');
    const clearBtn = document.getElementById('search-clear-btn');

    if (searchInput) {
        searchInput.addEventListener('input', function() {
            if (clearBtn) {
                clearBtn.style.display = this.value ? 'flex' : 'none';
            }
            const suggestionsEl = document.getElementById('search-suggestions');
            if (suggestionsEl) {
                suggestionsEl.style.display = 'none';
            }
        });

        if (clearBtn) {
            clearBtn.addEventListener('click', function() {
                searchInput.value = '';
                clearBtn.style.display = 'none';
                searchInput.focus();
                renderSearchSuggestions();
            });
        }

        searchInput.addEventListener('focus', function() {
            setTimeout(() => renderSearchSuggestions(), 100);
        });

        searchInput.addEventListener('keydown', function(e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                if (this.value.trim()) {
                    saveSearchHistory(this.value.trim());
                    applyFilters();
                }
            }
        });
    }

    document.addEventListener('click', function(e) {
        const suggestionsEl = document.getElementById('search-suggestions');
        const searchInput = document.getElementById('search-input');
        if (suggestionsEl && searchInput && !e.target.closest('.search-box')) {
            suggestionsEl.style.display = 'none';
        }
    });

    initOnDemandTranslation();
});

function refreshData() {
    showLoading('刷新中...');
    window.location.href = window.location.pathname + '?refresh=1';
}

function exportBooks(category) {
    showToast('正在导出...', 'info');
    window.location.href = `/api/export/${encodeURIComponent(category)}`;
}

const booksGrid = document.getElementById('books-grid');

function handleCardClick(e) {
    const favBtn = e.target.closest('.btn-favorite');
    if (favBtn) {
        e.stopPropagation();
        const isbn = favBtn.getAttribute('data-isbn');
        if (typeof window.toggleFavorite === 'function') window.toggleFavorite(favBtn, isbn);
        return;
    }
    const shareBtn = e.target.closest('.btn-share');
    if (shareBtn) {
        e.stopPropagation();
        const title = shareBtn.getAttribute('data-title');
        const author = shareBtn.getAttribute('data-author');
        if (typeof shareBook === 'function') shareBook(title, author);
        return;
    }
    // Native links retain their source category and browser keyboard behavior.
    if (e.target.closest('a[href]')) return;
    const card = e.target.closest('.card[data-index], .list-item[data-index]');
    if (!card) return;
    const index = card.getAttribute('data-index');
    const category = card.getAttribute('data-category') || window.currentCategory || window.APP_CONFIG.currentCategory;
    const detailUrl = rankingDetailUrl(index, category, rankingIsbn(card.getAttribute('data-isbn')), card.getAttribute('data-source-id'));
    if (detailUrl) window.location.href = detailUrl;
}

if (booksGrid) booksGrid.addEventListener('click', handleCardClick);

function handleCardKeydown(e) {
    if (e.target.closest('a[href]')) return;
    if (e.key === 'Enter' || e.key === ' ') {
        const card = e.target.closest('.card[data-index], .list-item[data-index]');
        if (card) {
            e.preventDefault();
            card.click();
        }
    }
}

if (booksGrid) booksGrid.addEventListener('keydown', handleCardKeydown);

const categorySelect = document.getElementById('category-select');
if (categorySelect) {
    categorySelect.addEventListener('change', function() {
        changeCategory(this.value);
    });
}

const btnSearch = document.getElementById('btn-search');
const btnClear = document.getElementById('btn-clear');
const btnExportAll = document.getElementById('btn-export-all');
const refreshDataLink = document.getElementById('refresh-data-link');

if (btnSearch) btnSearch.addEventListener('click', () => { if (typeof applyFilters === 'function') applyFilters(); });
if (btnClear) btnClear.addEventListener('click', () => { if (typeof clearFilters === 'function') clearFilters(); });
if (btnExportAll) btnExportAll.addEventListener('click', () => { if (typeof exportBooks === 'function') exportBooks('all'); });
if (refreshDataLink) refreshDataLink.addEventListener('click', () => { if (typeof refreshData === 'function') refreshData(); });

const searchSuggestions = document.getElementById('search-suggestions');
if (searchSuggestions) {
    searchSuggestions.addEventListener('click', function(e) {
        const deleteBtn = e.target.closest('.delete-history');
        if (deleteBtn) {
            e.stopPropagation();
            const query = deleteBtn.getAttribute('data-delete-query');
            if (typeof deleteHistoryItem === 'function') deleteHistoryItem(query);
            return;
        }
        const item = e.target.closest('.suggestion-item[data-search-query]');
        if (item) {
            const query = item.getAttribute('data-search-query');
            if (typeof applySearch === 'function') applySearch(query);
        }
    });
}

window.addEventListener('languagechange', function(e) {
    var lang = e.detail.language;
    currentLanguage = lang;
    const discoveryLink = document.getElementById('home-overlooked-link');
    if (discoveryLink) {
        const url = new URL(discoveryLink.href);
        url.searchParams.set('lang', lang);
        discoveryLink.href = url.href;
    }

    if (typeof applyPageTranslation === 'function') {
        applyPageTranslation(lang);
    }

    // 搜索状态条（empty/partial）走模板上的 data-i18n + data-i18n-params-*，
    // 由 applyPageTranslation 统一按语言重写；无需单独的自定义函数。

    // 切换分类下拉框 option 文本（中英）
    if (typeof updateCategorySelectOptions === 'function') {
        try { updateCategorySelectOptions(lang); } catch(err) { console.warn('updateCategorySelectOptions:', err); }
    }

    // 重渲染图书卡片（grid + list），无需重新请求 API
    if (typeof rerenderCurrentBooks === 'function') {
        try { rerenderCurrentBooks(lang); } catch(err) { console.warn('rerenderCurrentBooks:', err); }
    }

    // BookI18n 兜底（用于更新仍未迁移到 renderBooks 的 DOM 节点）
    if (typeof BookI18n !== 'undefined' && BookI18n.size() > 0) {
        try { BookI18n.applyLanguage(lang); } catch(e) { console.warn('BookI18n error:', e); }
    }
    if (lang === 'zh' && document.readyState !== 'loading') {
        initOnDemandTranslation();
    }
});

/* 按需翻译：中文页对缺中文标题的卡片逐本请求服务端翻译（结果服务端持久化）。
   免费层后台线程不可靠，故由前端在空闲时逐本触发；失败即停，不打扰阅读。 */
function initOnDemandTranslation() {
    if (window.APP_CONFIG && window.APP_CONFIG.searchQuery) return;
    try {
        var lang = document.documentElement.getAttribute('lang') || '';
        var appLang = null;
        try {
            appLang = localStorage.getItem('app_language') || localStorage.getItem('bookrank_language');
        } catch (e) { /* ignore */ }
        if (appLang) {
            if (appLang !== 'zh') return;
        } else if (lang && lang.toLowerCase().indexOf('zh') !== 0) {
            return;
        }

        var cards = Array.prototype.slice.call(
            document.querySelectorAll('article[data-needs-translation="1"][data-isbn]')
        ).slice(0, 15);
        if (onDemandTranslationActive) {
            if (cards.some(function (card) { return !onDemandTranslationCards.has(card); })) {
                onDemandTranslationPending = true;
            }
            return;
        }
        var booksForTranslation = booksData;
        if (!cards.length) {
            hideTranslationProgress();
            return;
        }
        onDemandTranslationActive = true;
        onDemandTranslationPending = false;
        onDemandTranslationCards = new Set(cards);

        var bar = document.getElementById('translation-progress');
        var label = bar ? bar.querySelector('.progress-text') : null;
        var fill = bar ? bar.querySelector('.progress-fill') : null;
        var total = cards.length;
        var done = 0;
        var stopped = false;

        function paint() {
            if (label) label.textContent = '正在翻译... (' + done + '/' + total + ')';
            if (fill) fill.style.width = Math.round((done / total) * 100) + '%';
            if (done >= total && bar) bar.style.display = 'none';
        }

        function next() {
            if (stopped || !cards.length) {
                paint();
                if (stopped && bar) bar.style.display = 'none';
                var runPending = onDemandTranslationPending && !stopped;
                onDemandTranslationActive = false;
                onDemandTranslationPending = false;
                onDemandTranslationCards.clear();
                if (runPending) initOnDemandTranslation();
                return;
            }
            var card = cards.shift();
            if (card.isConnected === false) {
                done += 1;
                paint();
                next();
                return;
            }
            var isbn = (card.getAttribute('data-isbn') || '').replace(/[^0-9Xx]/g, '');
            if (!isbn) {
                done += 1;
                paint();
                next();
                return;
            }
            requestCard(card, isbn, 0);
        }

        function requestCard(card, isbn, attempt) {
            if (card.isConnected === false) {
                done += 1;
                paint();
                next();
                return;
            }
            fetch('/api/translate/book/' + encodeURIComponent(isbn), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            })
                .then(function (resp) {
                    if (resp.status === 503 && attempt === 0) {
                        // A busy model may recover; wait in the browser instead of blocking a server thread.
                        setTimeout(function () { requestCard(card, isbn, 1); }, 20000);
                        return null;
                    }
                    if (!resp.ok) {
                        // 翻译服务不可用（key 未配/限流）：停掉后续请求
                        if (resp.status === 401 || resp.status === 500 || resp.status === 503 || resp.status === 429) stopped = true;
                        throw new Error('http ' + resp.status);
                    }
                    return resp.json();
                })
                .then(function (result) {
                    if (result === null) return;
                    var book = result && result.data && result.data.book;
                    if (book) {
                        applyCardTranslation(card, book);
                        var liveCard = document.querySelector('article[data-isbn="' + isbn + '"]');
                        if (liveCard && liveCard !== card) applyCardTranslation(liveCard, book);
                    }
                    done += 1;
                    paint();
                    next();
                })
                .catch(function () {
                    done += 1;
                    paint();
                    next();
                });
        }

        function applyCardTranslation(card, book) {
            var title = book.title_zh;
            var desc = book.description_zh;
            var bisbn = (card.getAttribute('data-isbn') || '').replace(/[^0-9Xx]/g, '');
            var matchingBook = null;
            var datasets = booksData === booksForTranslation ? [booksData] : [booksForTranslation, booksData];
            datasets.forEach(function (items) {
                if (!bisbn || !Array.isArray(items)) return;
                items.forEach(function (item) {
                    var itemIsbn = String(item.isbn13 || item.isbn10 || '').replace(/[^0-9Xx]/g, '');
                    if (itemIsbn !== bisbn) return;
                    if (title) item.title_zh = title;
                    if (desc) item.description_zh = desc;
                    matchingBook = item;
                });
            });
            if (currentLanguage !== 'zh' || card.isConnected === false) return;
            if (title) {
                var link = card.querySelector('h3.list-item-title a');
                if (link) {
                    link.textContent = title;
                } else {
                    var titleEl = card.querySelector('h3.card-title');
                    if (titleEl) {
                        var originalTitle = matchingBook && matchingBook.title ? matchingBook.title : titleEl.textContent.trim();
                        if (originalTitle && originalTitle !== title && !card.querySelector('.card-original-title') &&
                            typeof titleEl.insertAdjacentElement === 'function' && typeof document.createElement === 'function') {
                            var originalEl = document.createElement('p');
                            originalEl.className = 'card-original-title';
                            originalEl.textContent = originalTitle;
                            titleEl.insertAdjacentElement('afterend', originalEl);
                        }
                        titleEl.textContent = title;
                        titleEl.setAttribute('title', title);
                        var ariaLabel = card.getAttribute('aria-label');
                        if (ariaLabel && originalTitle && ariaLabel.includes(originalTitle)) {
                            card.setAttribute('aria-label', ariaLabel.replace(originalTitle, title));
                        }
                        var coverImage = card.querySelector('.card-image img');
                        if (coverImage && originalTitle) {
                            var alt = coverImage.getAttribute('alt');
                            if (alt && alt.includes(originalTitle)) coverImage.setAttribute('alt', alt.replace(originalTitle, title));
                        }
                    }
                }
            }
            if (desc) {
                var descEl = card.querySelector('p.card-desc, p.list-item-desc');
                if (descEl) {
                    // 简介一律整段写入：显示多少行由 CSS 决定（紧凑五列钳 5 行、
                    // 精选三列完整展示）。前端再按字数截断会与 CSS 钳制叠加，
                    // 长简介只剩开头一句 —— 服务端与 CSS 修好后仍从这里复现。
                    descEl.textContent = desc;
                }
            }
            if (matchingBook && matchingBook.title_zh && (!matchingBook.description || matchingBook.description_zh)) {
                card.removeAttribute('data-needs-translation');
            }
            try {
                if (typeof BookI18n !== 'undefined' && BookI18n.updateBatch) {
                    BookI18n.updateBatch([{ isbn: bisbn, language: 'zh', data: { title: title, description: desc } }]);
                }
            } catch (e) { /* ignore */ }
        }

        paint();
        // 延迟启动：先让首屏可交互
        setTimeout(next, 1500);
    } catch (e) {
        /* ignore */
    }
}

function hideTranslationProgress() {
    var b = document.getElementById('translation-progress');
    if (b) b.style.display = 'none';
}
