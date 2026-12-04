/* app.js — базовая логика каркаса. Подключается один раз в конце body;
   переживает htmx-навигацию (свапается только #main-content). */

// Включаем transition только после первого рендера — убираем FOUC
requestAnimationFrame(function () {
  requestAnimationFrame(function () {
    document.body.classList.add('transition-colors', 'duration-300');
  });
});

function toggleTheme() {
  var root = document.documentElement;
  // Гасим все переходы на время смены темы — иначе тяжёлые blur/градиентные
  // слои hero кроссфейдят 0.5с и подтормаживают. Тема применяется мгновенно.
  root.classList.add('theme-anim-off');
  var d = root.classList.toggle('dark');
  var theme = d ? 'dark' : 'light';
  localStorage.setItem('theme', theme);
  root.style.colorScheme = theme;
  window.dispatchEvent(new CustomEvent('site-theme-change', { detail: { theme: theme } }));
  // Возвращаем плавные переходы после того, как новая тема отрисовалась.
  requestAnimationFrame(function () {
    requestAnimationFrame(function () {
      root.classList.remove('theme-anim-off');
    });
  });
}

// ── Плавающая шапка: прячем при скролле вниз, показываем при скролле вверх ──
(function () {
  var nav = document.getElementById('app-nav');
  if (!nav) return;
  var root = document.documentElement;
  var pill = nav.querySelector('nav') || nav;
  var lastY = window.scrollY || 0;
  var hidden = false, ticking = false;
  var shownOffset = 'calc(3.5rem + env(safe-area-inset-top))';
  var hiddenOffset = 'calc(0.5rem + env(safe-area-inset-top))';
  function recalc() {
    if (hidden) return;
    var b = pill.getBoundingClientRect().bottom;
    if (b > 0) {
      shownOffset = Math.round(b + 10) + 'px';
      root.style.setProperty('--app-header-offset', shownOffset);
    }
  }
  function setHidden(v) {
    if (v === hidden) return;
    hidden = v;
    nav.classList.toggle('app-nav-hidden', v);
    root.style.setProperty('--app-header-offset', v ? hiddenOffset : shownOffset);
  }
  function onScroll() {
    var y = window.scrollY || 0;
    if (y < 90) setHidden(false);
    else if (y > lastY + 8) setHidden(true);
    else if (y < lastY - 8) setHidden(false);
    lastY = y;
    ticking = false;
  }
  window.addEventListener('scroll', function () {
    if (!ticking) { ticking = true; requestAnimationFrame(onScroll); }
  }, { passive: true });
  window.addEventListener('resize', recalc, { passive: true });
  window.addEventListener('orientationchange', function () { setTimeout(recalc, 200); });
  document.addEventListener('htmx:afterSettle', function () {
    lastY = 0;
    setHidden(false);
  });
  recalc();
  window.addEventListener('load', recalc);
})();

// ── Выход из аккаунта (подтверждение) ─────────────────────────────────────────
function openLogoutConfirm() {
  var m = document.getElementById('logoutConfirmModal');
  if (m) { m.classList.remove('hidden'); document.body.style.overflow = 'hidden'; }
}
function closeLogoutConfirm() {
  var m = document.getElementById('logoutConfirmModal');
  if (m) { m.classList.add('hidden'); document.body.style.overflow = ''; }
}
document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape') {
    var m = document.getElementById('logoutConfirmModal');
    if (m && !m.classList.contains('hidden')) closeLogoutConfirm();
  }
});

// ── Toast ────────────────────────────────────────────────────────────────────
function showToast(msg, icon) {
  var c = document.getElementById('toast-container');
  if (!c) return;

  var text = String(msg == null ? '' : msg);
  var glyph = icon || '✓';
  var key = glyph + '|' + text;
  var existing = Array.prototype.find.call(c.querySelectorAll('.toast'), function (el) {
    return el.dataset.toastKey === key;
  });

  // Повтор того же действия не создаёт новую плашку: обновляем таймер и даём
  // короткий tactile-bump, чтобы пользователь видел, что нажатие принято.
  if (existing) {
    clearTimeout(existing._hideTimer);
    clearTimeout(existing._removeTimer);
    existing.classList.remove('toast-bump');
    void existing.offsetWidth;
    existing.classList.add('toast-bump', 'show');
    existing._hideTimer = setTimeout(function () { hideToast(existing); }, toastDuration(text));
    return existing;
  }

  // Даже разные события не должны превращать экран в бесконечный стек.
  var current = c.querySelectorAll('.toast');
  if (current.length >= 3) hideToast(current[0], true);

  var t = document.createElement('div');
  t.className = 'toast';
  if (glyph === '⚠️') t.classList.add('toast-warning');
  else if (glyph === '✕' || glyph === '❌') t.classList.add('toast-error');
  else t.classList.add('toast-success');
  t.dataset.toastKey = key;
  t.setAttribute('role', 'status');
  t.setAttribute('aria-live', 'polite');

  var ic = document.createElement('span');
  ic.className = 'toast-icon';
  ic.textContent = glyph;
  var tx = document.createElement('span');
  tx.className = 'toast-text';
  tx.textContent = text;
  t.appendChild(ic);
  t.appendChild(tx);
  c.appendChild(t);

  requestAnimationFrame(function () {
    requestAnimationFrame(function () { t.classList.add('show'); });
  });
  t._hideTimer = setTimeout(function () { hideToast(t); }, toastDuration(text));
  return t;
}

function toastDuration(text) {
  return Math.min(6500, Math.max(2400, 1900 + String(text || '').length * 24));
}

function hideToast(t, immediate) {
  if (!t || !t.parentNode) return;
  clearTimeout(t._hideTimer);
  clearTimeout(t._removeTimer);
  t.classList.remove('show');
  if (immediate) {
    t.parentNode.removeChild(t);
    return;
  }
  t._removeTimer = setTimeout(function () {
    if (t.parentNode) t.parentNode.removeChild(t);
  }, 260);
}

// ── Последний email для страницы входа (OTP, Google, Яндекс — из кабинета) ───
var AUTH_EMAIL_STORAGE_KEY = 'website_last_email';

function isValidAuthEmail(v) {
  return /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(v || '');
}

function saveAuthEmail(email) {
  var v = (email || '').trim().toLowerCase();
  if (!isValidAuthEmail(v)) return;
  try { localStorage.setItem(AUTH_EMAIL_STORAGE_KEY, v); } catch (e) {}
}

function getAuthEmail() {
  try {
    var v = (localStorage.getItem(AUTH_EMAIL_STORAGE_KEY) || '').trim().toLowerCase();
    return isValidAuthEmail(v) ? v : '';
  } catch (e) { return ''; }
}

function initAuthEmailHint() {
  var otpEmail = document.querySelector('#otp-form input[name="email"]');
  if (otpEmail && otpEmail.value) saveAuthEmail(otpEmail.value);

  var form = document.getElementById('auth-email-form');
  if (!form || form._emailHintInited) return;
  form._emailHintInited = true;

  var input = document.getElementById('auth-email-input');
  var hint = document.getElementById('last-email-hint');
  var btn = document.getElementById('last-email-btn');
  if (!input) return;

  form.addEventListener('submit', function () {
    saveAuthEmail(input.value);
  });

  if (!hint || !btn) return;

  var last = getAuthEmail();
  if (!last) {
    hint.classList.add('hidden');
    return;
  }

  btn.textContent = last;
  hint.classList.remove('hidden');
  btn.addEventListener('click', function () {
    input.value = last;
    input.focus();
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(last).then(function () {
        showToast('Email скопирован');
      }).catch(function () {
        showToast('Email подставлен');
      });
    } else {
      showToast('Email подставлен');
    }
  });
}

var FULL_CABINET_TG_KEY = 'website_full_cabinet_tg_id';

function saveFullCabinetTgId(tgId) {
  var v = String(tgId == null ? '' : tgId).trim();
  if (!/^\d+$/.test(v)) return;
  try { localStorage.setItem(FULL_CABINET_TG_KEY, v); } catch (e) {}
}

function hadFullCabinetFor(tgId) {
  try {
    return localStorage.getItem(FULL_CABINET_TG_KEY) === String(tgId);
  } catch (e) { return false; }
}

// ── OTP (шаг кода на /auth) ───────────────────────────────────────────────────
function initOtpForm() {
  var form = document.getElementById('otp-form');
  if (!form || form._otpInited) return;

  var entry = document.getElementById('otp-entry');
  var hidden = document.getElementById('otp-hidden');
  var submitBtn = document.getElementById('otp-submit');
  var cells = form.querySelectorAll('.otp-cell');
  var chars = form.querySelectorAll('.otp-char');
  if (!entry || !hidden || cells.length !== 6 || chars.length !== 6) return;

  form._otpInited = true;

  function normalize(raw) {
    return String(raw == null ? '' : raw).replace(/\D/g, '').slice(0, 6);
  }

  function updateActive(val) {
    var idx = Math.min(val.length, 5);
    var focused = document.activeElement === entry;
    cells.forEach(function (cell, i) {
      cell.classList.toggle('otp-cell-active', focused && i === idx);
    });
  }

  function render(raw) {
    var val = normalize(raw);
    if (entry.value !== val) entry.value = val;
    chars.forEach(function (el, i) { el.textContent = val[i] || ''; });
    hidden.value = val;
    if (submitBtn) submitBtn.disabled = val.length < 6;
    updateActive(val);
  }

  entry.addEventListener('input', function () { render(entry.value); });
  entry.addEventListener('focus', function () { updateActive(normalize(entry.value)); });
  entry.addEventListener('blur', function () {
    cells.forEach(function (cell) { cell.classList.remove('otp-cell-active'); });
  });
  entry.addEventListener('paste', function (e) {
    e.preventDefault();
    var text = (e.clipboardData || window.clipboardData).getData('text');
    render(text);
  });

  var wrap = document.getElementById('otp-wrap');
  if (wrap) {
    wrap.addEventListener('click', function () { entry.focus(); });
  }

  render('');
  try { entry.focus({ preventScroll: true }); } catch (e) { entry.focus(); }
}

function otpSubmit(e) {
  var hidden = document.getElementById('otp-hidden');
  var btn = document.getElementById('otp-submit');
  if (!hidden || normalizeOtp(hidden.value).length < 6) {
    e.preventDefault();
    return;
  }
  if (btn) { btn.disabled = true; btn.textContent = 'Проверяем...'; }
}

function normalizeOtp(raw) {
  return String(raw == null ? '' : raw).replace(/\D/g, '').slice(0, 6);
}

function bootAuthPage() {
  initAuthEmailHint();
  initOtpForm();
}

document.addEventListener('DOMContentLoaded', bootAuthPage);
document.addEventListener('htmx:afterSettle', bootAuthPage);

// ── htmx ─────────────────────────────────────────────────────────────────────
if (window.htmx) {
  htmx.config.scrollBehavior = 'instant';
  htmx.config.scrollIntoViewOnBoost = false;
}

document.addEventListener('htmx:beforeSwap', function () {
  ['qrModal', 'stepModal'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el && !el.classList.contains('hidden')) el.classList.add('hidden');
  });
  document.body.style.overflow = '';
  var bar = document.getElementById('htmx-bar');
  if (bar) bar.style.width = '70%';
});

document.addEventListener('htmx:afterSettle', function () {
  var bar = document.getElementById('htmx-bar');
  if (bar) { bar.style.width = '100%'; setTimeout(function () { bar.style.width = '0'; }, 300); }
});

document.addEventListener('htmx:responseError', function () {
  var bar = document.getElementById('htmx-bar');
  if (bar) bar.style.width = '0';
});

// ── PWA ──────────────────────────────────────────────────────────────────────
if ('serviceWorker' in navigator) {
  window.addEventListener('load', function () { navigator.serviceWorker.register('/sw.js'); });
}

var isStandalone = window.matchMedia('(display-mode: standalone)').matches
  || window.navigator.standalone === true;

var isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);
var isSafari = /safari/i.test(navigator.userAgent) && !/chrome|crios|fxios/i.test(navigator.userAgent);

if (isIOS && isSafari && !isStandalone && !localStorage.getItem('pwa_hint_dismissed')) {
  window.addEventListener('DOMContentLoaded', function () {
    var hint = document.getElementById('ios-install-hint');
    if (hint) setTimeout(function () { hint.classList.remove('translate-y-full', 'opacity-0'); }, 1500);
  });
}

window._deferredPrompt = null;
var _deferredPrompt = null;
window.addEventListener('beforeinstallprompt', function (e) {
  e.preventDefault();
  _deferredPrompt = e;
  window._deferredPrompt = e;
  if (!isStandalone && !localStorage.getItem('pwa_hint_dismissed')) {
    var hint = document.getElementById('android-install-hint');
    if (hint) hint.classList.remove('hidden');
  }
});

function installPWA() {
  if (_deferredPrompt) {
    _deferredPrompt.prompt();
    _deferredPrompt.userChoice.then(function () { _deferredPrompt = null; dismissPWAHint(); });
  }
}

function dismissPWAHint() {
  localStorage.setItem('pwa_hint_dismissed', '1');
  var ios = document.getElementById('ios-install-hint');
  var and = document.getElementById('android-install-hint');
  if (ios) ios.classList.add('translate-y-full', 'opacity-0');
  if (and) and.classList.add('hidden');
}
