/**
 * Срок SSL в шторке «Информация»: RM-Only, SUBPAGE, веб-кабинет.
 */
(function () {
  'use strict';

  function setText(el, text, cls, title) {
    if (!el) return;
    el.textContent = text || '—';
    el.classList.remove('is-pending', 'is-error', 'is-warn');
    if (cls) el.classList.add(cls);
    if (title) el.setAttribute('title', title);
    else el.removeAttribute('title');
  }

  function init() {
    var root = document.getElementById('adminSslWidget');
    if (!root) return;

    var apiUrl = root.getAttribute('data-api-url');
    if (!apiUrl) return;

    var refreshBtn = root.querySelector('[data-ssl-refresh]');
    var fields = {
      rm: root.querySelector('[data-ssl="rm"]'),
      sub: root.querySelector('[data-ssl="sub"]'),
      site: root.querySelector('[data-ssl="site"]')
    };

    function setLoading(on) {
      if (!refreshBtn) return;
      refreshBtn.classList.toggle('is-loading', !!on);
      refreshBtn.setAttribute('aria-busy', on ? 'true' : 'false');
    }

    function paint(items) {
      (items || []).forEach(function (item) {
        var el = fields[item.id];
        if (!el) return;
        var cls = '';
        if (item.text === 'не задан') cls = 'is-pending';
        else if (item.warn) cls = 'is-warn';
        var title = '';
        if (item.expires) title = 'до ' + item.expires;
        if (item.host) title = (title ? title + ' · ' : '') + item.host;
        setText(el, item.text, cls, title);
      });
    }

    function markPending() {
      Object.keys(fields).forEach(function (key) {
        setText(fields[key], '…', 'is-pending');
      });
    }

    function load(force) {
      setLoading(true);
      var url = apiUrl + (force ? '?refresh=1' : '');
      fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then(function (r) {
          return r.json().then(function (data) {
            return { ok: r.ok, data: data };
          });
        })
        .then(function (res) {
          var data = res.data || {};
          if (!res.ok || !data.ok) {
            Object.keys(fields).forEach(function (key) {
              setText(fields[key], 'нет', 'is-error');
            });
            return;
          }
          paint(data.items);
        })
        .catch(function () {
          Object.keys(fields).forEach(function (key) {
            setText(fields[key], 'сеть', 'is-error');
          });
        })
        .finally(function () {
          setLoading(false);
        });
    }

    if (refreshBtn) {
      refreshBtn.addEventListener('click', function (e) {
        e.preventDefault();
        markPending();
        load(true);
      });
    }

    load(false);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
