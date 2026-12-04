/* Системные настройки → Чекеры аутбаундов */
(function () {
  'use strict';

  function init() {
    const block = document.getElementById('chkBlock');
    if (!block) return;

    const secretPath = (typeof SECRET_PATH !== 'undefined' && SECRET_PATH) ? SECRET_PATH : '';
    const base = (secretPath ? (secretPath.startsWith('/') ? secretPath : '/' + secretPath) : '') + '/api/outbound-checkers';
    const $ = id => document.getElementById(id);
    const listEl = $('chkList'), emptyEl = $('chkEmpty');
    const nameEl = $('chkName'), addrEl = $('chkAddress'), keyEl = $('chkKey');
    const saveBtn = $('chkSave'), cancelBtn = $('chkCancel');
    let items = [];
    let editId = 0;
    const busy = new Set();

    const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    const toast = (msg, isError) => {
      if (window.adminToast) window.adminToast(msg, isError ? 'error' : 'success');
      else if (isError) alert(msg);
    };
    const icons = () => { if (window.lucide) lucide.createIcons(); };

    async function api(path, method, body) {
      const resp = await fetch(base + path, {
        method: method || 'GET',
        credentials: 'same-origin',
        headers: body ? { 'Content-Type': 'application/json' } : {},
        body: body ? JSON.stringify(body) : undefined,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      return data;
    }

    function fmtTime(iso) {
      if (!iso) return '';
      const d = new Date(iso);
      if (isNaN(d)) return '';
      return d.toLocaleString('ru-RU', { timeZone: 'Europe/Moscow', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
    }

    function statusHtml(c) {
      if (busy.has(c.id)) return '<span class="chk-status"><i data-lucide="loader-2" class="w-3.5 h-3.5 chk-spin"></i> Проверяю…</span>';
      const info = c.last_info || {};
      if (c.last_ok === null) return '<span class="chk-status is-unknown">Связь не проверялась</span>';
      if (!c.last_ok) {
        return `<span class="chk-status is-fail" title="${esc(fmtTime(c.last_check_at))}"><span class="chk-dot"></span>${esc(info.error || 'Нет связи')}</span>`;
      }
      const parts = [info.loc, info.latency_ms != null ? info.latency_ms + ' мс' : '', info.xray ? info.xray.split(' ').slice(0, 2).join(' ') : '',
        info.version ? 'чекер ' + info.version : ''].filter(Boolean);
      const title = [info.ip ? 'IP: ' + info.ip : '', info.colo ? 'Cloudflare: ' + info.colo : '', fmtTime(c.last_check_at)].filter(Boolean).join(' · ');
      return `<span class="chk-status is-ok" title="${esc(title)}"><span class="chk-dot"></span>${esc(parts.join(' · '))}</span>`;
    }

    function render() {
      emptyEl.style.display = items.length ? 'none' : '';
      listEl.innerHTML = items.map(c => `
        <div class="chk-item${c.enabled ? '' : ' is-off'}${editId === c.id ? ' is-editing' : ''}">
          <div class="chk-item-main">
            <div class="chk-item-title">${esc(c.name)}${c.enabled ? '' : ' <span class="chk-off-badge">выключен</span>'}</div>
            <div class="chk-item-sub"><code>${esc(c.address)}</code> · ключ <code>${esc(c.key_hint)}</code></div>
            <div class="chk-item-state">${statusHtml(c)}</div>
          </div>
          <div class="chk-item-actions">
            <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm gap-1" data-chk-health="${c.id}" ${busy.has(c.id) ? 'disabled' : ''} title="Проверить связь">
              <i data-lucide="activity" class="w-3.5 h-3.5"></i>Связь</button>
            <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-chk-toggle="${c.id}" title="${c.enabled ? 'Выключить' : 'Включить'}">
              <i data-lucide="${c.enabled ? 'pause' : 'play'}" class="w-3.5 h-3.5"></i></button>
            <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-chk-edit="${c.id}" title="Изменить">
              <i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>
            <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm chk-del" data-chk-del="${c.id}" title="Удалить">
              <i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
          </div>
        </div>`).join('');
      icons();
    }

    function resetForm() {
      editId = 0;
      nameEl.value = addrEl.value = keyEl.value = '';
      $('chkFormTitle').textContent = 'Добавить чекер';
      $('chkKeyHint').textContent = '';
      keyEl.placeholder = 'chk_…';
      saveBtn.querySelector('span').textContent = 'Добавить и проверить связь';
      cancelBtn.style.display = 'none';
      render();
    }

    function startEdit(c) {
      editId = c.id;
      nameEl.value = c.name;
      addrEl.value = c.address;
      keyEl.value = '';
      keyEl.placeholder = 'Пусто — оставить текущий';
      $('chkFormTitle').textContent = 'Изменить чекер «' + c.name + '»';
      $('chkKeyHint').textContent = '(сейчас ' + c.key_hint + ')';
      saveBtn.querySelector('span').textContent = 'Сохранить';
      cancelBtn.style.display = '';
      render();
      nameEl.focus();
    }

    function upsert(item) {
      const i = items.findIndex(x => x.id === item.id);
      if (i >= 0) items[i] = item; else items.push(item);
    }

    async function load() {
      try {
        items = (await api('')).checkers || [];
      } catch (e) {
        toast('Чекеры: ' + e.message, true);
      }
      render();
    }

    async function health(id) {
      busy.add(id); render();
      try {
        const { item } = await api(`/${id}/health`, 'POST');
        upsert(item);
        if (!item.last_ok) toast(`${item.name}: ${item.last_info.error || 'нет связи'}`, true);
      } catch (e) { toast(e.message, true); }
      finally { busy.delete(id); render(); }
    }

    async function save() {
      const body = { name: nameEl.value.trim(), address: addrEl.value.trim(), api_key: keyEl.value.trim() };
      saveBtn.disabled = true;
      try {
        if (editId) {
          const current = items.find(x => x.id === editId);
          body.enabled = current ? current.enabled : true;
          const { item } = await api(`/${editId}`, 'PUT', body);
          upsert(item);
          const changedConn = body.api_key || (current && current.address !== item.address);
          resetForm();
          toast('Чекер сохранён');
          if (changedConn) health(item.id);
        } else {
          const { item } = await api('', 'POST', body);
          upsert(item);
          resetForm();
          if (item.last_ok) toast(`Чекер «${item.name}» добавлен · ${item.last_info.loc || ''} ${item.last_info.latency_ms ?? ''} мс`);
          else toast(`Чекер добавлен, но связи нет: ${item.last_info.error || ''}`, true);
        }
      } catch (e) { toast(e.message, true); }
      finally { saveBtn.disabled = false; }
    }

    async function toggle(c) {
      try {
        const { item } = await api(`/${c.id}`, 'PUT', { name: c.name, address: c.address, api_key: '', enabled: !c.enabled });
        upsert(item); render();
      } catch (e) { toast(e.message, true); }
    }

    async function remove(c) {
      if (!confirm(`Удалить чекер «${c.name}»? Сам сервер не затрагивается.`)) return;
      try {
        await api(`/${c.id}`, 'DELETE');
        items = items.filter(x => x.id !== c.id);
        if (editId === c.id) resetForm(); else render();
      } catch (e) { toast(e.message, true); }
    }

    listEl.addEventListener('click', e => {
      const btn = e.target.closest('button');
      if (!btn) return;
      const id = +(btn.dataset.chkHealth || btn.dataset.chkToggle || btn.dataset.chkEdit || btn.dataset.chkDel || 0);
      const c = items.find(x => x.id === id);
      if (!c) return;
      if (btn.dataset.chkHealth) health(id);
      else if (btn.dataset.chkToggle) toggle(c);
      else if (btn.dataset.chkEdit) startEdit(c);
      else if (btn.dataset.chkDel) remove(c);
    });
    $('chkInstallCopy')?.addEventListener('click', async () => {
      const text = $('chkInstallCmd').textContent.trim();
      try {
        await navigator.clipboard.writeText(text);
      } catch (_) {
        const ta = document.createElement('textarea');
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      toast('Команда скопирована');
    });
    saveBtn.addEventListener('click', save);
    cancelBtn.addEventListener('click', resetForm);
    $('chkForm').addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); save(); }
    });

    load();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
