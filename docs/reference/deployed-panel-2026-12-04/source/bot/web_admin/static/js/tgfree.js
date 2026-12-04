/* Telegram Free — нода MPX (Xray) для клиентов с истёкшей подпиской */
(function () {
  'use strict';

  const root = document.getElementById('tgfRoot');
  if (!root) return;

  let secretPath = root.dataset.secretPath;
  if (secretPath === undefined) secretPath = (typeof SECRET_PATH !== 'undefined' && SECRET_PATH) ? SECRET_PATH : '';
  const cleanPath = secretPath ? (secretPath.startsWith('/') ? secretPath : '/' + secretPath) : '';
  const connected = root.dataset.connected === '1';
  const $ = (sel, el = root) => el.querySelector(sel);
  const $$ = (sel, el = root) => Array.from(el.querySelectorAll(sel));

  function toast(msg, ok = true) {
    if (typeof window.adminToast === 'function') window.adminToast(msg, ok ? 'success' : 'error');
    else alert(msg);
  }
  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function icons() { if (window.lucide) window.lucide.createIcons(); }

  async function api(path, opts = {}) {
    const init = { credentials: 'same-origin', ...opts };
    if (opts.body !== undefined) {
      init.headers = { 'Content-Type': 'application/json' };
      init.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(`${cleanPath}/api/tgfree/${path}`, init);
    let data;
    try { data = await resp.json(); } catch { throw new Error(`Ответ ${resp.status} не JSON`); }
    if (!data.ok) throw new Error(data.error || `Ошибка ${resp.status}`);
    return data;
  }

  function bytes(n) {
    n = Number(n) || 0;
    const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return `${n >= 10 || i === 0 ? Math.round(n) : n.toFixed(1)} ${units[i]}`;
  }
  function speed(n) { return `${bytes(n)}/с`; }
  function msk(iso) {
    if (!iso) return '—';
    const s = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso.replace(' ', 'T') + '+03:00';
    const d = new Date(s);
    if (isNaN(d)) return iso;
    return d.toLocaleString('ru-RU', { timeZone: 'Europe/Moscow', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  }
  function ago(iso) {
    if (!iso) return '—';
    const sec = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
    if (isNaN(sec)) return '—';
    if (sec < 60) return `${Math.max(sec, 0)} с назад`;
    if (sec < 3600) return `${Math.round(sec / 60)} мин назад`;
    return msk(iso);
  }
  function formData(form) {
    const out = {};
    new FormData(form).forEach((v, k) => { out[k] = v; });
    $$('input[type=checkbox]', form).forEach(cb => { out[cb.name] = cb.checked; });
    return out;
  }
  function busy(btn, on) { if (btn) btn.disabled = on; }

  // ── Вкладки ──
  let activeTab = 'node';
  function openTab(name) {
    const tab = $(`.sp-tab[data-tab="${name}"]`);
    if (!tab) return;
    $$('.sp-tab').forEach(t => t.classList.toggle('active', t === tab));
    $$('.sp-pane').forEach(p => p.classList.toggle('active', p.dataset.pane === name));
    activeTab = name;
    history.replaceState(null, '', name === 'node' ? location.pathname + location.search : `#${name}`);
    if (name === 'monitor') loadMonitor();
  }
  $$('.sp-tab').forEach(tab => {
    tab.addEventListener('click', () => openTab(tab.dataset.tab));
    tab.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openTab(tab.dataset.tab); } });
  });

  // ── Сводка и ссылки ──
  function paintLinks(links) {
    const box = $('#tgfLinks');
    if (!box) return;
    const items = (links && links.links) || [];
    const warnings = (links && links.warnings) || [];
    box.innerHTML = (items.length
      ? items.map(l => `<code class="tgf-link">${esc(l.uri)}</code>`).join('')
      : '<span class="tw-text-muted2 text-[12px]">Ссылок нет — нужен профиль с VLESS/Trojan-инбаундом и адрес ноды.</span>')
      + warnings.map(w => `<p class="tgf-warn">${esc(w)}</p>`).join('');
  }
  function paintTraffic(t) {
    t = t || {};
    const set = (k, v) => { const el = $(`[data-traf="${k}"]`); if (el) el.textContent = v; };
    set('today', bytes(t.today));
    set('week', bytes(t.week));
    set('month', bytes(t.month));
    set('total', bytes(t.total));
    set('split', t.total ? `всего · ↓${bytes(t.down)} ↑${bytes(t.up)}` : 'всего');
    set('since', t.since ? `учёт с ${msk(t.since)}` : 'учёт начнётся со следующего сбора трафика');
    const box = $('#tgfTrafficBars');
    if (!box) return;
    const days = t.days || [];
    const max = Math.max(1, ...days.map(d => d.up + d.down));
    box.innerHTML = days.map(d => {
      const sum = d.up + d.down;
      const h = sum ? Math.max(4, Math.round(sum / max * 100)) : 0;
      const label = d.day.slice(8, 10) + '.' + d.day.slice(5, 7);
      const tip = `${label}: ${bytes(sum)} (↓${bytes(d.down)} ↑${bytes(d.up)})`;
      return `<div class="tgf-bar" title="${esc(tip)}"><div class="tgf-bar-fill" style="height:${h}%"></div><span class="tgf-bar-lbl">${esc(label)}</span></div>`;
    }).join('');
  }
  async function loadSummary() {
    try {
      const d = await api('summary');
      const st = d.state || {};
      const set = (k, v) => { const el = $(`[data-sum="${k}"]`); if (el) el.textContent = v; };
      set('eligible', d.eligible ?? 0);
      set('window', d.window ?? 0);
      set('over_limit', d.over_limit ?? 0);
      set('last_sync', st.last_sync_at ? ago(st.last_sync_at) : 'не было');
      const err = $('#tgfLastError');
      if (err) { err.hidden = !st.last_error; err.textContent = st.last_error || ''; }
      paintLinks(d.links);
      paintTraffic(d.traffic);
    } catch (e) {
      const err = $('#tgfLastError');
      if (err) { err.hidden = false; err.textContent = e.message; }
    }
  }

  // ── Нода ──
  function kv(rows) {
    return rows.filter(r => r[1] !== undefined && r[1] !== null && r[1] !== '')
      .map(([k, v, cls]) => `<div class="tgf-kv-row"><span>${esc(k)}</span><b class="${cls || ''}">${esc(v)}</b></div>`).join('');
  }
  function shaperText(sh) {
    if (sh.error) return sh.error;
    if (sh.supported === false) return `недоступно на ноде${sh.message ? `: ${sh.message}` : ''}`;
    if (sh.state === 'error') return `ошибка: ${sh.message || '?'}`;
    if (sh.state !== 'active') return 'без ограничения';
    const down = (sh.ip_down_kbit || 0) / 1000, up = (sh.ip_up_kbit || 0) / 1000;
    const ips = (sh.ips || []).length;
    return `↓${down} / ↑${up} Мбит/с на IP · ограничено IP: ${ips}${(sh.interfaces || []).length ? ` · ${sh.interfaces.join(', ')}` : ''}`;
  }
  function isTgfree(core, health) {
    return (core.features || []).includes('edition_tgfree') || String(health.version || '').includes('tgfree');
  }
  const FW_STATE = { off: 'выключен', trial: 'на пробе', active: 'включён', failopen: 'снят сторожевым таймером', error: 'ошибка' };
  async function loadNode() {
    const box = $('#tgfNodeInfo');
    if (!box) return;
    try {
      const d = await api('node');
      const h = d.health || {};
      if (h.error) { box.innerHTML = `<p class="tgf-warn">${esc(h.error)}</p>`; return; }
      const c = d.core || {}, fw = d.firewall || {}, sh = d.shaper || {};
      const up = Number(h.uptime) || 0;
      paintPower(!!d.parked);
      const status = d.parked
        ? [`остановлена ${d.parked_at ? msk(d.parked_at) : ''}`.trim(), 'is-bad']
        : [h.status === 'ok' ? 'работает' : (h.status === 'core_stopped' ? 'Xray остановлен' : h.status), h.status === 'ok' ? 'is-ok' : 'is-bad'];
      box.innerHTML = kv([
        ['Состояние', ...status],
        ['Нода', h.version],
        ['Сборка', isTgfree(c, h) ? 'tgfree' : 'обычная нода MPX (не tgfree)', isTgfree(c, h) ? 'is-ok' : 'is-bad'],
        ['Xray', c.version ? `${c.version}${c.previous_version ? ` (предыдущая ${c.previous_version})` : ''}` : h.core_version],
        ['geoip / geosite', c.geoip_version || c.geosite_version ? `${c.geoip_version || '—'} / ${c.geosite_version || '—'}` : ''],
        ['Аптайм ноды', up ? `${Math.floor(up / 86400)} д ${Math.floor(up % 86400 / 3600)} ч` : ''],
        ['Фаервол', fw.error ? fw.error : (FW_STATE[fw.state] || fw.state)],
        ['Скорость', shaperText(sh), sh.error || sh.state === 'error' || sh.supported === false ? 'is-bad' : (sh.state === 'active' ? 'is-ok' : '')],
      ]);
      const fwBox = $('#tgfFwStatus');
      if (fwBox && !fw.error) {
        fwBox.innerHTML = kv([
          ['Сейчас', FW_STATE[fw.state] || fw.state],
          ['TCP', (fw.tcp_ports || []).join(', ')],
          ['UDP', (fw.udp_ports || []).join(', ')],
          ['Админку нода видит с IP', fw.caller_ip],
          ['Сообщение', fw.message],
        ]);
      }
    } catch (e) {
      box.innerHTML = `<p class="tgf-warn">${esc(e.message)}</p>`;
    }
  }
  $('#tgfNodeCheck')?.addEventListener('click', async e => { busy(e.currentTarget, true); await loadNode(); busy(e.currentTarget, false); });
  $('#tgfCoreUpdate')?.addEventListener('click', async e => {
    const version = prompt('Версия Xray (latest — последняя, или vX.Y.Z). Ядро перезапустится, соединения клиентов оборвутся.', 'latest');
    if (!version) return;
    const btn = e.currentTarget;
    busy(btn, true);
    try {
      const d = await api('core/update', { method: 'POST', body: { version } });
      toast(`Xray: ${d.result.old_version || '—'} → ${d.result.new_version || '—'}`);
      loadNode();
    } catch (err) { toast(err.message, false); }
    finally { busy(btn, false); }
  });
  $('#tgfGeoUpdate')?.addEventListener('click', async e => {
    if (!confirm('Обновить geoip.dat и geosite.dat (Loyalsoldier) на ноде? Xray перезапустится, соединения клиентов оборвутся.')) return;
    const btn = e.currentTarget;
    busy(btn, true);
    try {
      const d = await api('core/geo', { method: 'POST' });
      const updated = (d.result.updated || []).join(', ');
      toast(updated ? `Обновлено: ${updated}` : 'geo-файлы уже последние');
      loadNode();
    } catch (err) { toast(err.message, false); }
    finally { busy(btn, false); }
  });

  function paintPower(parked) {
    const stop = $('#tgfNodeStop'), start = $('#tgfNodeStart'), restart = $('#tgfNodeRestart');
    if (stop) stop.hidden = parked;
    if (start) start.hidden = !parked;
    if (restart) restart.disabled = parked;
  }
  const POWER = {
    restart: ['Перезапустить Xray на ноде? Соединения клиентов оборвутся на пару секунд.', 'Xray перезапущен'],
    stop: ['Остановить ноду? Порты клиентов закроются, Telegram Free перестанет работать, пока не нажмёте «Запустить». Трафик перед остановкой сохранится.', 'Нода остановлена'],
    start: [null, 'Нода запущена'],
  };
  ['restart', 'stop', 'start'].forEach(action => {
    const btn = $(`#tgfNode${action[0].toUpperCase()}${action.slice(1)}`);
    btn?.addEventListener('click', async () => {
      const [question, done] = POWER[action];
      if (question && !confirm(question)) return;
      busy(btn, true);
      try {
        await api(`node/${action}`, { method: 'POST' });
        toast(done);
        paintPower(action === 'stop');
        loadNode();
        loadSummary();
      } catch (e) { toast(e.message, false); }
      finally { busy(btn, false); }
    });
  });
  $('#tgfNodeForget')?.addEventListener('click', async e => {
    if (!confirm('Удалить ноду из админки?\n\nXray на ноде будет остановлен, ссылки у клиентов пропадут, ключ подключения забудется. '
      + 'Сам сервис на сервере останется — снести его полностью: /opt/proxy-node/uninstall.sh')) return;
    const btn = e.currentTarget;
    busy(btn, true);
    try {
      const d = await api('node', { method: 'DELETE' });
      if (d.stop_error) alert(`Нода удалена из админки, но остановить её не удалось: ${d.stop_error}\nКлиенты, которые уже на ноде, могут работать дальше — остановите сервис на сервере.`);
      location.reload();
    } catch (err) { toast(err.message, false); busy(btn, false); }
  });

  function decodeKey(text) {
    const raw = String(text || '').replace(/\s+/g, '');
    if (!raw) return null;
    try {
      const b64 = raw.replace(/-/g, '+').replace(/_/g, '/');
      const bin = atob(b64 + '='.repeat((4 - b64.length % 4) % 4));
      const json = JSON.parse(new TextDecoder().decode(Uint8Array.from(bin, c => c.charCodeAt(0))));
      return json && typeof json === 'object' ? json : { error: 'не объект' };
    } catch {
      return { error: 'не base64 JSON' };
    }
  }
  $('#tgfKeyInput')?.addEventListener('input', e => {
    const box = $('#tgfKeyPreview');
    const k = decodeKey(e.currentTarget.value);
    if (!k) { box.innerHTML = ''; return; }
    if (k.error) { box.innerHTML = `<p class="tgf-warn">Ключ не разобран: ${esc(k.error)}. Нужна одна строка после «КЛЮЧ ПОДКЛЮЧЕНИЯ ДЛЯ ПАНЕЛИ».</p>`; return; }
    const certs = k.cert && k.key ? 'клиентский сертификат есть' : 'нет клиентского сертификата (режим panel-ca не поддерживается)';
    box.innerHTML = kv([
      ['Адрес', k.host],
      ['Порт API', k.port],
      ['SNI', k.sni],
      ['Версия ноды', k.node_version],
      ['Сборка', String(k.node_version || '').includes('tgfree') ? 'tgfree' : 'обычная нода MPX — для Telegram Free рассчитана tgfree',
        String(k.node_version || '').includes('tgfree') ? 'is-ok' : 'is-bad'],
      ['mTLS', certs, k.cert && k.key ? 'is-ok' : 'is-bad'],
    ]);
  });

  $('#tgfKeyForm')?.addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.currentTarget;
    const btn = form.querySelector('button[type=submit]');
    busy(btn, true);
    try {
      await api('node/key', { method: 'POST', body: formData(form) });
      toast('Нода подключена');
      location.reload();
    } catch (err) { toast(err.message, false); }
    finally { busy(btn, false); }
  });

  // ── Установка по SSH ──
  async function followInstall(jobId) {
    const log = $('#tgfInstallLog'), stage = $('#tgfInstallStage'), btn = $('#tgfInstallBtn');
    log.hidden = false;
    let offset = 0;
    for (;;) {
      let d;
      try { d = await api(`install/${jobId}?offset=${offset}`); }
      catch (e) { stage.textContent = e.message; break; }
      if (d.lines.length) {
        log.textContent += d.lines.join('\n') + '\n';
        log.scrollTop = log.scrollHeight;
      }
      offset = d.offset;
      stage.textContent = d.stage + (d.error ? ` — ${d.error}` : '');
      if (d.status !== 'running') {
        busy(btn, false);
        if (d.status === 'done') { toast('Нода установлена и подключена'); setTimeout(() => location.reload(), 1500); }
        else toast(d.error || 'Установка не удалась', false);
        return;
      }
      await new Promise(r => setTimeout(r, 1500));
    }
    busy(btn, false);
  }
  $('#tgfInstallForm')?.addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.currentTarget;
    const data = formData(form);
    if (!form.querySelector('[name=replace_profile]')) data.replace_profile = true;
    if (connected && !confirm('Переустановить ноду? Текущая нода будет заменена новой.')) return;
    const btn = $('#tgfInstallBtn');
    busy(btn, true);
    $('#tgfInstallLog').textContent = '';
    try {
      const d = await api('install', { method: 'POST', body: data });
      form.querySelector('[name=password]').value = '';
      form.querySelector('[name=private_key]').value = '';
      form.querySelector('[name=key_passphrase]').value = '';
      followInstall(d.job_id);
    } catch (err) { toast(err.message, false); busy(btn, false); }
  });

  // ── Профиль ──
  const pjText = $('#tgfProfileJson');
  const pjSave = $('#tgfProfileSave');
  const pjReset = $('#tgfProfileReset');
  const pjStatus = $('#tgfProfileStatus');
  const pjInbounds = $('#tgfProfileInbounds');
  let pjBaseline = pjText ? pjText.value : '';
  let pjSaving = false;
  const CLIENT_PROTOCOLS = ['vless', 'trojan'];

  function pjStatusText(text, kind) {
    pjStatus.textContent = text || '';
    pjStatus.className = 'text-[12px] ' + (kind === 'error' ? 'tgf-text-bad' : kind === 'ok' ? 'tgf-text-ok' : 'tw-text-muted2');
  }
  function pjParse() {
    const raw = pjText.value.trim();
    if (!raw) return { error: 'Профиль пуст' };
    let cfg;
    try { cfg = JSON.parse(raw); } catch (e) { return { error: `Ошибка JSON: ${e.message}` }; }
    if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) return { error: 'Профиль должен быть объектом JSON' };
    if (!Array.isArray(cfg.inbounds)) return { error: 'Нет массива inbounds' };
    const client = cfg.inbounds.filter(ib => ib && ib.tag && CLIENT_PROTOCOLS.includes(String(ib.protocol || '').toLowerCase()));
    if (!client.length) return { error: 'Нужен хотя бы один VLESS или Trojan инбаунд с тегом' };
    return { cfg };
  }
  function pjPaintInbounds(cfg) {
    if (!cfg) { pjInbounds.innerHTML = ''; return; }
    pjInbounds.innerHTML = cfg.inbounds.filter(ib => ib && ib.tag !== 'api').map(ib => {
      const ss = ib.streamSettings || {};
      const proto = String(ib.protocol || '').toLowerCase();
      const forClients = CLIENT_PROTOCOLS.includes(proto) && ib.tag;
      const enc = proto === 'vless' && ib.settings && ib.settings.decryption && ib.settings.decryption !== 'none';
      const parts = [proto, ss.network || 'tcp', ss.security && ss.security !== 'none' ? ss.security : '', enc ? 'encryption' : ''].filter(Boolean);
      return `<span class="tgf-inbound${forClients ? '' : ' is-off'}" title="${forClients ? 'сюда подставляются клиенты' : 'клиенты сюда не подставляются'}">
        <b>${esc(ib.tag || '(без тега)')}</b> :${esc(ib.port ?? '?')} · ${esc(parts.join(' / '))}</span>`;
    }).join('');
  }
  function pjCheck() {
    const dirty = pjText.value !== pjBaseline;
    const r = pjParse();
    pjPaintInbounds(r.cfg);
    pjSave.disabled = pjSaving || !dirty || !!r.error;
    pjReset.disabled = !dirty;
    if (r.error && pjText.value.trim()) pjStatusText(r.error, 'error');
    else if (dirty) pjStatusText('Есть несохранённые изменения');
    else pjStatusText(pjBaseline ? '' : 'Профиль не задан. Вставьте конфиг Xray или установите ноду по SSH — профиль возьмётся с неё.');
    return r;
  }
  if (pjText) {
    pjText.addEventListener('input', pjCheck);
    pjText.addEventListener('keydown', e => {
      if (e.key === 'Tab') {
        e.preventDefault();
        const s = pjText.selectionStart;
        pjText.setRangeText('  ', s, pjText.selectionEnd, 'end');
        pjCheck();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault();
        if (!pjSave.disabled) pjSave.click();
      }
    });
    $('#tgfProfileFormat').addEventListener('click', () => {
      const r = pjParse();
      if (r.cfg) { pjText.value = JSON.stringify(r.cfg, null, 2); }
      pjCheck();
    });
    pjReset.addEventListener('click', () => { pjText.value = pjBaseline; pjCheck(); });
    pjSave.addEventListener('click', async () => {
      const r = pjCheck();
      if (!r.cfg) return;
      if (connected && !confirm('Применить профиль на ноде? Xray перезапустится, соединения клиентов на секунду оборвутся.')) return;
      pjSaving = true;
      pjSave.disabled = true;
      pjStatusText('Сохранение…');
      try {
        const d = await api('profile', { method: 'PUT', body: { config: r.cfg } });
        pjText.value = JSON.stringify(r.cfg, null, 2);
        pjBaseline = pjText.value;
        pjSaving = false;
        pjCheck();
        const warns = (d.links && d.links.warnings) || [];
        if (d.applied === false) pjStatusText(`Профиль сохранён, но на ноде не применён: ${d.apply_message || 'ошибка'}`, 'error');
        else pjStatusText(d.applied ? 'Сохранено и применено на ноде' : 'Сохранено (нода не подключена)', 'ok');
        if (warns.length) toast(warns.join('\n'), false);
        else toast('Профиль сохранён');
        paintLinks(d.links);
      } catch (e) {
        pjSaving = false;
        pjCheck();
        pjStatusText(e.message, 'error');
        toast(e.message, false);
      }
    });
    window.addEventListener('beforeunload', e => {
      if (pjText.value !== pjBaseline) { e.preventDefault(); e.returnValue = ''; }
    });
    pjCheck();
  }

  // ── Ограничения ──
  $('#tgfLimitsForm')?.addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.currentTarget;
    const btn = form.querySelector('button[type=submit]');
    busy(btn, true);
    try {
      const d = await api('limits', { method: 'POST', body: formData(form) });
      let msg = 'Сохранено';
      if (d.limits_overwritten !== null && d.limits_overwritten !== undefined) msg += `, лимит перезаписан у ${d.limits_overwritten} клиентов`;
      if (d.shaper_error) toast(`Скорость не применена: ${d.shaper_error}`, false);
      toast(msg);
      loadSummary();
    } catch (err) { toast(err.message, false); }
    finally { busy(btn, false); }
  });

  // ── Фаервол ──
  $('#tgfFirewallForm')?.addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.currentTarget;
    const data = formData(form);
    if (data.enabled && !confirm('Применить фаервол? Если админка не подтвердит правила за 90 секунд, нода сама вернёт прежнее состояние.')) return;
    const btn = form.querySelector('button[type=submit]');
    busy(btn, true);
    try {
      await api('firewall', { method: 'POST', body: data });
      toast(data.enabled ? 'Фаервол включён и подтверждён' : 'Фаервол выключен');
      loadNode();
    } catch (err) { toast(err.message, false); }
    finally { busy(btn, false); }
  });

  // ── Мониторинг ──
  let monTimer = null;
  async function loadMonitor() {
    clearTimeout(monTimer);
    if (!connected) {
      $('#tgfSystem').innerHTML = '<p class="tw-text-muted2 text-[12px]">Нода не подключена.</p>';
      return;
    }
    try {
      const [s, o] = await Promise.all([api('system'), api('online')]);
      const sys = s.system || {};
      const disk = (sys.disks || [])[0] || {};
      const tiles = [
        ['CPU', `${(sys.cpu_percent || 0).toFixed(1)}%`, `${sys.cpu_cores || 0} ядер, load ${(sys.load1 || 0).toFixed(2)}`],
        ['RAM', bytes(sys.mem_used), `из ${bytes(sys.mem_total)}`],
        ['Диск', bytes(disk.used), `из ${bytes(disk.total)}`],
        ['Клиенты ↓', speed(sys.proxy_download_speed), `всего ${bytes(sys.proxy_download_total)}`],
        ['Клиенты ↑', speed(sys.proxy_upload_speed), `всего ${bytes(sys.proxy_upload_total)}`],
        ['Онлайн', String(sys.online_users || 0), `${sys.active_connections || 0} соединений`],
      ];
      $('#tgfSystem').innerHTML = tiles.map(([l, v, sub]) =>
        `<div class="tgf-stat"><span class="tgf-stat-val">${esc(v)}</span><span class="tgf-stat-lbl">${esc(l)} · ${esc(sub)}</span></div>`).join('');
      const users = o.users || [];
      const ips = users.reduce((n, u) => n + u.ips.length, 0);
      $('#tgfOnlineCount').textContent = `· ${users.length} клиентов, ${ips} IP`;
      $('#tgfOnline').innerHTML = users.length ? users.map(u => `
        <tr>
          <td data-label="Клиент"><span class="tgf-cell"><b>${esc(u.telegram_id ?? '—')}</b>${u.username ? ` <span class="tw-text-muted2">@${esc(u.username)}</span>` : ''}</span></td>
          <td data-label="IP" class="tgf-ips"><span class="tgf-cell">${u.ips.map(ip => `<code>${esc(ip)}</code>`).join(' ')}</span></td>
          <td data-label="Трафик"><span class="tgf-cell">${bytes(u.used)} / ${u.limit ? bytes(u.limit) : '∞'}</span></td>
          <td data-label="Истекла"><span class="tgf-cell">${esc(msk(u.end))}</span></td>
        </tr>`).join('') : '<tr><td colspan="4" class="tw-text-muted2">Сейчас никого</td></tr>';
    } catch (e) {
      $('#tgfSystem').innerHTML = `<p class="tgf-warn">${esc(e.message)}</p>`;
    }
    if (activeTab === 'monitor' && !document.hidden) monTimer = setTimeout(loadMonitor, 10000);
  }
  $('#tgfMonRefresh')?.addEventListener('click', loadMonitor);

  $('#tgfSyncNow')?.addEventListener('click', async e => {
    const btn = e.currentTarget;
    busy(btn, true);
    try {
      const d = await api('sync', { method: 'POST' });
      const s = d.sync || {};
      if (s.skipped) toast(`Пропущено: ${s.skipped}`, false);
      else toast(s.applied ? `Профиль применён, на ноде ${s.users}` : `На ноде ${s.users}: +${s.added || 0} −${s.removed || 0}`, s.ok !== false);
      loadSummary();
    } catch (err) { toast(err.message, false); }
    finally { busy(btn, false); }
  });

  const hashTab = location.hash.slice(1);
  if (hashTab && hashTab !== 'node') openTab(hashTab);
  loadSummary();
  if (connected) loadNode();
  icons();
})();
