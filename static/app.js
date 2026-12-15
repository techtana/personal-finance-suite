// Personal Finance Suite - shared front-end helpers

// ── Formatting ───────────────────────────────────────────────────────────────
const _money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const _moneyWhole = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 });

function formatCurrency(cents, currencyCode = 'USD') {
    if (currencyCode !== 'USD') return new Intl.NumberFormat('en-US', { style: 'currency', currency: currencyCode }).format(cents / 100);
    return _money.format(cents / 100);
}
// Headline figures (tiles, chart labels): whole dollars read faster than cents.
function fmtWhole(cents) { return _moneyWhole.format(Math.round((cents || 0) / 100)); }

function formatDate(dateObj) {
    if (typeof dateObj === 'string') return dateObj;
    return dateObj.toISOString().split('T')[0];
}

function parseDate(isoString) {
    return new Date(isoString + 'T00:00:00Z');
}

// ── API ──────────────────────────────────────────────────────────────────────
// Every call either returns parsed JSON or throws an Error whose message can be shown as is.
//
// Saving on top of out-of-date data: every answer from the app carries the data revision
// (X-Data-Rev). A change says which revision this page last read for that kind of record
// (X-Base-Rev); if another device changed the same record since, the app refuses with a
// message asking to reload, instead of overwriting their edit.
const CLIENT_ID = ((window.crypto && crypto.randomUUID) ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now()).slice(0, 36);
const _rev = { first: null, by: {} };
function _collection(endpoint) { return endpoint.split('?')[0].split('/')[1] || ''; }
function _noteRev(method, endpoint, response) { _noteRevValue(method, endpoint, response.headers.get('X-Data-Rev')); }
function _noteRevValue(method, endpoint, raw) {
    if (method !== 'GET' || raw === null || raw === undefined || raw === '' || !Number.isFinite(Number(raw))) return;
    if (_rev.first === null) _rev.first = Number(raw);
    _rev.by[_collection(endpoint)] = Number(raw);
}

// ── Answers built into the page ──────────────────────────────────────────────
// The server puts each page's first answers in <script id="boot-data"> (pages/boot.py), so
// loading a page is one request instead of one plus a round of API calls. Each answer is used
// once, for the first GET of exactly that address; anything later goes to the server.
let _boot = null;
function _takeBoot(endpoint) {
    if (_boot === null) {
        const el = document.getElementById('boot-data');
        try { _boot = el ? JSON.parse(el.textContent) : {}; } catch (e) { _boot = {}; }
    }
    const hit = _boot[endpoint];
    if (hit) delete _boot[endpoint];
    return hit;
}
// The device's UTC offset, so the server can build in answers for date ranges starting on
// this device's today (they are left to the API until it knows).
document.cookie = 'tzo=' + new Date().getTimezoneOffset() + '; path=/; max-age=31536000; samesite=lax'
    + (location.protocol === 'https:' ? '; secure' : '');
function apiHeaders(method, endpoint, hasBody) {
    const headers = hasBody ? { 'Content-Type': 'application/json' } : {};
    if (method === 'GET') return headers;
    headers['X-Client-Id'] = CLIENT_ID;
    const base = _rev.by[_collection(endpoint)] ?? _rev.first;
    if (method !== 'POST' && base !== null && base !== undefined) headers['X-Base-Rev'] = String(base);
    return headers;
}

async function _request(method, endpoint, data) {
    if (method === 'GET') {
        const built = _takeBoot(endpoint);
        if (built) { _noteRevValue(method, endpoint, built.rev); return built.body; }
    }
    let response;
    try {
        response = await fetch(`/api${endpoint}`, {
            method,
            headers: apiHeaders(method, endpoint, data !== undefined),
            body: data === undefined ? undefined : JSON.stringify(data),
        });
        _noteRev(method, endpoint, response);
    } catch (e) {
        throw new Error("Can't reach the app. Check that it is running and that this device is connected.");
    }
    if (!response.ok) {
        let message = `The app answered with error ${response.status}.`;
        try { const body = await response.json(); if (body && body.error) message = body.error; } catch (e) { /* not JSON */ }
        throw new Error(message);
    }
    if (response.status === 204) return true;
    return response.json();
}

const API = {
    get: (endpoint) => _request('GET', endpoint),
    post: (endpoint, data) => _request('POST', endpoint, data ?? {}),
    patch: (endpoint, data) => _request('PATCH', endpoint, data ?? {}),
    delete: (endpoint) => _request('DELETE', endpoint),
};

// ── This device ──────────────────────────────────────────────────────────────
// What the device in hand can do by itself. Pages use it, together with the server's
// /capabilities, to leave out controls that can't work here.
const _coarse = !!(window.matchMedia && matchMedia('(pointer: coarse)').matches);
const Device = {
    touch: _coarse,
    // A camera the browser can open straight from a file field: phones and tablets.
    camera: _coarse && !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia),
};

// ── Toasts ───────────────────────────────────────────────────────────────────
// showAlert(message, type, { action: { label, run }, duration })
// Bottom of the screen on phones (above the tab bar), top right on wide screens.
// Errors are announced assertively; everything else politely.
const TOAST_ICONS = {
    success: '<path d="M20 6 9 17l-5-5"/>',
    error: '<circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
    warning: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
};

function _toastRegion(kind) {
    const id = kind === 'error' ? 'toasts-alert' : 'toasts';
    let region = document.getElementById(id);
    if (!region) {
        region = document.createElement('div');
        region.id = id;
        region.className = 'toasts';
        region.setAttribute('role', kind === 'error' ? 'alert' : 'status');
        region.setAttribute('aria-live', kind === 'error' ? 'assertive' : 'polite');
        document.body.appendChild(region);
    }
    return region;
}

function showAlert(message, type = 'info', opts = {}) {
    const kind = TOAST_ICONS[type] ? type : 'info';
    const toast = document.createElement('div');
    toast.className = `toast toast-${kind}`;
    const icon = `<svg class="toast-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${TOAST_ICONS[kind]}</svg>`;
    const text = document.createElement('span');
    text.className = 'toast-text';
    text.textContent = message;
    toast.innerHTML = icon;
    toast.appendChild(text);
    if (opts.action) {
        const btn = document.createElement('button');
        btn.type = 'button'; btn.className = 'toast-action'; btn.textContent = opts.action.label;
        btn.addEventListener('click', () => { opts.action.run(); dismiss(); });
        toast.appendChild(btn);
    }
    const close = document.createElement('button');
    close.type = 'button'; close.className = 'toast-close'; close.setAttribute('aria-label', 'Dismiss');
    close.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>';
    close.addEventListener('click', () => dismiss());
    toast.appendChild(close);
    _toastRegion(kind).appendChild(toast);

    let timer = null;
    const ms = opts.duration ?? (kind === 'error' || kind === 'warning' ? 9000 : 5000);
    const start = () => { timer = setTimeout(dismiss, ms); };
    const stop = () => clearTimeout(timer);
    toast.addEventListener('mouseenter', stop);
    toast.addEventListener('mouseleave', start);
    toast.addEventListener('focusin', stop);
    function dismiss() {
        stop();
        toast.classList.add('toast-leave');
        setTimeout(() => toast.remove(), 180);
    }
    start();
    return dismiss;
}

// ── Dialogs ──────────────────────────────────────────────────────────────────
// x-modal="open" on a role="dialog" element. While `open` is true, keyboard focus moves
// into the dialog (to [data-autofocus], else its first control), Tab and Shift+Tab stay
// inside it, and on close focus goes back to the control that opened it. If that control
// has gone (a menu item in a closed menu), focus goes to the first control near it.
const _FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
const _openDialogs = [];
function _shown(el) { return el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden'; }
function _focusables(root) { return [...root.querySelectorAll(_FOCUSABLE)].filter(el => el.tabIndex >= 0 && _shown(el)); }
function _returnFocus(opener) {
    if (opener && opener.isConnected && _shown(opener)) { opener.focus(); return; }
    for (let n = opener && opener.parentElement; n && n !== document.body; n = n.parentElement) {
        if (!_shown(n)) continue;
        const near = _focusables(n)[0];
        if (near) { near.focus(); return; }
    }
    const main = document.getElementById('main');
    if (main) main.focus();
}
document.addEventListener('keydown', (e) => {
    const dlg = _openDialogs[_openDialogs.length - 1];
    if (!dlg) return;
    // Each dialog closes on an Escape from inside it. If focus is somewhere else, hand the key to the top dialog.
    if (e.key === 'Escape' && !e._forDialog && !dlg.contains(document.activeElement)) {
        e.preventDefault(); e.stopPropagation();
        const esc = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true });
        esc._forDialog = true;
        dlg.dispatchEvent(esc);
        return;
    }
    if (e.key !== 'Tab') return;
    const items = _focusables(dlg);
    if (!items.length) { e.preventDefault(); dlg.focus(); return; }
    const first = items[0], last = items[items.length - 1], at = document.activeElement;
    if (!dlg.contains(at)) { e.preventDefault(); (e.shiftKey ? last : first).focus(); }
    else if (e.shiftKey && (at === first || at === dlg)) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && at === last) { e.preventDefault(); first.focus(); }
}, true);
document.addEventListener('alpine:init', () => {
    Alpine.directive('modal', (el, { expression }, { effect, evaluateLater, cleanup }) => {
        const isOpen = evaluateLater(expression);
        let wasOpen = false, opener = null;
        if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '-1');
        const close = () => {
            const i = _openDialogs.indexOf(el);
            if (i >= 0) _openDialogs.splice(i, 1);
        };
        effect(() => isOpen(value => {
            const open = !!value;
            if (open === wasOpen) return;
            wasOpen = open;
            if (open) {
                opener = document.activeElement;
                _openDialogs.push(el);
                // x-show reveals the dialog a frame later (a timer while the tab is hidden), so wait
                // the same way until it is on screen, then focus inside it.
                const later = fn => (document.visibilityState === 'visible' ? requestAnimationFrame : setTimeout)(fn);
                let tries = 0;
                const focusIn = () => {
                    if (!wasOpen || el.contains(document.activeElement)) return;
                    if (!_shown(el)) { if (++tries < 20) later(focusIn); return; }
                    const pick = [...el.querySelectorAll('[data-autofocus]')].find(_shown) || _focusables(el)[0] || el;
                    pick.focus();
                };
                Alpine.nextTick(() => later(focusIn));
            } else {
                close();
                const back = opener; opener = null;
                if (!el.contains(document.activeElement) && document.activeElement !== document.body) return;
                Alpine.nextTick(() => _returnFocus(back));
            }
        }));
        cleanup(close);
    });
});

// Kept for older callers: a simple confirm dialog.
function showModal(title, content, onConfirm) {
    if (confirm(title + '\n\n' + content)) onConfirm();
}

// ── Charts ───────────────────────────────────────────────────────────────────
// One look for every chart. Colors are the validated categorical slots (blue, orange,
// aqua) in fixed order; ink and grid stay neutral so text never wears a series color.
const CHART = {
    series: ['#2a78d6', '#eb6834', '#1baf7a'],
    ink: '#0f172a', muted: '#64748b', grid: 'rgba(15, 23, 42, .06)', surface: '#ffffff', neutral: '#94a3b8',
};

function chartMoneyTick(v) { return fmtShort(v); }
function chartTooltipMoney(ctx) { return ' ' + ctx.dataset.label + ': ' + formatCurrency(Math.round(ctx.raw * 100)); }

// Vertical guide line under the pointer on line charts.
const crosshairPlugin = {
    id: 'crosshair',
    afterDatasetsDraw(chart) {
        const active = chart.tooltip && chart.tooltip.getActiveElements ? chart.tooltip.getActiveElements() : [];
        if (!active.length || chart.config.type !== 'line') return;
        const x = active[0].element.x, { top, bottom } = chart.chartArea, ctx = chart.ctx;
        ctx.save();
        ctx.strokeStyle = 'rgba(15, 23, 42, .25)'; ctx.lineWidth = 1; ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke();
        ctx.restore();
    },
};

document.addEventListener('DOMContentLoaded', () => {
    if (!window.Chart) return;
    const d = Chart.defaults;
    d.font.family = getComputedStyle(document.body).fontFamily;
    d.font.size = 12;
    d.color = CHART.muted;
    d.borderColor = CHART.grid;
    d.maintainAspectRatio = false;          // every chart sits in a .chart-box that sets its height
    d.interaction.mode = 'index';
    d.interaction.intersect = false;
    d.plugins.legend.position = 'bottom';
    d.plugins.legend.labels.boxWidth = 10;
    d.plugins.legend.labels.boxHeight = 10;
    d.plugins.legend.labels.usePointStyle = true;
    d.plugins.legend.labels.padding = 14;
    d.plugins.tooltip.backgroundColor = CHART.ink;
    d.plugins.tooltip.padding = 10;
    d.plugins.tooltip.cornerRadius = 8;
    d.plugins.tooltip.boxPadding = 4;
    d.elements.line.borderWidth = 2;
    d.elements.line.tension = 0.25;
    d.elements.point.radius = 0;
    d.elements.point.hoverRadius = 5;
    d.elements.point.hitRadius = 12;
    d.elements.bar.borderRadius = 4;
    Chart.register(crosshairPlugin);
});

window.formatCurrency = formatCurrency;
window.fmtWhole = fmtWhole;
window.formatDate = formatDate;
window.parseDate = parseDate;
window.API = API;
window.apiHeaders = apiHeaders;
window.Device = Device;
window.showModal = showModal;
window.showAlert = showAlert;
window.CHART = CHART;
window.chartMoneyTick = chartMoneyTick;
window.chartTooltipMoney = chartTooltipMoney;
