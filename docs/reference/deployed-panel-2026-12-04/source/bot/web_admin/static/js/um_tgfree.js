/* Модалка клиента: вкладка «TG Free» — трафик ноды Telegram Free, IP, ключи, сброс */
(function () {
  'use strict';

  let loadedTid = null;
  let loadedAt = 0;
  let gen = 0;

  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const base = () => {
    const p = (typeof SECRET_PATH !== 'undefined' && SECRET_PATH) ? SECRET_PATH : '';
    return p ? (p.startsWith('/') ? p : '/' + p) : '';
  };
  const toast = (msg, ok = true) => (typeof window.adminToast === 'function' ? window.adminToast(msg, ok ? 'success' : 'error') : alert(msg));
  function bytes(n) {
    n = Number(n) || 0;
    if (n < 1024 ** 3) return `${Math.round(n / 1024 ** 2)} МБ`;
    const gb = n / 1024 ** 3;
    return `${gb >= 100 || gb === Math.floor(gb) ? Math.round(gb) : gb.toFixed(1).replace('.', ',')} ГБ`;
  }
  function msk(iso) {
    if (!iso) return '—';
    const s = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso.replace(' ', 'T') + '+03:00';
    const d = new Date(s);
    return isNaN(d) ? iso : d.toLocaleString('ru-RU', { timeZone: 'Europe/Moscow', day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  }
  const STATUS_PILL = { window: 'is-success', over_limit: 'is-danger', active: 'is-info', expired_out: 'is-muted', blocked: 'is-danger', disabled: 'is-muted', no_end: 'is-muted' };

  async function api(tid, path = '', body) {
    const init = { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } };
    if (body !== undefined) {
      init.method = 'POST';
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    const resp = await fetch(`${base()}/api/tgfree/user/${tid}${path}`.replace(/\/+/g, '/'), init);
    const j = await resp.json().catch(() => ({}));
    if (!j.ok) throw new Error(j.error || `Ошибка ${resp.status}`);
    return j;
  }

  function row(label, value) {
    return `<div class="um-row"><span class="um-row-label">${esc(label)}</span><span class="um-row-value">${value}</span></div>`;
  }

  function render(tid, d) {
    const pct = d.limit > 0 ? Math.min(100, Math.round(d.used / d.limit * 100)) : 0;
    const barColor = pct >= 100 ? '#f43f5e' : pct >= 80 ? '#f59e0b' : '#10b981';
    const online = d.online || [];
    const ipCount = online.reduce((n, u) => n + u.ips.length, 0);

    let html = `<div class="um-section">
      <div class="um-section-head">
        <div class="um-section-title"><span class="um-section-title-icon"><i data-lucide="send"></i></span>Telegram Free</div>
        <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-tgf-act="refresh"><i data-lucide="refresh-cw" class="w-3.5 h-3.5"></i> Обновить</button>
      </div>
      ${row('Статус', `<span class="um-pill ${STATUS_PILL[d.status] || 'is-muted'}">${esc(d.status_text)}</span>`)}
      ${row('Подписка истекла', esc(msk(d.end)))}
      ${d.window_until ? row(`Нода доступна до (${d.days} дн.)`, esc(msk(d.window_until))) : ''}
      ${row('Трафик ноды', `<b>${esc(d.usage_label)}</b>${d.own_limit ? ' <span class="um-pill is-brand">личный лимит</span>' : ''}`)}
      ${d.limit > 0 ? `<div class="umtgf-bar"><span style="width:${pct}%;background:${barColor}"></span></div>
        <div class="umtgf-bar-meta"><span>${pct}%</span><span>осталось ${esc(bytes(Math.max(0, d.limit - d.used)))}</span></div>` : ''}
    </div>`;

    if (d.status === 'window' || online.length) {
      html += `<div class="um-section">
        <div class="um-section-head"><div class="um-section-title"><span class="um-section-title-icon"><i data-lucide="globe"></i></span>IP на ноде</div>
        <span class="text-[12px] tw-text-muted2">${online.length ? `${ipCount} IP` : ''}</span></div>
        ${d.online_error ? `<p class="m-0" style="color:#e11d48">${esc(d.online_error)}</p>`
          : online.length ? online.map(u => row(u.inbound || 'инбаунд', u.ips.map(ip => `<code>${esc(ip)}</code>`).join(' ')
            + (u.connections ? ` <span class="tw-text-muted2">· ${u.connections} соед.</span>` : ''))).join('')
          : `<p class="m-0 tw-text-muted2">${d.node_connected ? 'Сейчас не подключён' : 'Нода не подключена'}</p>`}
      </div>`;
    }

    if (d.links.length) {
      html += `<div class="um-section">
        <div class="um-section-head"><div class="um-section-title"><span class="um-section-title-icon"><i data-lucide="key"></i></span>Ключи ноды</div></div>
        <p class="m-0 mb-2 text-[12px] tw-text-muted2">Попадают в подписку только пока клиент на ноде. В названии ключа — расход трафика.</p>
        ${d.links.map(l => `<div class="umtgf-link" data-tgf-copy="${esc(l.uri)}" title="Нажмите, чтобы скопировать">
          <b>${esc(l.tag)}</b><code>${esc(l.uri)}</code></div>`).join('')}
      </div>`;
    } else if (!d.uuid) {
      html += `<p class="text-[12px] tw-text-muted2 mb-3">Ключ ноды ещё не выдан: он появится, когда клиент впервые попадёт на ноду.</p>`;
    }

    if (d.can_edit) {
      html += `<div class="um-section">
        <div class="um-section-head"><div class="um-section-title"><span class="um-section-title-icon"><i data-lucide="sliders-horizontal"></i></span>Управление</div></div>
        <div class="umtgf-actions">
          <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-tgf-act="reset" ${d.used ? '' : 'disabled'}><i data-lucide="rotate-ccw" class="w-3.5 h-3.5"></i> Сбросить трафик</button>
          <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-tgf-act="reissue" ${d.uuid ? '' : 'disabled'}><i data-lucide="key-round" class="w-3.5 h-3.5"></i> Новый ключ</button>
        </div>
        <div class="umtgf-limit">
          <input type="number" min="0" step="0.1" class="tw-input" id="umTgfLimit" placeholder="общий: ${esc(d.global_limit > 0 ? bytes(d.global_limit) : '∞')}"
                 value="${d.own_limit ? (d.limit / 1024 ** 3).toFixed(2).replace(/\.?0+$/, '') : ''}">
          <button type="button" class="tw-btn tw-btn-primary tw-btn-sm" data-tgf-act="limit">Личный лимит, ГБ</button>
          ${d.own_limit ? '<button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-tgf-act="limit-reset">Общий</button>' : ''}
        </div>
        <p class="m-0 mt-2 text-[11.5px] tw-text-muted2">0 — без лимита. Смена общего лимита в настройках Telegram Free перезапишет личный.</p>
      </div>`;
    }
    return html;
  }

  async function load(tid) {
    const box = document.getElementById('userTgfreeContent');
    if (!box || !tid) return;
    const my = ++gen;
    box.innerHTML = '<span>Загрузка…</span>';
    try {
      const d = await api(tid);
      if (my !== gen) return;
      loadedTid = tid;
      loadedAt = Date.now();
      box.innerHTML = render(tid, d);
      if (window.lucide) window.lucide.createIcons();
    } catch (e) {
      if (my !== gen) return;
      box.innerHTML = `<span style="color:#e11d48">${esc(e.message)}</span>`;
    }
  }

  window.umTgfreeEnsure = function () {
    const tid = window.__currentUserId;
    if (tid && (loadedTid !== tid || Date.now() - loadedAt > 20000)) load(tid);
  };

  document.addEventListener('click', async e => {
    const box = document.getElementById('userTgfreeContent');
    if (!box || !box.contains(e.target)) return;
    const tid = window.__currentUserId;
    const copy = e.target.closest('[data-tgf-copy]');
    if (copy) {
      try { await navigator.clipboard.writeText(copy.dataset.tgfCopy); toast('Ключ скопирован'); } catch { toast('Не удалось скопировать', false); }
      return;
    }
    const btn = e.target.closest('[data-tgf-act]');
    if (!btn || !tid) return;
    const act = btn.dataset.tgfAct;
    if (act === 'refresh') { load(tid); return; }
    let path, body = {}, ok;
    if (act === 'reset') {
      if (!confirm('Обнулить израсходованный трафик на ноде Telegram Free?')) return;
      path = '/reset'; ok = 'Трафик сброшен';
    } else if (act === 'reissue') {
      if (!confirm('Выдать новый ключ? Старая ссылка перестанет работать, клиенту нужно обновить подписку.')) return;
      path = '/reissue'; ok = 'Выдан новый ключ';
    } else if (act === 'limit' || act === 'limit-reset') {
      const val = act === 'limit' ? (document.getElementById('umTgfLimit')?.value ?? '').trim() : '';
      if (act === 'limit' && val === '') { toast('Введите лимит в ГБ', false); return; }
      path = '/limit'; body = { gb: val }; ok = val === '' ? 'Возвращён общий лимит' : `Личный лимит: ${val} ГБ`;
    } else return;
    btn.disabled = true;
    try {
      const r = await api(tid, path, body);
      toast(r.sync_error ? `${ok}, но нода не обновлена: ${r.sync_error}` : ok, !r.sync_error);
      load(tid);
    } catch (err) {
      toast(err.message, false);
      btn.disabled = false;
    }
  });
})();
