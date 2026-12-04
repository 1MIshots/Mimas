/**
 * Hover по IP во всей админке.
 * Из «0.0.0.0:1111» берём только адрес, карточку рисуем как admin-info-popover.
 * Данные: GET /api/ipwho (ipwho.is).
 */
(function (global) {
  'use strict';

  var IPV4_RE = /(?<![0-9])(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)(?![0-9])/g;
  var SKIP_CLOSEST = '.admin-ip-hint, .admin-ip-popover, .admin-info-popover, .admin-devices-hint, .admin-devices-popover, .CodeMirror, .cm-editor, .monaco-editor, .ace_editor, [data-admin-ip="off"]';
  var SKIP_TAGS = {
    SCRIPT: 1, STYLE: 1, TEXTAREA: 1, INPUT: 1, SELECT: 1, OPTION: 1,
    NOSCRIPT: 1, SVG: 1, IFRAME: 1, CANVAS: 1, VIDEO: 1, AUDIO: 1, MATH: 1,
  };

  var popoverEl = null;
  var activeHint = null;
  var hideTimer = null;
  var scanTimer = null;
  var cache = Object.create(null);
  var inflight = Object.create(null);
  var oursSet = Object.create(null);

  function lookupUrl() {
    return global.__ADMIN_IPWHO_URL || '';
  }

  function projectIpsUrl() {
    return global.__ADMIN_PROJECT_IPS_URL || '';
  }

  function isOurs(ip) {
    return !!(ip && oursSet[ip]);
  }

  function markHint(span) {
    if (!span || !span.getAttribute) return;
    if (isOurs(span.getAttribute('data-ip'))) span.classList.add('is-ours');
    else span.classList.remove('is-ours');
  }

  function markAllHints() {
    document.querySelectorAll('.admin-ip-hint').forEach(markHint);
  }

  function rememberOurs(data, ip) {
    if (data && data.ours && ip) oursSet[ip] = true;
  }

  function loadProjectIps() {
    var url = projectIpsUrl();
    if (!url) return;
    fetch(url, { headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || !j.ok || !j.ips) return;
        oursSet = Object.create(null);
        for (var i = 0; i < j.ips.length; i++) oursSet[j.ips[i]] = true;
        markAllHints();
      })
      .catch(function () {});
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null && text !== '') n.textContent = text;
    return n;
  }

  function ensurePopover() {
    if (popoverEl) return popoverEl;
    popoverEl = el('div', 'admin-info-popover admin-ip-popover');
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

    var popW = pop.offsetWidth || Math.min(420, window.innerWidth - 24);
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
    pop.classList.add('is-visible');
    if (activeHint) {
      requestAnimationFrame(function () { positionPopover(activeHint); });
    }
  }

  function row(icon, text) {
    var li = el('li');
    if (icon) {
      var ic = el('span', 'admin-ip-ico', icon);
      li.appendChild(ic);
      li.appendChild(document.createTextNode(' '));
    }
    li.appendChild(document.createTextNode(text));
    return li;
  }

  function formatOursSources(sources) {
    var parts = [];
    var seen = Object.create(null);
    (sources || []).forEach(function (s) {
      if (!s) return;
      var kind = s.kind === 'host' ? 'хост' : (s.kind === 'profile' ? 'профиль' : 'нода');
      var name = s.name || s.domain || s.address || '';
      var key = kind + ':' + name;
      if (seen[key]) return;
      seen[key] = 1;
      parts.push(kind + (name ? ' «' + name + '»' : ''));
    });
    return parts.join(' · ');
  }

  function appendIpLine(parent, ip, type, data) {
    var head = el('p', 'admin-ip-mono', ip);
    var t = type || (ip && ip.indexOf(':') >= 0 ? 'IPv6' : (ip ? 'IPv4' : ''));
    if (t) head.appendChild(el('span', 'admin-ip-type', ' · ' + t));
    var ours = (data && data.ours) || isOurs(ip);
    if (ours) head.appendChild(el('span', 'admin-ip-ours', 'Это ваш IP'));
    parent.appendChild(head);
    var srcTxt = formatOursSources(data && data.ours_sources);
    if (srcTxt) parent.appendChild(el('p', 'admin-ip-ours-src', srcTxt));
  }

  function renderLoading(ip) {
    var frag = document.createDocumentFragment();
    frag.appendChild(el('div', 'admin-info-popover-title', 'IP'));
    var body = el('div', 'admin-info-popover-body');
    appendIpLine(body, ip, '', { ours: isOurs(ip) });
    body.appendChild(el('p', 'admin-ip-muted', 'Загрузка…'));
    frag.appendChild(body);
    return frag;
  }

  function renderPrivate(ip, label, data) {
    var frag = document.createDocumentFragment();
    var title = el('div', 'admin-info-popover-title');
    title.appendChild(el('span', 'admin-ip-flag', '🔒'));
    title.appendChild(document.createTextNode(' Частный / служебный IP'));
    frag.appendChild(title);
    var body = el('div', 'admin-info-popover-body');
    appendIpLine(body, ip, '', data);
    body.appendChild(el('p', null, label || 'Это не публичный адрес — карточка geo недоступна.'));
    frag.appendChild(body);
    return frag;
  }

  function renderError(ip, msg, data) {
    var frag = document.createDocumentFragment();
    frag.appendChild(el('div', 'admin-info-popover-title', ip || 'IP'));
    var body = el('div', 'admin-info-popover-body');
    appendIpLine(body, ip || '', '', data);
    body.appendChild(el('p', null, msg || 'Не удалось получить данные об IP.'));
    frag.appendChild(body);
    return frag;
  }

  function joinPlace(info) {
    var parts = [];
    if (info.city) parts.push(info.city);
    if (info.region && info.region !== info.city) parts.push(info.region);
    if (info.postal) parts.push(info.postal);
    return parts.join(', ');
  }

  function renderInfo(ip, info, data) {
    var frag = document.createDocumentFragment();
    var title = el('div', 'admin-info-popover-title');
    if (info.emoji) {
      var flag = el('span', 'admin-ip-flag tw-flag', info.emoji);
      title.appendChild(flag);
      title.appendChild(document.createTextNode(' '));
    }
    title.appendChild(document.createTextNode(info.country || info.code || ip));
    frag.appendChild(title);

    var body = el('div', 'admin-info-popover-body');
    appendIpLine(body, info.ip || ip, info.type || '', data || { ours: isOurs(ip) });

    var ul = el('ul', 'admin-ip-list');
    var place = joinPlace(info);
    if (place) ul.appendChild(row('🏙', place));
    if (info.continent) ul.appendChild(row('🌍', info.continent));
    var org = info.org || info.isp;
    if (org) ul.appendChild(row('🏢', org));
    if (info.isp && info.org && info.isp !== info.org) ul.appendChild(row('📡', info.isp));
    if (info.asn) {
      var asnTxt = (/^AS/i.test(String(info.asn)) ? '' : 'AS') + info.asn;
      if (info.domain) asnTxt += ' · ' + info.domain;
      ul.appendChild(row('🔗', asnTxt));
    } else if (info.domain) {
      ul.appendChild(row('🔗', info.domain));
    }
    if (info.timezone) {
      var tz = info.timezone;
      if (info.utc) tz += ' (' + info.utc + ')';
      ul.appendChild(row('🕐', tz));
    }
    if (ul.childNodes.length) body.appendChild(ul);
    else body.appendChild(el('p', 'admin-ip-muted', 'Нет дополнительных данных.'));
    frag.appendChild(body);
    return frag;
  }

  function renderPayload(ip, data) {
    rememberOurs(data, ip);
    if (data && data.ours) {
      document.querySelectorAll('.admin-ip-hint[data-ip="' + ip + '"]').forEach(function (el) {
        el.classList.add('is-ours');
      });
    }
    if (!data) return renderError(ip);
    if (data.private) return renderPrivate(ip, data.label, data);
    if (data.ok && data.info) return renderInfo(ip, data.info, data);
    return renderError(ip, data.error === 'invalid_ip' ? 'Некорректный IP.' : 'Не удалось получить данные об IP.', data);
  }

  function fetchInfo(ip) {
    if (cache[ip]) return Promise.resolve(cache[ip]);
    if (inflight[ip]) return inflight[ip];
    var url = lookupUrl();
    if (!url) {
      return Promise.resolve({ ok: false, error: 'no_url' });
    }
    inflight[ip] = fetch(url + (url.indexOf('?') >= 0 ? '&' : '?') + 'ip=' + encodeURIComponent(ip), {
      headers: { 'X-Requested-With': 'fetch' },
      credentials: 'same-origin',
    })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        cache[ip] = j;
        delete inflight[ip];
        return j;
      })
      .catch(function () {
        delete inflight[ip];
        return { ok: false, error: 'network' };
      });
    return inflight[ip];
  }

  function showFor(hint) {
    var ip = hint.getAttribute('data-ip');
    if (!ip) return;
    clearTimeout(hideTimer);
    if (activeHint && activeHint !== hint) activeHint.classList.remove('is-open');
    activeHint = hint;
    hint.classList.add('is-open');
    raisePopover(hint);
    if (cache[ip]) {
      setPopoverContent(renderPayload(ip, cache[ip]));
      return;
    }
    setPopoverContent(renderLoading(ip));
    fetchInfo(ip).then(function (data) {
      if (activeHint !== hint) return;
      setPopoverContent(renderPayload(ip, data));
    });
  }

  function hidePopover() {
    if (!popoverEl) return;
    popoverEl.classList.remove('is-visible');
    popoverEl.hidden = true;
    if (activeHint) {
      activeHint.classList.remove('is-open');
      activeHint = null;
    }
  }

  function scheduleHide() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(hidePopover, 140);
  }

  function cancelHide() {
    clearTimeout(hideTimer);
  }

  function relatedIsOurs(e) {
    var rel = e.relatedTarget;
    if (!rel || !rel.closest) return false;
    return !!(rel.closest('.admin-ip-hint') || rel.closest('.admin-ip-popover'));
  }

  function wrapTextNode(node) {
    var text = node.nodeValue;
    if (!text || text.indexOf('.') < 0) return;
    IPV4_RE.lastIndex = 0;
    if (!IPV4_RE.test(text)) return;
    IPV4_RE.lastIndex = 0;
    var frag = document.createDocumentFragment();
    var last = 0;
    var m;
    while ((m = IPV4_RE.exec(text))) {
      if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
      var span = el('span', 'admin-ip-hint', m[0]);
      span.setAttribute('data-ip', m[0]);
      span.setAttribute('tabindex', '0');
      markHint(span);
      frag.appendChild(span);
      last = m.index + m[0].length;
    }
    if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
    if (node.parentNode) node.parentNode.replaceChild(frag, node);
  }

  function shouldSkipEl(el) {
    if (!el || el.nodeType !== 1) return true;
    if (SKIP_TAGS[el.tagName]) return true;
    if (el.isContentEditable) return true;
    if (el.closest && el.closest(SKIP_CLOSEST)) return true;
    return false;
  }

  function scanRoot(root) {
    if (!root) return;
    if (root.nodeType === 3) {
      if (root.parentElement && !shouldSkipEl(root.parentElement)) wrapTextNode(root);
      return;
    }
    var scope = root.nodeType === 9 ? root.body || root : root;
    if (!scope || scope.nodeType !== 1) return;
    if (scope !== document.body && shouldSkipEl(scope)) return;

    var walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        if (!node.nodeValue || node.nodeValue.indexOf('.') < 0) return NodeFilter.FILTER_REJECT;
        var p = node.parentElement;
        if (!p || shouldSkipEl(p)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    var nodes = [];
    var n;
    while ((n = walker.nextNode())) nodes.push(n);
    for (var i = 0; i < nodes.length; i++) wrapTextNode(nodes[i]);
  }

  function scheduleScan(root) {
    clearTimeout(scanTimer);
    scanTimer = setTimeout(function () {
      scanRoot(root || document.body);
    }, 80);
  }

  function bindObserver() {
    if (!global.MutationObserver || !document.body) return;
    var mo = new MutationObserver(function (mutations) {
      var need = false;
      for (var i = 0; i < mutations.length; i++) {
        var m = mutations[i];
        if (m.type === 'characterData') {
          var p = m.target && m.target.parentElement;
          if (p && !shouldSkipEl(p)) need = true;
        } else if (m.addedNodes && m.addedNodes.length) {
          for (var j = 0; j < m.addedNodes.length; j++) {
            var node = m.addedNodes[j];
            if (node.nodeType === 3) {
              if (node.parentElement && !shouldSkipEl(node.parentElement)) need = true;
            } else if (node.nodeType === 1) {
              if (node.classList && node.classList.contains('admin-ip-hint')) continue;
              if (node.classList && (node.classList.contains('admin-ip-popover') || node.classList.contains('admin-info-popover'))) continue;
              if (!shouldSkipEl(node)) need = true;
            }
          }
        }
      }
      if (need) scheduleScan(document.body);
    });
    mo.observe(document.body, { childList: true, subtree: true, characterData: true });
  }

  function init() {
    if (global.__adminIpHoverBound) return;
    global.__adminIpHoverBound = true;
    ensurePopover();
    loadProjectIps();
    scanRoot(document.body);
    bindObserver();

    document.addEventListener('mouseover', function (e) {
      var hint = e.target && e.target.closest && e.target.closest('.admin-ip-hint');
      if (!hint) return;
      showFor(hint);
    });
    document.addEventListener('mouseout', function (e) {
      var hint = e.target && e.target.closest && e.target.closest('.admin-ip-hint');
      if (!hint) return;
      if (relatedIsOurs(e)) return;
      scheduleHide();
    });
    document.addEventListener('focusin', function (e) {
      var hint = e.target && e.target.closest && e.target.closest('.admin-ip-hint');
      if (hint) showFor(hint);
    });
    document.addEventListener('focusout', function (e) {
      var hint = e.target && e.target.closest && e.target.closest('.admin-ip-hint');
      if (!hint) return;
      if (relatedIsOurs(e)) return;
      scheduleHide();
    });
    document.addEventListener('click', function (e) {
      if (!activeHint) return;
      if (e.target.closest('.admin-ip-hint') || e.target.closest('.admin-ip-popover')) return;
      hidePopover();
    });
    window.addEventListener('resize', function () {
      if (activeHint && popoverEl && popoverEl.classList.contains('is-visible')) positionPopover(activeHint);
    });
    window.addEventListener('scroll', function () {
      if (activeHint && popoverEl && popoverEl.classList.contains('is-visible')) positionPopover(activeHint);
    }, true);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  global.AdminIpHover = { init: init, scan: scanRoot };
})(window);
