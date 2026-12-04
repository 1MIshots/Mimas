(() => {
  const root = document.getElementById('rwSquadsRoot');
  const dataEl = document.getElementById('rwSquadsData');
  if (!root || !dataEl) return;

  const $ = (id) => document.getElementById(id);
  let catalog = {};
  try { catalog = JSON.parse(dataEl.textContent || '{}'); } catch (_) { catalog = {}; }

  const squads = Array.isArray(catalog.squads) ? catalog.squads : [];
  const profiles = Array.isArray(catalog.profiles) ? catalog.profiles : [];
  const groups = Array.isArray(catalog.groups) ? catalog.groups : [];

  const createUrl = root.dataset.createUrl || '';
  const itemUrl = root.dataset.itemUrl || '';

  const CHIP = {
    renew: ['Продление', 'rws-chip-renew'],
    trial: ['Триал', 'rws-chip-trial'],
    traffic: ['Трафик', 'rws-chip-traffic'],
  };

  let groupMode = 'all';
  let query = '';
  let editingUuid = '';
  const selected = new Set();

  const icons = () => {
    if (window.lucide && typeof lucide.createIcons === 'function') {
      try { lucide.createIcons(); } catch (_) {}
    }
  };

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));

  const ru = (n, one, few, many) => {
    const n10 = n % 10;
    const n100 = n % 100;
    if (n10 === 1 && n100 !== 11) return one;
    if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
    return many;
  };

  const norm = (s) => String(s || '').trim().toLowerCase();

  const groupIdsOf = (uuid) => {
    const id = norm(uuid);
    return groups
      .filter((g) => (g.uuids || []).some((u) => norm(u) === id))
      .map((g) => g.id);
  };

  const visibleSquads = () => {
    const q = norm(query);
    return squads.filter((sq) => {
      const ids = groupIdsOf(sq.uuid);
      if (groupMode !== 'all' && !ids.includes(groupMode)) return false;
      if (!q) return true;
      const hay = [
        sq.name,
        ...(sq.inbounds || []).map((ib) => `${ib.tag || ''} ${ib.type || ''}`),
      ].join(' ').toLowerCase();
      return hay.includes(q);
    });
  };

  const renderTabs = () => {
    const box = $('rwsGroupTabs');
    if (!box) return;
    const items = [{ id: 'all', label: 'Все сквады' }, ...groups.map((g) => ({ id: g.id, label: g.label }))];
    box.innerHTML = '';
    items.forEach((item) => {
      const count = item.id === 'all'
        ? squads.length
        : squads.filter((sq) => groupIdsOf(sq.uuid).includes(item.id)).length;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'rw-tab tw-btn tw-btn-sm' + (groupMode === item.id ? ' rw-tab-active' : '');
      btn.textContent = `${item.label} · ${count}`;
      btn.addEventListener('click', () => {
        groupMode = item.id;
        renderTabs();
        renderCards();
      });
      box.appendChild(btn);
    });
  };

  const renderCards = () => {
    const box = $('rwsCards');
    const empty = $('rwsEmpty');
    const list = visibleSquads();
    box.innerHTML = '';
    if (!list.length) {
      empty.classList.remove('hidden');
      empty.textContent = squads.length
        ? 'В этой группе сквадов нет. UUID задаются в Remnawave → Настройки.'
        : 'Сквадов пока нет. Создайте первый.';
      return;
    }
    empty.classList.add('hidden');
    list.forEach((sq) => {
      const ids = groupIdsOf(sq.uuid);
      const chips = ids.map((id) => {
        const meta = CHIP[id];
        const full = (groups.find((g) => g.id === id) || {}).label || '';
        if (!meta) return '';
        return `<span class="rws-chip ${meta[1]}" title="${esc(full)}">${esc(meta[0])}</span>`;
      }).join('');
      const tags = (sq.inbounds || []).slice(0, 6).map((ib) => (
        `<span class="rws-tag" title="${esc(ib.tag)}">${esc(ib.tag || ib.type || 'inbound')}</span>`
      )).join('');
      const more = (sq.inbounds || []).length > 6
        ? `<span class="rws-tag">+${(sq.inbounds || []).length - 6}</span>`
        : '';
      const members = Number(sq.membersCount) || 0;
      const inbounds = Number(sq.inboundsCount) || (sq.inbounds || []).length;
      const card = document.createElement('article');
      card.className = 'rws-card tw-card';
      card.innerHTML = `
        <div class="rws-card-head">
          <div class="min-w-0">
            <div class="rws-card-name" title="${esc(sq.name)}">${esc(sq.name || '—')}</div>
          </div>
          <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-edit="${esc(sq.uuid)}">Изменить</button>
        </div>
        ${chips ? `<div class="rws-chips">${chips}</div>` : ''}
        <div class="rws-stats">
          <div class="rws-stat"><b>${inbounds}</b><span>${ru(inbounds, 'инбаунд', 'инбаунда', 'инбаундов')}</span></div>
          <div class="rws-stat"><b>${members}</b><span>${ru(members, 'клиент', 'клиента', 'клиентов')}</span></div>
        </div>
        ${(tags || more) ? `<div class="rws-tags">${tags}${more}</div>` : '<div class="text-[12px] tw-text-muted2">Инбаунды не выбраны</div>'}
      `;
      box.appendChild(card);
    });
    icons();
  };

  const profileState = (profile) => {
    const ids = (profile.inbounds || []).map((ib) => ib.uuid).filter(Boolean);
    const on = ids.filter((id) => selected.has(id)).length;
    return { ids, on, all: ids.length > 0 && on === ids.length, some: on > 0 && on < ids.length };
  };

  const syncProfileBox = (box, profile) => {
    const state = profileState(profile);
    box.checked = state.all;
    box.indeterminate = state.some;
  };

  const renderProfiles = () => {
    const box = $('rwsProfiles');
    const q = norm($('rwsInboundSearch').value);
    box.innerHTML = '';
    let shown = 0;
    profiles.forEach((profile) => {
      const inbounds = (profile.inbounds || []).filter((ib) => {
        if (!q) return true;
        const hay = `${profile.name || ''} ${ib.tag || ''} ${ib.type || ''} ${ib.network || ''}`.toLowerCase();
        return hay.includes(q);
      });
      if (!inbounds.length) return;
      shown += 1;
      const wrap = document.createElement('div');
      wrap.className = 'rws-profile';
      const head = document.createElement('label');
      head.className = 'rws-profile-head';
      const boxIn = document.createElement('input');
      boxIn.type = 'checkbox';
      boxIn.dataset.profile = profile.uuid;
      syncProfileBox(boxIn, profile);
      head.appendChild(boxIn);
      const title = document.createElement('span');
      title.textContent = profile.name || 'Профиль';
      head.appendChild(title);
      wrap.appendChild(head);

      const list = document.createElement('div');
      list.className = 'rws-inbounds';
      inbounds.forEach((ib) => {
        const row = document.createElement('label');
        row.className = 'rws-inbound';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.dataset.inbound = ib.uuid;
        cb.checked = selected.has(ib.uuid);
        const tag = document.createElement('span');
        tag.className = 'rws-ib-tag';
        tag.textContent = ib.tag || ib.uuid;
        const meta = document.createElement('span');
        meta.className = 'rws-ib-meta';
        const bits = [ib.type, ib.network, ib.security, ib.port ? String(ib.port) : ''].filter(Boolean);
        meta.textContent = bits.join(' · ');
        row.append(cb, tag, meta);
        list.appendChild(row);
      });
      wrap.appendChild(list);
      box.appendChild(wrap);

      boxIn.addEventListener('change', () => {
        (profile.inbounds || []).forEach((ib) => {
          if (!ib.uuid) return;
          if (boxIn.checked) selected.add(ib.uuid);
          else selected.delete(ib.uuid);
        });
        renderProfiles();
        refreshSaveLabel();
      });
    });
    box.querySelectorAll('input[data-inbound]').forEach((cb) => {
      cb.addEventListener('change', () => {
        if (cb.checked) selected.add(cb.dataset.inbound);
        else selected.delete(cb.dataset.inbound);
        const profile = profiles.find((p) => (p.inbounds || []).some((ib) => ib.uuid === cb.dataset.inbound));
        const head = cb.closest('.rws-profile')?.querySelector('input[data-profile]');
        if (profile && head) syncProfileBox(head, profile);
        refreshSaveLabel();
      });
    });
    if (!shown) {
      box.innerHTML = '<div class="text-[13px] tw-text-muted2">Профили не найдены</div>';
    }
  };

  const refreshSaveLabel = () => {
    const n = selected.size;
    const verb = editingUuid ? 'Сохранить' : 'Создать';
    $('rwsSave').textContent = n
      ? `${verb} · ${n} ${ru(n, 'инбаунд', 'инбаунда', 'инбаундов')}`
      : verb;
  };

  const showError = (text) => {
    const el = $('rwsError');
    if (!text) {
      el.classList.add('hidden');
      el.textContent = '';
      return;
    }
    el.textContent = text;
    el.classList.remove('hidden');
  };

  const openEditor = (squad) => {
    editingUuid = squad ? squad.uuid : '';
    selected.clear();
    (squad?.inbounds || []).forEach((ib) => { if (ib.uuid) selected.add(ib.uuid); });
    $('rwsTitle').textContent = squad ? 'Инбаунды сквада' : 'Новый сквад';
    $('rwsName').value = squad ? (squad.name || '') : '';
    $('rwsInboundSearch').value = '';
    showError('');
    renderProfiles();
    refreshSaveLabel();
    $('rwsModal').classList.add('is-open');
    $('rwsName').focus();
    icons();
  };

  const closeEditor = () => {
    $('rwsModal').classList.remove('is-open');
    editingUuid = '';
  };

  const upsert = (squad) => {
    const idx = squads.findIndex((sq) => sq.uuid === squad.uuid);
    if (idx >= 0) squads[idx] = squad;
    else squads.push(squad);
    squads.sort((a, b) => (a.viewPosition - b.viewPosition) || String(a.name).localeCompare(String(b.name)));
    renderTabs();
    renderCards();
  };

  const save = async () => {
    const name = $('rwsName').value.trim();
    showError('');
    if (name.length < 2 || name.length > 30 || !/^[A-Za-z0-9_ -]+$/.test(name)) {
      showError('Имя: 2–30 символов, латиница, цифры, пробел, _ и -');
      return;
    }
    const btn = $('rwsSave');
    btn.disabled = true;
    try {
      const url = editingUuid ? itemUrl.replace('__UUID__', encodeURIComponent(editingUuid)) : createUrl;
      const resp = await fetch(url, {
        method: editingUuid ? 'PATCH' : 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({ name, inboundUuids: Array.from(selected) }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) {
        showError(data.error || 'Не удалось сохранить сквад');
        return;
      }
      if (data.squad) upsert(data.squad);
      closeEditor();
    } catch (e) {
      showError('Сеть недоступна');
    } finally {
      btn.disabled = false;
    }
  };

  $('rwsCreate').addEventListener('click', () => openEditor(null));
  $('rwsCancel').addEventListener('click', closeEditor);
  $('rwsClose').addEventListener('click', closeEditor);
  $('rwsSave').addEventListener('click', save);
  $('rwsForm').addEventListener('submit', (e) => { e.preventDefault(); save(); });
  $('rwsSearch').addEventListener('input', (e) => {
    query = e.target.value || '';
    renderCards();
  });
  $('rwsInboundSearch').addEventListener('input', renderProfiles);
  $('rwsCards').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-edit]');
    if (!btn) return;
    const squad = squads.find((sq) => sq.uuid === btn.dataset.edit);
    if (squad) openEditor(squad);
  });
  $('rwsModal').addEventListener('click', (e) => {
    if (e.target === $('rwsModal')) closeEditor();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && $('rwsModal').classList.contains('is-open')) closeEditor();
  });

  renderTabs();
  renderCards();
  icons();
})();
