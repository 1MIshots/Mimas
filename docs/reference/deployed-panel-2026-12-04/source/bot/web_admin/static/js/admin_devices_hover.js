/**
 * Hover по лимиту устройств в списке клиентов.
 * Пакетный локальный запрос до 15 telegram_id: GET /api/users/devices-preview.
 * В карточке только User-Agent / HWID / модель / ОС.
 */
(function (global) {
  'use strict';

  var popoverEl = null;
  var activeHint = null;
  var hideTimer = null;
  var cache = Object.create(null);
  var inflight = null;

  function previewUrl() {
    return global.__ADMIN_DEVICES_PREVIEW_URL || '';
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null && text !== '') n.textContent = text;
    return n;
  }

  function collectIds() {
    var ids = [];
    var seen = Object.create(null);
    document.querySelectorAll('.admin-devices-hint[data-user-id]').forEach(function (node) {
      var id = String(node.getAttribute('data-user-id') || '').trim();
      if (!id || seen[id]) return;
      seen[id] = 1;
      ids.push(id);
    });
    return ids.slice(0, 15);
  }

  function ensurePopover() {
    if (popoverEl) return popoverEl;
    popoverEl = el('div', 'admin-info-popover admin-devices-popover');
    popoverEl.setAttribute('role', 'tooltip');
    popoverEl.hidden = true;
    document.body.appendChild(popoverEl);
    popoverEl.addEventListener('mouseenter', cancelHide);
    popoverEl.addEventListener('mouseleave', scheduleHide);
    return popoverEl;
  }

  function positionPopover(anchor) {
    var pop = ensurePopover();
    var rect = anchor.getBoundingClientRect();
    var gap = 8;
    var pad = 12;
    pop.style.left = '';
    pop.style.right = '';
    pop.style.top = '';

    var popW = pop.offsetWidth || Math.min(380, window.innerWidth - 24);
    var left = rect.left + rect.width / 2 - popW / 2;
    left = Math.max(pad, Math.min(left, window.innerWidth - popW - pad));
    pop.style.left = left + 'px';

    var below = rect.bottom + gap;
    var popH = pop.offsetHeight;
    if (below + popH > window.innerHeight - pad && rect.top - gap - popH > pad) {
      pop.style.top = Math.max(pad, rect.top - gap - popH) + 'px';
    } else {
      pop.style.top = below + 'px';
    }
  }

  function raisePopover(anchor) {
    var zBase = 100100;
    var node = anchor && anchor.parentElement;
    while (node && node !== document.body) {
      var z = parseInt(window.getComputedStyle(node).zIndex, 10);
      if (!isNaN(z) && z >= zBase) zBase = z + 2;
      node = node.parentElement;
    }
    ensurePopover().style.zIndex = String(zBase);
  }

  function setPopoverContent(frag) {
    var pop = ensurePopover();
    pop.innerHTML = '';
    pop.appendChild(frag);
    pop.hidden = false;
    requestAnimationFrame(function () {
      pop.classList.add('is-visible');
    });
  }

  function hidePopover() {
    cancelHide();
    activeHint = null;
    if (!popoverEl) return;
    popoverEl.classList.remove('is-visible');
    popoverEl.hidden = true;
  }

  function cancelHide() {
    if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
  }

  function scheduleHide() {
    cancelHide();
    hideTimer = setTimeout(hidePopover, 180);
  }

  function isHintOnScreen(anchor) {
    if (!anchor || !anchor.getClientRects || !anchor.getClientRects().length) return false;
    var r = anchor.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    return r.bottom > 0 && r.top < window.innerHeight && r.right > 0 && r.left < window.innerWidth;
  }

  function onPageScroll(e) {
    if (!activeHint || !popoverEl || popoverEl.hidden) return;
    var t = e && e.target;
    if (t && popoverEl && (t === popoverEl || (t.nodeType === 1 && popoverEl.contains(t)))) return;
    hidePopover();
  }

  function onPageResize() {
    if (!activeHint || !popoverEl || popoverEl.hidden) return;
    if (!isHintOnScreen(activeHint)) {
      hidePopover();
      return;
    }
    positionPopover(activeHint);
  }

  function field(label, value) {
    if (!value) return null;
    var wrap = el('div', 'admin-devices-field');
    wrap.appendChild(el('div', 'admin-devices-lbl', label));
    wrap.appendChild(el('div', 'admin-devices-val', value));
    return wrap;
  }

  function renderDevices(devices) {
    var frag = document.createDocumentFragment();
    var list = Array.isArray(devices) ? devices : [];
    var title = el('div', 'admin-info-popover-title', list.length
      ? ('Устройства · ' + list.length)
      : 'Устройства');
    frag.appendChild(title);
    var body = el('div', 'admin-info-popover-body');
    if (!list.length) {
      body.appendChild(el('p', 'admin-ip-muted', 'Нет устройств с HWID'));
      frag.appendChild(body);
      return frag;
    }
    list.forEach(function (d, idx) {
      var card = el('div', 'admin-devices-item');
      if (list.length > 1) {
        card.appendChild(el('div', 'admin-devices-num', 'Устройство ' + (idx + 1)));
      }
      var ua = field('User-Agent', d.user_agent);
      var hwid = field('HWID', d.hwid);
      var model = field('Модель', d.model);
      var os = field('ОС', d.os);
      if (ua) card.appendChild(ua);
      if (hwid) card.appendChild(hwid);
      if (model) card.appendChild(model);
      if (os) card.appendChild(os);
      if (!ua && !hwid && !model && !os) {
        card.appendChild(el('p', 'admin-ip-muted', 'Пустая запись'));
      }
      body.appendChild(card);
    });
    frag.appendChild(body);
    return frag;
  }

  function showFor(hint) {
    var id = String(hint.getAttribute('data-user-id') || '').trim();
    if (!id) return;
    activeHint = hint;
    cancelHide();
    var pop = ensurePopover();
    raisePopover(hint);
    if (cache[id] === false) {
      hidePopover();
      return;
    }
    if (Array.isArray(cache[id])) {
      setPopoverContent(renderDevices(cache[id]));
      positionPopover(hint);
      return;
    }
    setPopoverContent(renderDevices(null));
    var body = pop.querySelector('.admin-info-popover-body');
    if (body) {
      body.innerHTML = '';
      body.appendChild(el('p', 'admin-ip-muted', 'Загрузка…'));
    }
    positionPopover(hint);
    prefetch([id]).then(function () {
      if (activeHint !== hint) return;
      if (cache[id] === false || cache[id] == null) {
        hidePopover();
        return;
      }
      setPopoverContent(renderDevices(cache[id]));
      positionPopover(hint);
    });
  }

  function prefetch(ids) {
    var url = previewUrl();
    if (!url || !ids || !ids.length) return Promise.resolve();
    var need = ids.filter(function (id) { return cache[id] == null; });
    if (!need.length) return Promise.resolve();
    var run = function () {
      var still = need.filter(function (id) { return cache[id] == null; });
      if (!still.length) return Promise.resolve();
      inflight = fetch(url + (url.indexOf('?') >= 0 ? '&' : '?') + 'ids=' + encodeURIComponent(still.join(',')), {
        headers: { 'X-Requested-With': 'fetch', 'Accept': 'application/json' },
        credentials: 'same-origin',
      })
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok) {
            still.forEach(function (id) { cache[id] = false; });
            return;
          }
          var users = j.users || {};
          still.forEach(function (id) {
            var pack = users[id] || users[String(id)];
            cache[id] = (pack && pack.devices) ? pack.devices : [];
          });
        })
        .catch(function () {
          still.forEach(function (id) { cache[id] = false; });
        })
        .then(function () { inflight = null; });
      return inflight;
    };
    if (inflight) return inflight.then(run);
    return run();
  }

  function onEnter(e) {
    var hint = e.target.closest('.admin-devices-hint');
    if (!hint) return;
    showFor(hint);
  }

  function onLeave(e) {
    var hint = e.target.closest('.admin-devices-hint');
    if (!hint) return;
    var to = e.relatedTarget;
    if (to && popoverEl && popoverEl.contains(to)) return;
    scheduleHide();
  }

  function init() {
    if (!previewUrl()) return;
    if (!document.querySelector('.admin-devices-hint')) return;
    document.addEventListener('mouseover', onEnter);
    document.addEventListener('mouseout', onLeave);
    window.addEventListener('scroll', onPageScroll, true);
    window.addEventListener('resize', onPageResize);
    prefetch(collectIds());
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  global.AdminDevicesHover = {
    init: init,
    prefetch: prefetch,
    get: function (id) {
      var key = String(id == null ? '' : id);
      return cache[key];
    },
  };
})(typeof window !== 'undefined' ? window : this);
