/* BookRank 移动端交互脚本
   - 卡片点击导航
   - CSRF token 懒加载
   - Toast 通知
   - 30 秒轮询（周报生成）
   - v0.9.78：语言切换、详情页 Tab 切换、Google Books 详情懒加载 */
'use strict';

(function () {
    const SERVER_LANGUAGE = document.documentElement.getAttribute('data-lang') || 'zh';

    // ===== 1. 卡片点击导航 =====
    document.addEventListener('click', function (e) {
        if (e.target.closest('select, input, button')) {
            return;
        }
        const card = e.target.closest('[data-href]');
        if (!card) return;
        const href = card.getAttribute('data-href');
        if (href) window.location.href = href;
    });

    // ===== 2. CSRF token 缓存 =====
    // 服务端令牌是**一次性**的：@csrf_protect 校验通过后会立即删除该令牌记录
    // （app/utils/api_helpers.py:214-222）。因此客户端在每次变更请求后必须清空
    // 缓存，否则同一页面上的第二次变更会因令牌已失效而收到 403。
    // 典型故障：移动端「我的收藏」页删第一个收藏成功，之后的都失败。
    let cachedCsrfToken = null;

    function getCsrfToken(forceRefresh) {
        if (cachedCsrfToken && !forceRefresh) return Promise.resolve(cachedCsrfToken);
        cachedCsrfToken = null;
        return fetch('/api/csrf-token', { cache: 'no-store' })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                cachedCsrfToken = (data && data.data && data.data.csrf_token) || '';
                return cachedCsrfToken;
            })
            .catch(function () { return ''; });
    }

    /**
     * 携带 CSRF 令牌发起请求（变更类请求请使用本方法，而非手动拼接 token）。
     * - 令牌一次性：请求结束后清空缓存，下次自动重新获取。
     * - 容错：若因令牌失效被拒（403 且响应含 csrf），强制刷新令牌重试一次，
     *   用于覆盖并发变更请求共用同一令牌的场景。
     */
    function csrfFetch(url, options) {
        var opts = options || {};
        var method = (opts.method || 'GET').toUpperCase();
        var isMutation = ['POST', 'PUT', 'DELETE', 'PATCH'].indexOf(method) !== -1;

        function withToken(token) {
            var headers = {};
            if (opts.headers) {
                Object.keys(opts.headers).forEach(function (k) { headers[k] = opts.headers[k]; });
            }
            if (token) headers['X-CSRF-Token'] = token;
            return fetch(url, Object.assign({}, opts, { headers: headers }));
        }

        return getCsrfToken().then(withToken).then(function (response) {
            if (!isMutation) return response;
            cachedCsrfToken = null;

            if (response.status === 403) {
                return response.clone().text().then(function (body) {
                    if (body && body.toLowerCase().indexOf('csrf') !== -1) {
                        return getCsrfToken(true).then(withToken).then(function (retried) {
                            cachedCsrfToken = null;
                            return retried;
                        });
                    }
                    return response;
                });
            }
            return response;
        }, function (err) {
            if (isMutation) cachedCsrfToken = null;
            throw err;
        });
    }

    // ===== 3. Toast 通知 =====
    function toast(msg, type) {
        const container = document.getElementById('m-toast-container');
        if (!container) {
            alert(msg);
            return;
        }
        const el = document.createElement('div');
        el.className = 'm-toast' + (type ? ' ' + type : '');
        el.textContent = msg;
        container.appendChild(el);
        setTimeout(function () {
            el.style.opacity = '0';
            el.style.transition = 'opacity 0.3s';
            setTimeout(function () {
                if (el.parentNode) el.parentNode.removeChild(el);
            }, 300);
        }, 2500);
    }

    // ===== 4. 封面兜底（CSP 下内联 onerror 全部失效，改为事件委托） =====
    // 标记属性只作开关：目标地址取自常量，不从页面属性流入 src
    const COVER_FALLBACK = '/static/default-cover.png';

    function applyImageFallback(img) {
        if (img.dataset.coverFallbackApplied === '1') return;
        img.dataset.coverFallbackApplied = '1';
        img.src = COVER_FALLBACK;
    }

    function revealNeutralPlaceholder(img) {
        if (img.dataset.neutralCoverRevealed === '1') return;
        img.dataset.neutralCoverRevealed = '1';
        img.style.display = 'none';
        var ph = img.nextElementSibling;
        if (ph && ph.classList.contains('m-neutral-cover-placeholder')) {
            ph.hidden = false;
        }
    }

    function initImageFallback() {
        // img 的 error 事件不冒泡，只能在捕获阶段监听
        document.addEventListener(
            'error',
            function (e) {
                const el = e.target;
                if (!el || el.tagName !== 'IMG') return;
                if (el.hasAttribute('data-cover-fallback')) {
                    applyImageFallback(el);
                } else if (el.hasAttribute('data-neutral-cover')) {
                    revealNeutralPlaceholder(el);
                }
            },
            true
        );
        // mobile.js 在 body 末尾执行，此前已失败的图片不会再触发 error，需补扫
        document.querySelectorAll('img[data-cover-fallback]').forEach(function (img) {
            if (img.complete && img.naturalWidth === 0) applyImageFallback(img);
        });
        document.querySelectorAll('img[data-neutral-cover]').forEach(function (img) {
            if (img.complete && img.naturalWidth === 0) revealNeutralPlaceholder(img);
        });
        // /cover 冷缓存 302 到占位图时 error 不会触发，交给 cover.js 按 load 重试。
        if (window.BookRankCover && typeof window.BookRankCover.bind === 'function') {
            window.BookRankCover.bind(document);
        }
    }

    // ===== 4b. 周报生成轮询（模板只放 [data-report-poll] 标记） =====
    function initReportPolling() {
        if (!document.querySelector('[data-report-poll]')) return;
        const timer = setInterval(function () {
            fetch('/api/weekly-report/status', { cache: 'no-store' })
                .then(function (r) {
                    return r.json();
                })
                .then(function (d) {
                    if (d && d.has_current_week) {
                        clearInterval(timer);
                        window.location.reload();
                    }
                })
                .catch(function () {
                    /* 状态接口暂不可用，下一轮再试 */
                });
        }, 30000);
    }

    // ===== 4c. 首页搜索入口展开/收起（#66）=====
    function initMobileSearchToggle() {
        const toggle = document.getElementById('m-search-toggle');
        const bar = document.getElementById('m-search-bar');
        if (!toggle || !bar) return;
        toggle.addEventListener('click', function () {
            const expanded = toggle.getAttribute('aria-expanded') === 'true';
            toggle.setAttribute('aria-expanded', expanded ? 'false' : 'true');
            if (expanded) {
                bar.setAttribute('hidden', '');
            } else {
                bar.removeAttribute('hidden');
                const input = document.getElementById('m-search-input');
                if (input) input.focus();
            }
        });
        // 带搜索词进来时保持展开
        const input = document.getElementById('m-search-input');
        if (input && input.value) {
            bar.removeAttribute('hidden');
            toggle.setAttribute('aria-expanded', 'true');
        }
    }

    // ===== 5. v0.9.78 语言切换 =====
    const LANG_STORAGE_KEY = 'bookrank_language';
    const APP_LANG_STORAGE_KEY = 'app_language';

    function getSavedLanguage() {
        try {
            const urlLang = new URL(window.location.href).searchParams.get('lang');
            if (urlLang === 'en' || urlLang === 'zh') return urlLang;
        } catch (e) { /* 忽略 URL 解析失败 */ }
        try {
            const saved = localStorage.getItem(APP_LANG_STORAGE_KEY) || localStorage.getItem(LANG_STORAGE_KEY);
            if (saved === 'en' || saved === 'zh') return saved;
        } catch (e) { /* 忽略 localStorage 不可用 */ }
        return SERVER_LANGUAGE === 'en' ? 'en' : 'zh';
    }

    function setSavedLanguage(lang) {
        try {
            localStorage.setItem(LANG_STORAGE_KEY, lang);
            localStorage.setItem(APP_LANG_STORAGE_KEY, lang);
        } catch (e) { /* 忽略 localStorage 不可用 */ }
    }

    function updateLangMenu(lang) {
        document.querySelectorAll('#m-lang-dropdown button[data-lang]').forEach(function (btn) {
            const isActive = btn.getAttribute('data-lang') === lang;
            btn.classList.toggle('active', isActive);
            btn.setAttribute('aria-current', isActive ? 'true' : 'false');
        });
    }

    function applyLanguage(lang) {
        if (typeof window.BookI18n !== 'undefined' && window.BookI18n.applyLanguage) {
            window.BookI18n.applyLanguage(lang);
        }
        setSavedLanguage(lang);
        updateLangMenu(lang);
        document.documentElement.setAttribute('lang', lang === 'en' ? 'en' : 'zh-CN');
        // 派发事件，供其他组件监听
        try {
            window.dispatchEvent(new CustomEvent('languagechange', { detail: { language: lang } }));
        } catch (e) { /* 旧浏览器忽略 */ }
    }

    function switchLanguage(lang) {
        lang = lang === 'en' ? 'en' : 'zh';
        setSavedLanguage(lang);
        const url = new URL(window.location.href);
        url.searchParams.set('lang', lang);
        const next = url.pathname + url.search + url.hash;
        window.location.href = '/set-language?lang=' + lang + '&next=' + encodeURIComponent(next);
    }

    function initLangSwitcher() {
        // Sync language preference from URL query param before any early returns
        const urlLang = new URL(window.location.href).searchParams.get('lang');
        if (urlLang === 'zh' || urlLang === 'en') {
          try { setSavedLanguage(urlLang); } catch (e) { /* 忽略浏览器偏好写入不可用 */ }
          try {
            document.cookie = `lang=${urlLang};path=/;max-age=31536000;SameSite=Lax`;
          } catch (e) { /* 忽略浏览器偏好写入不可用 */ }
        }
        const globe = document.getElementById('m-lang-globe');
        const dropdown = document.getElementById('m-lang-dropdown');
        if (!globe || !dropdown) return;

        function closeDropdown(returnFocus) {
            dropdown.classList.remove('open');
            globe.setAttribute('aria-expanded', 'false');
            if (returnFocus) globe.focus();
        }

        // 点击地球按钮：切换下拉
        globe.addEventListener('click', function (e) {
            e.stopPropagation();
            const isOpen = dropdown.classList.toggle('open');
            globe.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
        });

        // 键盘支持：Escape 关闭并回焦，ArrowDown/Up 在 trigger 上打开并聚焦首/尾项
        globe.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') {
                closeDropdown(true);
                return;
            }
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                if (!dropdown.classList.contains('open')) {
                    dropdown.classList.add('open');
                    globe.setAttribute('aria-expanded', 'true');
                }
                const items = dropdown.querySelectorAll('button[data-lang]');
                if (items.length) {
                    items[e.key === 'ArrowDown' ? 0 : items.length - 1].focus();
                }
            }
        });

        // 菜单内键盘导航：循环 + Home/End
        dropdown.addEventListener('keydown', function (e) {
            const items = Array.from(dropdown.querySelectorAll('button[data-lang]'));
            if (!items.length) return;
            const idx = items.indexOf(document.activeElement);
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                items[(idx + 1) % items.length].focus();
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                items[(idx - 1 + items.length) % items.length].focus();
            } else if (e.key === 'Home') {
                e.preventDefault();
                items[0].focus();
            } else if (e.key === 'End') {
                e.preventDefault();
                items[items.length - 1].focus();
            } else if (e.key === 'Escape') {
                closeDropdown(true);
            }
        });

        // 焦点移出 trigger/menu 时自动关闭（非 Escape 场景不抢回焦点）
        document.addEventListener('focusin', function (e) {
            if (!dropdown.classList.contains('open')) return;
            if (!dropdown.contains(e.target) && e.target !== globe) {
                closeDropdown(false);
            }
        });

        // 点击下拉项：切换语言
        dropdown.querySelectorAll('button[data-lang]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                const lang = btn.getAttribute('data-lang') || 'zh';
                switchLanguage(lang);
                closeDropdown(false);
            });
        });

        // 点击页面其他位置：关闭下拉
        document.addEventListener('click', function (e) {
            if (!dropdown.contains(e.target) && e.target !== globe) {
                closeDropdown(false);
            }
        });

        // 初始化：读取已保存语言
        const saved = getSavedLanguage();
        applyLanguage(saved);
    }

    // ===== 6. v0.9.78 详情页 Tab 切换 =====
    function switchDetailTab(tabName) {
        const wrapper = document.querySelector('.m-detail-tabs-wrapper');
        if (!wrapper) return;
        wrapper.querySelectorAll('.m-tab-btn').forEach(function (btn) {
            const isActive = btn.getAttribute('data-tab') === tabName;
            btn.classList.toggle('active', isActive);
            btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
            btn.tabIndex = isActive ? 0 : -1;
        });
        wrapper.querySelectorAll('.m-tab-panel').forEach(function (panel) {
            const isActive = panel.getAttribute('data-panel') === tabName;
            panel.classList.toggle('active', isActive);
            panel.hidden = !isActive;
        });
    }

    function initDetailTabs() {
        const wrapper = document.querySelector('.m-detail-tabs-wrapper');
        if (!wrapper) return;
        const tabs = Array.from(wrapper.querySelectorAll('.m-tab-btn'));
        const list = wrapper.querySelector('.m-detail-tabs');
        list.addEventListener('focusout', function (event) {
            if (!list.contains(event.relatedTarget)) {
                tabs.forEach(tab => { tab.tabIndex = tab.getAttribute('aria-selected') === 'true' ? 0 : -1; });
            }
        });
        tabs.forEach(function (btn, index) {
            btn.addEventListener('keydown', function (event) {
                let next;
                switch (event.key) {
                    case 'ArrowLeft': next = (index + tabs.length - 1) % tabs.length; break;
                    case 'ArrowRight': next = (index + 1) % tabs.length; break;
                    case 'Home': next = 0; break;
                    case 'End': next = tabs.length - 1; break;
                    default: return;
                }
                event.preventDefault();
                tabs.forEach((tab, i) => { tab.tabIndex = i === next ? 0 : -1; });
                tabs[next].focus();
            });
            btn.addEventListener('click', function () {
                const tabName = btn.getAttribute('data-tab');
                if (!tabName) return;
                switchDetailTab(tabName);
                // 切到"详细信息"时懒加载 Google Books 详细数据
                if (tabName === 'details') {
                    fetchBookDetails(wrapper);
                }
            });
        });
    }

    // ===== 7. v0.9.78 懒加载 Google Books 详细介绍 =====
    function fetchBookDetails(wrapper) {
        if (!wrapper || wrapper.dataset.loaded === '1') return;
        const isbn = wrapper.getAttribute('data-isbn') || '';
        const bookIndex = wrapper.getAttribute('data-book-index');
        const category = wrapper.getAttribute('data-category') || '';
        if (!isbn || bookIndex === null || bookIndex === '') return;

        wrapper.dataset.loaded = '1';
        const extraEl = wrapper.querySelector('[data-panel="details"] .m-tab-panel-extra');
        if (!extraEl) return;

        const params = new URLSearchParams({
            book_index: bookIndex,
            isbn: isbn,
            category: category,
        });

        fetch('/api/book-details?' + params.toString(), {
            headers: { 'X-Requested-With': 'XMLHttpRequest' }
        })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data || !data.data) return;
                const details = (data.data.details || '').trim();
                // 占位串镜像：JS 无法 import Python，这里是
                // app/utils/api_helpers.py 的 PLACEHOLDER_TEXTS 的逐字副本。
                // 两边必须一致 —— tests/test_placeholder_single_source.py 会断言相等，漂移即红。
                const PLACEHOLDERS = [
                    'No summary available.',
                    'No summary available',
                    'No detailed description available.',
                    'No description available.',
                    '暂无简介',
                    '暂无详细介绍',
                    '暂无详细描述',
                    'Unknown',
                    'N/A',
                    'None',
                    'Flatiron TBD title to be revealed. author to be revealed TBD.'
                ];
                if (!details || PLACEHOLDERS.indexOf(details) !== -1) return;
                // 渲染到 .m-tab-panel-extra
                extraEl.innerHTML = '';
                const heading = document.createElement('h3');
                heading.style.cssText = 'font-size:14px;font-weight:600;margin:0 0 8px 0;color:var(--color-text-secondary);';
                heading.textContent = 'Google Books 详细介绍';
                extraEl.appendChild(heading);
                details.split('\n').forEach(function (para) {
                    const p = para.trim();
                    if (!p) return;
                    const node = document.createElement('p');
                    node.textContent = p;
                    extraEl.appendChild(node);
                });
            })
            .catch(function () { /* 静默失败，详情区已有元信息列表 */ });
    }

    // ===== 4d. 分享（文案由模板以 data 属性传入：babel.cfg 不提取 JS） =====
    function initShareButtons() {
        document.addEventListener('click', function (e) {
            const btn = e.target.closest ? e.target.closest('[data-share-url]') : null;
            if (!btn) return;
            e.preventDefault();
            const url = btn.getAttribute('data-share-url');
            const title = btn.getAttribute('data-share-title') || document.title;

            function copyLink() {
                const promptText = btn.getAttribute('data-share-prompt') || '';
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard
                        .writeText(url)
                        .then(function () {
                            toast(btn.getAttribute('data-share-copied') || '');
                        })
                        .catch(function () {
                            window.prompt(promptText, url);
                        });
                } else {
                    window.prompt(promptText, url);
                }
            }

            if (navigator.share) {
                navigator.share({ title: title, url: url }).catch(copyLink);
            } else {
                copyLink();
            }
        });
    }

    // ===== 4e. 取消收藏（模板只放 .m-fav-remove[data-isbn] 标记，内联脚本会被 CSP 屏蔽） =====
    function normalizeIsbn(isbn) {
        if (!isbn || typeof isbn !== 'string') return '';
        var cleaned = isbn.replace(/[\s-]/g, '').toUpperCase();
        if (/^(978|979)\d{10}$/.test(cleaned) || /^\d{9}[\dX]$/.test(cleaned)) {
            return cleaned;
        }
        return '';
    }

    function getMobileLang() {
        var lang = document.documentElement.getAttribute('data-lang');
        if (!lang && typeof SERVER_LANGUAGE !== 'undefined' && SERVER_LANGUAGE) {
            lang = SERVER_LANGUAGE;
        }
        return lang || 'zh';
    }

    function isZhNow() {
        return getMobileLang().indexOf('zh') === 0;
    }

    function favoriteLabels() {
        var zh = isZhNow();
        return {
            add: zh ? '收藏' : 'Favorite',
            remove: zh ? '已收藏' : 'Favorited',
            addedToast: zh ? '已添加到收藏' : 'Added to favorites',
            removedToast: zh ? '已从收藏移除' : 'Removed from favorites',
            errorToast: zh ? '操作失败，请重试' : 'Operation failed, please retry',
            invalidTitle: zh ? 'ISBN无效或缺失，无法收藏' : 'Invalid or missing ISBN; cannot favorite'
        };
    }

    var pendingIsbns = new Set();
    var touchedButtons = new WeakSet();
    var initialGetStarted = false;

    function sameIsbnPeers(normalizedIsbn) {
        var peers = [];
        var allBtns = document.querySelectorAll('.m-favorite-btn[data-isbn]');
        for (var i = 0; i < allBtns.length; i++) {
            var b = allBtns[i];
            if (normalizeIsbn(b.getAttribute('data-isbn')) === normalizedIsbn) {
                peers.push(b);
            }
        }
        return peers;
    }

    function updateButtonState(btn, isFavorited) {
        btn.setAttribute('aria-pressed', String(isFavorited));
        var labels = favoriteLabels();
        var text = isFavorited ? labels.remove : labels.add;
        btn.title = text;
        btn.setAttribute('aria-label', text);
        var svg = btn.querySelector('svg');
        if (svg) {
            var path = svg.querySelector('path');
            if (path) {
                path.setAttribute('fill', isFavorited ? 'currentColor' : 'none');
            }
        }
    }

    function syncAllPeers(normalizedIsbn, isFavorited) {
        var peers = sameIsbnPeers(normalizedIsbn);
        for (var i = 0; i < peers.length; i++) {
            updateButtonState(peers[i], isFavorited);
        }
    }

    function setPeersDisabled(normalizedIsbn, disabled) {
        var peers = sameIsbnPeers(normalizedIsbn);
        for (var i = 0; i < peers.length; i++) {
            peers[i].disabled = disabled;
        }
    }

    function toggleMobileFavorite(btn) {
        var rawIsbn = btn.getAttribute('data-isbn');
        var normalized = normalizeIsbn(rawIsbn);
        if (!normalized) {
            btn.disabled = true;
            var invalidLabels = favoriteLabels();
            btn.title = invalidLabels.invalidTitle;
            btn.setAttribute('aria-label', invalidLabels.invalidTitle);
            return;
        }
        if (pendingIsbns.has(normalized)) return;

        var peers = sameIsbnPeers(normalized);
        for (var p = 0; p < peers.length; p++) {
            touchedButtons.add(peers[p]);
        }

        pendingIsbns.add(normalized);
        for (var d = 0; d < peers.length; d++) {
            peers[d].setAttribute('aria-busy', 'true');
        }
        setPeersDisabled(normalized, true);

        var isFavorited = btn.getAttribute('aria-pressed') === 'true';
        var method = isFavorited ? 'DELETE' : 'POST';
        var url;
        var opts;
        if (isFavorited) {
            url = '/api/favorites/' + encodeURIComponent(normalized);
            opts = { method: method };
        } else {
            url = '/api/favorites';
            opts = {
                method: method,
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ isbn: normalized })
            };
        }

        csrfFetch(url, opts)
            .then(function (r) {
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return r.json();
            })
            .then(function (data) {
                if (!data || data.success !== true) throw new Error('API failure');
                var newState = !isFavorited;
                syncAllPeers(normalized, newState);
                toast(newState ? favoriteLabels().addedToast : favoriteLabels().removedToast, 'success');
            })
            .catch(function () {
                toast(favoriteLabels().errorToast, 'error');
            })
            .finally(function () {
                pendingIsbns.delete(normalized);
                var afterPeers = sameIsbnPeers(normalized);
                for (var f = 0; f < afterPeers.length; f++) {
                    afterPeers[f].removeAttribute('aria-busy');
                }
                setPeersDisabled(normalized, false);
            });
    }

    function initMobileFavorites() {
        var buttons = document.querySelectorAll('.m-favorite-btn[data-isbn]');
        if (!buttons.length) return;

        for (var i = 0; i < buttons.length; i++) {
            var btn = buttons[i];
            var rawIsbn = btn.getAttribute('data-isbn');
            var normalized = normalizeIsbn(rawIsbn);
            if (!normalized) {
                btn.disabled = true;
                var labels = favoriteLabels();
                btn.title = labels.invalidTitle;
                btn.setAttribute('aria-label', labels.invalidTitle);
                continue;
            }
            btn.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                toggleMobileFavorite(this);
            });
        }

        if (initialGetStarted) return;
        initialGetStarted = true;

        fetch('/api/favorites')
            .then(function (r) {
                if (!r.ok) throw new Error('GET failed');
                return r.json();
            })
            .then(function (data) {
                if (!data || data.success !== true) return;
                var payload = data.data || {};
                var favs = Array.isArray(payload.favorites) ? payload.favorites : [];
                var favIsbns = new Set();
                for (var j = 0; j < favs.length; j++) {
                    var f = favs[j];
                    if (f && f.isbn) {
                        var norm = normalizeIsbn(String(f.isbn));
                        if (norm) favIsbns.add(norm);
                    }
                }
                for (var k = 0; k < buttons.length; k++) {
                    var b = buttons[k];
                    if (touchedButtons.has(b)) continue;
                    var norm2 = normalizeIsbn(b.getAttribute('data-isbn'));
                    if (norm2 && favIsbns.has(norm2)) {
                        updateButtonState(b, true);
                    }
                }
            })
            .catch(function () { /* GET失败保持默认未收藏状态 */ });
    }

    function initFavoriteRemove() {
        document.addEventListener('click', function (e) {
            var btn = e.target.closest ? e.target.closest('.m-fav-remove') : null;
            if (!btn) return;
            e.preventDefault();
            e.stopPropagation();
            var isbn = btn.getAttribute('data-isbn');
            if (!isbn) return;
            var normalized = normalizeIsbn(isbn);
            if (!normalized) return;
            if (pendingIsbns.has(normalized)) return;
            pendingIsbns.add(normalized);
            btn.setAttribute('aria-busy', 'true');
            btn.disabled = true;

            csrfFetch('/api/favorites/' + encodeURIComponent(normalized), { method: 'DELETE' })
                .then(function (r) {
                    if (!r.ok) throw new Error('HTTP ' + r.status);
                    return r.json();
                })
                .then(function (data) {
                    if (!data || !data.success) throw new Error('API failure');
                    var card = btn.closest('.m-book-card');
                    if (card) card.remove();
                    var remaining = document.querySelectorAll('#m-favorites .m-book-card').length;
                    var emptyEl = document.getElementById('m-favorites-empty');
                    if (emptyEl) emptyEl.hidden = (remaining !== 0);
                    var countEl = document.querySelector('#m-favorites .m-section-count');
                    if (countEl) countEl.textContent = '(' + remaining + ')';
                    var statEl = document.querySelector('.m-profile-stat');
                    if (statEl) {
                        statEl.textContent = isZhNow()
                            ? '已收藏 ' + remaining + ' 本'
                            : 'Saved ' + remaining + ' books';
                    }
                    toast(favoriteLabels().removedToast, 'success');
                })
                .catch(function () {
                    toast(favoriteLabels().errorToast, 'error');
                })
                .finally(function () {
                    pendingIsbns.delete(normalized);
                    btn.removeAttribute('aria-busy');
                    btn.disabled = false;
                });
        });
    }    // ===== 暴露 API =====
    window.MobileApp = {
        getCsrfToken: getCsrfToken,
        csrfFetch: csrfFetch,
        toast: toast,
        toggleFavorite: toggleMobileFavorite,
        getSessionId: function () {
            const m = document.cookie.match(/(?:^|; )session_id=([^;]*)/);
            return m ? m[1] : 'anonymous';
        },
        // v0.9.78 新增
        applyLanguage: applyLanguage,
        switchLanguage: switchLanguage,
        switchDetailTab: switchDetailTab,
        fetchBookDetails: fetchBookDetails,
    };

    // ===== 主题切换（与桌面端共用 localStorage key 'theme'） =====
    function getStoredTheme() {
        try {
            var stored = localStorage.getItem('theme');
            return (stored === 'light' || stored === 'dark') ? stored : null;
        } catch (e) {
            return null;
        }
    }

    function systemPrefersDark() {
        return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
    }

    function resolveTheme() {
        var stored = getStoredTheme();
        if (stored) return stored;
        return systemPrefersDark() ? 'dark' : 'light';
    }

    function applyResolvedTheme() {
        var theme = resolveTheme();
        document.documentElement.setAttribute('data-theme', theme);
        updateThemeToggle(theme);
    }

    function updateThemeLabel() {
        var btn = document.getElementById('m-theme-toggle');
        if (!btn) return;
        var lang = getSavedLanguage();
        btn.setAttribute('aria-label', lang === 'en' ? 'Toggle theme' : '切换主题');
    }

    function updateThemeToggle(theme) {
        var btn = document.getElementById('m-theme-toggle');
        if (!btn) return;
        btn.setAttribute('aria-pressed', theme === 'dark' ? 'true' : 'false');

        var SVG_NS = 'http://www.w3.org/2000/svg';
        function el(tag, attrs) {
            var node = document.createElementNS(SVG_NS, tag);
            for (var key in attrs) {
                if (Object.prototype.hasOwnProperty.call(attrs, key)) {
                    node.setAttribute(key, attrs[key]);
                }
            }
            return node;
        }

        var svgAttrs = {
            'viewBox': '0 0 24 24',
            'fill': 'none',
            'stroke': 'currentColor',
            'stroke-width': '1.8',
            'stroke-linecap': 'round',
            'stroke-linejoin': 'round',
            'aria-hidden': 'true'
        };

        var svg;
        if (theme === 'dark') {
            // Sun icon shown in dark mode: click to switch to light
            svg = el('svg', svgAttrs);
            svg.appendChild(el('circle', {cx: '12', cy: '12', r: '5'}));
            svg.appendChild(el('line', {x1: '12', y1: '1', x2: '12', y2: '3'}));
            svg.appendChild(el('line', {x1: '12', y1: '21', x2: '12', y2: '23'}));
            svg.appendChild(el('line', {x1: '4.22', y1: '4.22', x2: '5.64', y2: '5.64'}));
            svg.appendChild(el('line', {x1: '18.36', y1: '18.36', x2: '19.78', y2: '19.78'}));
            svg.appendChild(el('line', {x1: '1', y1: '12', x2: '3', y2: '12'}));
            svg.appendChild(el('line', {x1: '21', y1: '12', x2: '23', y2: '12'}));
            svg.appendChild(el('line', {x1: '4.22', y1: '19.78', x2: '5.64', y2: '18.36'}));
            svg.appendChild(el('line', {x1: '18.36', y1: '5.64', x2: '19.78', y2: '4.22'}));
        } else {
            // Moon icon shown in light mode: click to switch to dark
            svg = el('svg', svgAttrs);
            svg.appendChild(el('path', {d: 'M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z'}));
        }
        btn.replaceChildren(svg);
    }

    function initMobileTheme() {
        applyResolvedTheme();
        updateThemeLabel();
        window.addEventListener('languagechange', updateThemeLabel);

        var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
        if (mq) {
            var onSystemChange = function () {
                if (!getStoredTheme()) applyResolvedTheme();
            };
            if (typeof mq.addEventListener === 'function') {
                mq.addEventListener('change', onSystemChange);
            } else if (typeof mq.addListener === 'function') {
                mq.addListener(onSystemChange);
            }
        }

        var btn = document.getElementById('m-theme-toggle');
        if (btn) {
            btn.addEventListener('click', function () {
                var current = document.documentElement.getAttribute('data-theme') || resolveTheme();
                var next = current === 'dark' ? 'light' : 'dark';
                document.documentElement.setAttribute('data-theme', next);
                updateThemeToggle(next);
                try {
                    localStorage.setItem('theme', next);
                } catch (e) { /* storage unavailable */ }
            });
        }
    }

    // ===== DOM Ready 初始化 =====
    function ready(fn) {
        if (document.readyState !== 'loading') fn();
        else document.addEventListener('DOMContentLoaded', fn);
    }

    ready(function () {
        initMobileTheme();
        initLangSwitcher();
        initDetailTabs();
        initMobileSearchToggle();
        initImageFallback();
        initReportPolling();
        initShareButtons();
        initFavoriteRemove();
        initMobileFavorites();
    });
})();
