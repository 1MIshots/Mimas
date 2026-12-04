/**
 * Виджет версий стека в шторке «Информация»: проект, SUBPAGE, Remnawave.
 */
(function () {
  'use strict';

  function setText(el, text, cls) {
    if (!el) return;
    el.textContent = text || '—';
    el.classList.remove('is-pending', 'is-error');
    if (cls) el.classList.add(cls);
  }

  function init() {
    var root = document.getElementById('adminVersionsWidget');
    if (!root) return;

    var apiUrl = root.getAttribute('data-api-url');
    if (!apiUrl) return;

    var projectEl = root.querySelector('[data-ver="project"]');
    var subEl = root.querySelector('[data-ver="subpage"]');
    var rwEl = root.querySelector('[data-ver="remnawave"]');
    var refreshBtn = root.querySelector('[data-versions-refresh]');

    function setLoading(on) {
      if (!refreshBtn) return;
      refreshBtn.classList.toggle('is-loading', !!on);
      refreshBtn.setAttribute('aria-busy', on ? 'true' : 'false');
    }

    function load(force) {
      setLoading(true);
      if (subEl && !subEl.textContent) setText(subEl, '…', 'is-pending');
      if (rwEl && !rwEl.textContent) setText(rwEl, '…', 'is-pending');
      var url = apiUrl + (force ? '?refresh=1' : '');
      fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then(function (r) {
          return r.json().then(function (data) {
            return { ok: r.ok, data: data };
          });
        })
        .then(function (res) {
          var data = res.data || {};
          if (data.project) setText(projectEl, data.project);
          if (data.subpage) {
            setText(subEl, data.subpage);
          } else {
            setText(subEl, data.subpage_error || 'нет', 'is-error');
          }
          if (data.remnawave) {
            setText(rwEl, data.remnawave);
          } else {
            setText(rwEl, data.remnawave_error || 'нет', 'is-error');
          }
        })
        .catch(function () {
          setText(subEl, 'сеть', 'is-error');
          setText(rwEl, 'сеть', 'is-error');
        })
        .finally(function () {
          setLoading(false);
        });
    }

    if (refreshBtn) {
      refreshBtn.addEventListener('click', function (e) {
        e.preventDefault();
        if (subEl) setText(subEl, '…', 'is-pending');
        if (rwEl) setText(rwEl, '…', 'is-pending');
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
