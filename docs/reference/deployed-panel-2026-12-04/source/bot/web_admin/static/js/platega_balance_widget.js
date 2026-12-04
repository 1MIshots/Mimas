/**
 * Виджет баланса Platega в сайдбаре админки (раздел «Справка», только admin).
 */
(function (global) {
  'use strict';

  var MASK_STORAGE_KEY = 'admin_platega_balance_masked';

  var CURRENCY_META = {
    USDT: { symbol: 'USDT', label: 'USDT', decimals: 2 },
  };

  function usdtOnly(balances) {
    return (balances || []).filter(function (item) {
      return String(item.currency || '').toUpperCase() === 'USDT';
    });
  }

  function fmtAmount(value, currency) {
    var n = Number(value);
    if (!isFinite(n)) n = 0;
    var meta = CURRENCY_META[currency] || { symbol: currency, label: currency, decimals: 2 };
    var text = n.toLocaleString('ru-RU', {
      minimumFractionDigits: meta.decimals,
      maximumFractionDigits: meta.decimals,
    });
    return text + ' ' + (meta.symbol || currency);
  }

  function fmtUpdated(iso) {
    if (!iso) return '';
    try {
      var d = new Date(iso);
      if (isNaN(d.getTime())) return '';
      return d.toLocaleString('ru-RU', {
        day: '2-digit',
        month: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      });
    } catch (_) {
      return '';
    }
  }

  function init() {
    var root = document.getElementById('plategaBalanceWidget');
    if (!root) return;

    var apiUrl = root.getAttribute('data-api-url');
    if (!apiUrl) return;

    var rowsEl = root.querySelector('[data-platega-rows]');
    var statusEl = root.querySelector('[data-platega-status]');
    var updatedEl = root.querySelector('[data-platega-updated]');
    var refreshBtn = root.querySelector('[data-platega-refresh]');
    var maskInput = root.querySelector('[data-platega-mask]');

    function isMaskEnabled() {
      try {
        return localStorage.getItem(MASK_STORAGE_KEY) === '1';
      } catch (_) {
        return false;
      }
    }

    function setMaskEnabled(on) {
      root.classList.toggle('is-balance-masked', !!on);
      if (maskInput) maskInput.checked = !!on;
      try {
        localStorage.setItem(MASK_STORAGE_KEY, on ? '1' : '0');
      } catch (_) {}
    }

    function setLoading(on) {
      if (!refreshBtn) return;
      refreshBtn.classList.toggle('is-loading', !!on);
      refreshBtn.setAttribute('aria-busy', on ? 'true' : 'false');
    }

    function renderBalances(balances) {
      if (!rowsEl) return;
      rowsEl.innerHTML = '';
      var items = usdtOnly(balances);
      if (!items.length) {
        if (statusEl) {
          statusEl.textContent = 'USDT не найден';
          statusEl.classList.remove('is-error');
        }
        return;
      }

      items.forEach(function (item) {
        var cur = String(item.currency || '').toUpperCase();
        var row = document.createElement('div');
        row.className = 'admin-platega-row';

        var left = document.createElement('span');
        left.className = 'admin-platega-currency';
        left.textContent = cur;

        var rightWrap = document.createElement('div');
        var amt = document.createElement('span');
        amt.className = 'admin-platega-amount admin-platega-sensitive';
        amt.textContent = fmtAmount(item.amount, cur);
        rightWrap.appendChild(amt);

        if (item.frozenBalance != null && item.frozenBalance !== '') {
          var frozen = document.createElement('span');
          frozen.className = 'admin-platega-frozen admin-platega-sensitive';
          frozen.textContent = 'заморожено ' + fmtAmount(item.frozenBalance, cur);
          rightWrap.appendChild(frozen);
        }

        row.appendChild(left);
        row.appendChild(rightWrap);
        rowsEl.appendChild(row);
      });

      if (statusEl) {
        statusEl.textContent = '';
        statusEl.classList.remove('is-error');
      }
    }

    function load(force) {
      setLoading(true);
      if (statusEl) {
        statusEl.textContent = 'Загрузка…';
        statusEl.classList.remove('is-error');
      }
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
            var err = (data && data.error) || 'Ошибка загрузки';
            if (statusEl) {
              statusEl.textContent = err;
              statusEl.classList.add('is-error');
            }
            if (data.balances) renderBalances(data.balances);
            return;
          }
          renderBalances(data.balances);
          if (updatedEl) {
            var suffix = data.cached ? ' · кэш' : '';
            if (data.stale) suffix += ' · устар.';
            updatedEl.textContent = fmtUpdated(data.fetchedAt) + suffix;
          }
        })
        .catch(function () {
          if (statusEl) {
            statusEl.textContent = 'Сеть недоступна';
            statusEl.classList.add('is-error');
          }
        })
        .finally(function () {
          setLoading(false);
        });
    }

    if (refreshBtn) {
      refreshBtn.addEventListener('click', function (e) {
        e.preventDefault();
        load(true);
      });
    }

    if (maskInput) {
      maskInput.addEventListener('change', function () {
        setMaskEnabled(maskInput.checked);
      });
    }

    setMaskEnabled(isMaskEnabled());
    load(false);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})(window);
