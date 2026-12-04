(function () {
  const dataEl = document.getElementById('rwHostsData');
  const root = document.getElementById('rwHostsRoot');
  if (!dataEl || !root) return;

  const catalog = JSON.parse(dataEl.textContent || '{}');
  let hosts = Array.isArray(catalog.hosts) ? catalog.hosts.slice() : [];
  const profiles = Array.isArray(catalog.profiles) ? catalog.profiles : [];
  const nodes = Array.isArray(catalog.nodes) ? catalog.nodes : [];
  const squads = Array.isArray(catalog.squads) ? catalog.squads : [];
  const xrayTemplates = Array.isArray(catalog.xrayTemplates) ? catalog.xrayTemplates : [];
  const squadGroups = Array.isArray(catalog.squadGroups) ? catalog.squadGroups : [];
  let viewMode = 'visible';
  let squadMode = 'all';
  const subs = [
    ['XRAY_JSON', 'Xray JSON'],
    ['XRAY_BASE64', 'Xray Base64'],
    ['MIHOMO', 'Mihomo'],
    ['STASH', 'Stash'],
    ['CLASH', 'Clash'],
    ['SINGBOX', 'Sing-box'],
  ];

  const $ = (id) => document.getElementById(id);
  const modal = $('rwhModal');
  const form = $('rwhForm');
  let editing = null;
  let suppressPort = false;
  let addrLock = false;
  let remarkTouched = false;
  let nameMode = 'country';
  let addrNodeId = '';
  let geoSeq = 0;
  let geoTimer = null;
  let geoLastIp = '';
  let orderBusy = false;
  let hostSortables = [];
  const selected = new Set();

  function icons() {
    if (window.lucide && typeof lucide.createIcons === 'function') {
      try { lucide.createIcons(); } catch (_) {}
    }
  }

  function profileOf(uuid) {
    return profiles.find((p) => p.uuid === uuid) || null;
  }

  function inboundOf(profile, uuid) {
    return (profile && profile.inbounds || []).find((ib) => ib.uuid === uuid) || null;
  }

  function hostInbound(host) {
    const inbound = (host && host.inbound) || {};
    const profileUuid = inbound.configProfileUuid || inbound.config_profile_uuid || '';
    const inboundUuid = inbound.configProfileInboundUuid || inbound.config_profile_inbound_uuid || '';
    const profile = profileOf(profileUuid);
    return {
      profileUuid,
      inboundUuid,
      profileName: profile ? profile.name : '',
      inbound: inboundOf(profile, inboundUuid),
    };
  }

  function nodeById(uuid) {
    return nodes.find((n) => n.uuid === uuid) || null;
  }

  function nodeLabel(host) {
    const ids = host.nodes || [];
    if (!ids.length) return '—';
    const names = ids.map((id) => {
      const node = nodeById(id);
      return node ? node.name : id.slice(0, 8);
    });
    if (names.length <= 2) return names.join(', ');
    return names.slice(0, 2).join(', ') + ' +' + (names.length - 2);
  }

  function sortHosts() {
    hosts.sort((a, b) => {
      const pa = Number(a.viewPosition || 0);
      const pb = Number(b.viewPosition || 0);
      if (pa !== pb) return pa - pb;
      return String(a.remark || '').localeCompare(String(b.remark || ''), 'ru');
    });
  }

  function lead(shownCount) {
    if (viewMode === 'xray') {
      $('rwhLead').textContent = 'Виртуальные хосты и outbound proxy, под каждым — его injectHosts.';
      return;
    }
    const n = hosts.length;
    const mod10 = n % 10;
    const mod100 = n % 100;
    let word = 'хостов';
    if (mod10 === 1 && mod100 !== 11) word = 'хост';
    else if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) word = 'хоста';
    const tail = viewMode === 'visible'
      ? ' Сейчас видны только включённые и не скрытые. Порядок — за «≡» или стрелками.'
      : ' Порядок в подписке меняется перетаскиванием за «≡» или стрелками.';
    $('rwhLead').textContent = n
      ? n + ' ' + word + '.' + tail + (shownCount != null && shownCount !== n ? ' В списке ' + shownCount + '.' : '')
      : 'Адреса, которые попадают в подписку.';
  }

  function searchQuery() {
    return ($('rwhSearch').value || '').trim().toLowerCase();
  }

  function hostMatchesQuery(host, q) {
    if (!q) return true;
    const meta = hostInbound(host);
    const blob = [
      host.remark, host.address, host.port,
      (host.tags || []).join(' '),
      meta.profileName,
      meta.inbound ? (meta.inbound.tag || meta.inbound.type) : '',
      nodeLabel(host),
    ].join(' ').toLowerCase();
    return blob.includes(q);
  }

  function hostInboundId(host) {
    const inbound = (host && host.inbound) || {};
    return String(inbound.configProfileInboundUuid || inbound.config_profile_inbound_uuid || '');
  }

  function inboundSet(mode) {
    if (!mode || mode === 'all') return null;
    const group = squadGroups.find((item) => item.id === mode);
    const set = new Set();
    ((group && group.squads) || []).forEach((squad) => {
      (squad.inboundUuids || []).forEach((id) => {
        if (id) set.add(String(id));
      });
    });
    return set;
  }

  function inSquad(host, mode) {
    const set = inboundSet(mode);
    if (!set) return true;
    const id = hostInboundId(host);
    return !!(id && set.has(id));
  }

  function hostVisibleInSub(host) {
    return !host.isHidden && !host.isDisabled;
  }

  function shownHosts() {
    const q = searchQuery();
    return hosts.filter((host) => {
      if (viewMode === 'visible' && !hostVisibleInSub(host)) return false;
      if (!inSquad(host, squadMode)) return false;
      return hostMatchesQuery(host, q);
    });
  }

  function reorderShown(oldIndex, newIndex) {
    if (orderBusy) return;
    const shown = shownHosts();
    if (
      oldIndex < 0 || newIndex < 0
      || oldIndex >= shown.length || newIndex >= shown.length
      || oldIndex === newIndex
    ) return;
    orderBusy = true;
    const snapshot = hosts.map((host) => ({ uuid: host.uuid, viewPosition: host.viewPosition }));
    const nextShown = shown.slice();
    const [item] = nextShown.splice(oldIndex, 1);
    nextShown.splice(newIndex, 0, item);
    const queue = nextShown.slice();
    const shownIds = new Set(shown.map((host) => host.uuid));
    hosts = hosts.map((host) => (shownIds.has(host.uuid) ? queue.shift() : host));
    hosts.forEach((host, index) => { host.viewPosition = index; });
    render();
    persistOrder(snapshot);
  }

  function moveShown(uuid, dir) {
    const shown = shownHosts();
    const vis = shown.findIndex((host) => host.uuid === uuid);
    if (vis < 0) return;
    reorderShown(vis, vis + dir);
  }

  function restoreOrder(snapshot) {
    const byId = new Map(hosts.map((host) => [host.uuid, host]));
    hosts = snapshot.map((item) => byId.get(item.uuid)).filter(Boolean);
    snapshot.forEach((item) => {
      const host = byId.get(item.uuid);
      if (host) host.viewPosition = item.viewPosition;
    });
    render();
  }

  async function persistOrder(snapshot) {
    try {
      const resp = await fetch(root.dataset.reorderUrl, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ uuids: hosts.map((host) => host.uuid) }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Не удалось сохранить порядок');
    } catch (e) {
      restoreOrder(snapshot);
      if (window.adminToast) window.adminToast(e.message || 'Ошибка порядка', 'error');
    } finally {
      orderBusy = false;
      render();
    }
  }

  function clearHostTextSelection() {
    const sel = window.getSelection && window.getSelection();
    if (sel && sel.removeAllRanges) sel.removeAllRanges();
  }

  function blockHostSelect(e) {
    e.preventDefault();
    clearHostTextSelection();
  }

  function hostCoarsePointer() {
    return window.matchMedia('(pointer: coarse)').matches;
  }

  function beginHostDrag() {
    document.body.classList.add('rwh-sorting');
    document.addEventListener('selectstart', blockHostSelect);
    clearHostTextSelection();
  }

  function endHostDrag() {
    document.body.classList.remove('rwh-sorting');
    document.removeEventListener('selectstart', blockHostSelect);
    clearHostTextSelection();
  }

  function mountHostSortable() {
    endHostDrag();
    hostSortables.forEach((inst) => {
      try { inst.destroy(); } catch (_) {}
    });
    hostSortables = [];
    if (viewMode === 'xray' || typeof Sortable === 'undefined') return;
    const body = $('rwhBody');
    const base = {
      handle: '.rwh-grip',
      animation: 150,
      direction: 'vertical',
      ghostClass: 'rwh-row-ghost',
      dragClass: 'rwh-row-drag',
      chosenClass: 'rwh-row-chosen',
      forceFallback: true,
      fallbackOnBody: true,
      fallbackClass: 'rwh-sort-float',
      scroll: true,
      bubbleScroll: true,
      scrollSensitivity: 80,
      disabled: orderBusy,
      onChoose: beginHostDrag,
      onStart: beginHostDrag,
      onUnchoose: endHostDrag,
      onMove: clearHostTextSelection,
      onEnd(evt) {
        endHostDrag();
        const from = evt.oldDraggableIndex != null ? evt.oldDraggableIndex : evt.oldIndex;
        const to = evt.newDraggableIndex != null ? evt.newDraggableIndex : evt.newIndex;
        if (from == null || to == null || from === to) return;
        queueMicrotask(() => reorderShown(from, to));
      },
    };
    const cards = $('rwhCards');
    if (body && !hostCoarsePointer()) {
      hostSortables.push(new Sortable(body, Object.assign({ draggable: 'tr[data-rwh-item]' }, base)));
    }
    if (cards) {
      hostSortables.push(new Sortable(cards, Object.assign({}, base, {
        draggable: '.rwh-card[data-rwh-item]',
        fallbackClass: 'rwh-card-float',
        fallbackTolerance: 3,
        scrollSensitivity: 96,
        scrollSpeed: 14,
        onChoose() {
          beginHostDrag();
          if (navigator.vibrate) navigator.vibrate(12);
        },
      })));
    }
  }

  function orderControls(host, index, total) {
    const orderBox = document.createElement('div');
    orderBox.className = 'rwh-order';
    const grip = document.createElement('span');
    grip.className = 'rwh-grip';
    grip.dataset.rwhDrag = '1';
    grip.title = 'Перетащите для изменения порядка';
    grip.innerHTML = '<i data-lucide="grip-vertical" class="w-3.5 h-3.5"></i>';
    const up = document.createElement('button');
    up.type = 'button';
    up.className = 'tw-btn tw-btn-ghost tw-btn-icon-sm rwh-arrow';
    up.title = 'Выше';
    up.disabled = orderBusy || index === 0;
    up.innerHTML = '<i data-lucide="chevron-up" class="w-3.5 h-3.5"></i>';
    up.addEventListener('click', () => moveShown(host.uuid, -1));
    const down = document.createElement('button');
    down.type = 'button';
    down.className = 'tw-btn tw-btn-ghost tw-btn-icon-sm rwh-arrow';
    down.title = 'Ниже';
    down.disabled = orderBusy || index === total - 1;
    down.innerHTML = '<i data-lucide="chevron-down" class="w-3.5 h-3.5"></i>';
    down.addEventListener('click', () => moveShown(host.uuid, 1));
    orderBox.append(grip, up, down);
    return orderBox;
  }

  function nameBlock(host) {
    const wrap = document.createElement('div');
    wrap.className = 'min-w-0';
    const nameLine = document.createElement('div');
    nameLine.className = 'rwh-name-line';
    const nameStrong = document.createElement('span');
    nameStrong.className = 'font-medium';
    nameStrong.textContent = host.remark || '—';
    nameLine.appendChild(nameStrong);
    roleBadges(host).forEach((chip) => nameLine.appendChild(chip));
    wrap.appendChild(nameLine);
    if (host.uuid) {
      const uuidBtn = document.createElement('button');
      uuidBtn.type = 'button';
      uuidBtn.className = 'rwh-uuid';
      uuidBtn.textContent = host.uuid;
      uuidBtn.title = 'Копировать UUID';
      uuidBtn.addEventListener('click', () => copyText(host.uuid));
      wrap.appendChild(uuidBtn);
    }
    return wrap;
  }

  function statusBadges(host) {
    const box = document.createElement('div');
    box.className = 'rwh-status';
    if (!host.isDisabled && !host.isHidden) box.appendChild(badge('В подписке', 'rwh-badge-live'));
    if (host.isHidden) box.appendChild(badge('Скрыт', 'rwh-badge-hide'));
    if (host.isDisabled) box.appendChild(badge('Выкл', 'rwh-badge-off'));
    return box;
  }

  function actionButtons(host, wide) {
    const act = document.createElement('div');
    act.className = wide ? 'rwh-card-actions' : 'rwh-actions';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tw-btn tw-btn-secondary tw-btn-sm';
    btn.textContent = 'Изменить';
    btn.addEventListener('click', () => openEditor(host));
    const dup = document.createElement('button');
    dup.type = 'button';
    dup.className = 'tw-btn tw-btn-ghost tw-btn-sm';
    dup.textContent = 'Дублировать';
    dup.addEventListener('click', () => openEditor(host, { asNew: true }));
    act.append(btn, dup);
    return act;
  }

  function hostFacts(host) {
    const meta = hostInbound(host);
    const inboundText = meta.inbound
      ? (meta.inbound.tag || meta.inbound.type || 'инбаунд')
      : '—';
    return {
      address: (host.address || '—') + (host.port ? ':' + host.port : ''),
      profile: (meta.profileName || '—') + ' · ' + inboundText,
      nodes: nodeLabel(host),
      nodesTitle: (host.nodes || []).map((id) => {
        const node = nodeById(id);
        return node ? (node.name + (node.address ? ' · ' + node.address : '')) : id;
      }).join('\n'),
    };
  }

  function templateOfHost(host) {
    return xrayTemplateOf(host && host.xrayJsonTemplateUuid);
  }

  function isXrayParent(host) {
    const tpl = templateOfHost(host);
    if (!tpl) return false;
    if (tpl.addVirtualHostAsOutbound) return true;
    return !!(tpl.injectHosts && tpl.injectHosts.length);
  }

  function childrenOf(parent) {
    const tpl = templateOfHost(parent);
    if (!tpl) return [];
    const seen = new Set();
    const list = [];
    hosts.forEach((host) => {
      if (!host.uuid || host.uuid === parent.uuid || seen.has(host.uuid)) return;
      const ok = (tpl.injectHosts || []).some((group) => {
        if (!matchesSelectFrom(host, group.selectFrom)) return false;
        if (group.type === 'sameTagAsRecipient') return matchesSelector(host, group, parent);
        return matchesSelector(host, group, null);
      });
      if (!ok) return;
      seen.add(host.uuid);
      list.push(host);
    });
    const order = [];
    (tpl.injectHosts || []).forEach((group) => {
      if (group.type !== 'uuids') return;
      (group.values || []).forEach((id) => {
        if (id && !order.includes(id)) order.push(id);
      });
    });
    list.sort((a, b) => {
      const ia = order.indexOf(a.uuid);
      const ib = order.indexOf(b.uuid);
      if (ia >= 0 || ib >= 0) {
        if (ia < 0) return 1;
        if (ib < 0) return -1;
        return ia - ib;
      }
      return Number(a.viewPosition || 0) - Number(b.viewPosition || 0);
    });
    return list;
  }

  function xrayGroups() {
    const q = searchQuery();
    const groups = [];
    hosts.forEach((parent) => {
      if (!isXrayParent(parent) || !inSquad(parent, squadMode)) return;
      const kids = childrenOf(parent).filter((child) => inSquad(child, squadMode));
      if (!q) {
        groups.push({ parent: parent, children: kids });
        return;
      }
      const parentHit = hostMatchesQuery(parent, q);
      const childHits = kids.filter((child) => hostMatchesQuery(child, q));
      if (!parentHit && !childHits.length) return;
      groups.push({ parent: parent, children: parentHit ? kids : childHits });
    });
    return groups;
  }

  function tabButton(attr, id, label, count, active, title) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'rw-tab tw-btn tw-btn-sm' + (active ? ' rw-tab-active' : '');
    btn.dataset[attr] = id;
    if (title) btn.title = title;
    btn.append(document.createTextNode(label));
    const n = document.createElement('span');
    n.className = 'ml-1 text-[10.5px] opacity-70';
    n.textContent = String(count);
    btn.appendChild(n);
    return btn;
  }

  function viewCount(mode) {
    if (mode === 'xray') return xrayGroups().length;
    return hosts.filter((host) => {
      if (!inSquad(host, squadMode)) return false;
      if (mode === 'visible') return hostVisibleInSub(host);
      return true;
    }).length;
  }

  function squadCount(mode) {
    const saved = squadMode;
    squadMode = mode;
    let n;
    if (viewMode === 'xray') n = xrayGroups().reduce((sum, group) => sum + 1 + group.children.length, 0);
    else if (viewMode === 'visible') n = hosts.filter((host) => hostVisibleInSub(host) && inSquad(host, mode)).length;
    else n = hosts.filter((host) => inSquad(host, mode)).length;
    squadMode = saved;
    return n;
  }

  function squadTitle(group) {
    const names = ((group && group.squads) || []).map((squad) => squad.name).filter(Boolean);
    if (!names.length) return 'В настройках Remnawave сквады не заданы';
    return names.join(', ');
  }

  function paintTabs() {
    const view = $('rwhViewTabs');
    const squad = $('rwhSquadTabs');
    if (view) {
      view.replaceChildren(
        tabButton('view', 'visible', 'Видимые в подписке', viewCount('visible'), viewMode === 'visible'),
        tabButton('view', 'all', 'Все хосты', viewCount('all'), viewMode === 'all'),
        tabButton('view', 'xray', 'Xray JSON Advanced', viewCount('xray'), viewMode === 'xray'),
      );
    }
    if (squad) {
      const buttons = [tabButton('squad', 'all', 'Все', squadCount('all'), squadMode === 'all', 'Без фильтра по скваду')];
      squadGroups.forEach((group) => {
        buttons.push(tabButton('squad', group.id, group.label, squadCount(group.id), squadMode === group.id, squadTitle(group)));
      });
      squad.replaceChildren(...buttons);
    }
    const orderHead = document.querySelector('.rwh-order-col');
    if (orderHead) orderHead.textContent = viewMode === 'xray' ? '' : 'Порядок';
  }

  function emptyText() {
    if (searchQuery()) return 'Ничего не найдено';
    if (viewMode === 'xray') return 'Нет виртуальных хостов и outbound proxy в этом фильтре';
    if (squadMode !== 'all') {
      const group = squadGroups.find((item) => item.id === squadMode);
      if (group && !(group.squads || []).length) return 'Для этой группы сквады не заданы в настройках Remnawave';
      return 'В этой группе сквадов нет таких хостов';
    }
    if (viewMode === 'visible') return 'Нет хостов, видимых в подписке';
    return 'Хостов пока нет';
  }

  function buildRow(host, index, total, opts) {
    const nested = !!(opts && opts.nested);
    const reorder = !(opts && opts.reorder === false);
    const facts = hostFacts(host);
    const tr = document.createElement('tr');
    tr.dataset.uuid = host.uuid || '';
    if (reorder) tr.dataset.rwhItem = '1';
    if (nested) tr.classList.add('rwh-xray-child');
    if (host.isDisabled) tr.classList.add('rwh-off');
    const pick = document.createElement('td');
    pick.className = 'rwh-pick-col';
    pick.appendChild(pickControl(host));
    tr.appendChild(pick);
    if (selected.has(host.uuid)) tr.classList.add('is-picked');
    const order = document.createElement('td');
    if (reorder) order.appendChild(orderControls(host, index, total));
    tr.appendChild(order);
    const nameCell = document.createElement('td');
    nameCell.appendChild(nameCellContent(host, nested));
    tr.appendChild(nameCell);
    const addr = document.createElement('td');
    addr.className = 'rwh-addr';
    addr.textContent = facts.address;
    tr.appendChild(addr);
    const prof = document.createElement('td');
    prof.textContent = facts.profile;
    tr.appendChild(prof);
    const nd = document.createElement('td');
    nd.textContent = facts.nodes;
    nd.title = facts.nodesTitle;
    tr.appendChild(nd);
    const st = document.createElement('td');
    st.appendChild(statusBadges(host));
    tr.appendChild(st);
    const act = document.createElement('td');
    act.appendChild(actionButtons(host, false));
    tr.appendChild(act);
    return tr;
  }

  function buildCard(host, index, total, opts) {
    const nested = !!(opts && opts.nested);
    const reorder = !(opts && opts.reorder === false);
    const facts = hostFacts(host);
    const card = document.createElement('article');
    card.className = 'rwh-card' + (host.isDisabled ? ' is-off' : '') + (nested ? ' is-nested' : '');
    card.dataset.uuid = host.uuid || '';
    if (reorder) card.dataset.rwhItem = '1';
    if (selected.has(host.uuid)) card.classList.add('is-picked');
    const head = document.createElement('div');
    head.className = 'rwh-card-head';
    head.appendChild(pickControl(host));
    head.appendChild(nameCellContent(host, nested));
    if (reorder) {
      const pos = document.createElement('button');
      pos.type = 'button';
      pos.className = 'rwh-card-pos';
      pos.textContent = String(index + 1);
      pos.title = 'Переместить';
      pos.disabled = orderBusy;
      pos.addEventListener('click', () => openMove(host.uuid));
      const grip = document.createElement('span');
      grip.className = 'rwh-grip';
      grip.setAttribute('aria-label', 'Перетащить');
      grip.innerHTML = '<i data-lucide="grip-vertical" class="w-4 h-4"></i>';
      head.append(pos, grip);
    }
    const addr = document.createElement('div');
    addr.className = 'rwh-card-addr rwh-addr';
    addr.textContent = facts.address;
    const sub = document.createElement('div');
    sub.className = 'rwh-card-sub';
    sub.textContent = facts.profile + ' · ' + facts.nodes;
    sub.title = facts.nodesTitle;
    const foot = document.createElement('div');
    foot.className = 'rwh-card-foot';
    foot.append(statusBadges(host), cardActions(host));
    card.append(head, addr, sub, foot);
    return card;
  }

  function cardActions(host) {
    const box = document.createElement('div');
    box.className = 'rwh-card-actions';
    [
      ['pencil', 'Изменить', () => openEditor(host)],
      ['copy', 'Дублировать', () => openEditor(host, { asNew: true })],
    ].forEach(([icon, title, fn]) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'tw-btn tw-btn-ghost tw-btn-icon-sm';
      btn.title = title;
      btn.setAttribute('aria-label', title);
      btn.innerHTML = `<i data-lucide="${icon}" class="w-4 h-4"></i>`;
      btn.addEventListener('click', fn);
      box.appendChild(btn);
    });
    return box;
  }

  let moveUuid = null;

  function openMove(uuid) {
    const shown = shownHosts();
    const index = shown.findIndex((host) => host.uuid === uuid);
    if (index < 0 || orderBusy) return;
    moveUuid = uuid;
    const host = shown[index];
    $('rwhMoveTitle').textContent = host.remark || 'Хост';
    $('rwhMoveLead').textContent = `Позиция ${index + 1} из ${shown.length}`;
    const pos = $('rwhMovePos');
    pos.max = String(shown.length);
    pos.value = String(index + 1);
    const filtered = shown.length !== hosts.length;
    $('rwhMoveHint').textContent = filtered
      ? 'Номер считается среди показанных хостов, остальные остаются на своих местах.'
      : 'Порядок сразу сохраняется в Remnawave.';
    document.querySelectorAll('#rwhMoveModal [data-move]').forEach((btn) => {
      const atTop = btn.dataset.move === 'first' || btn.dataset.move === 'up';
      btn.disabled = atTop ? index === 0 : index === shown.length - 1;
    });
    const box = $('rwhMoveModal');
    box.classList.add('is-open');
    box.setAttribute('aria-hidden', 'false');
  }

  function closeMove() {
    const box = $('rwhMoveModal');
    box.classList.remove('is-open');
    box.setAttribute('aria-hidden', 'true');
    moveUuid = null;
  }

  function applyMove(target) {
    const shown = shownHosts();
    const from = shown.findIndex((host) => host.uuid === moveUuid);
    closeMove();
    if (from < 0) return;
    let to = from;
    if (target === 'first') to = 0;
    else if (target === 'last') to = shown.length - 1;
    else if (target === 'up') to = from - 1;
    else if (target === 'down') to = from + 1;
    else to = Math.min(Math.max(Math.round(Number(target)) - 1, 0), shown.length - 1);
    if (Number.isFinite(to)) reorderShown(from, to);
  }

  function nameCellContent(host, nested) {
    const block = nameBlock(host);
    if (!nested) return block;
    const wrap = document.createElement('div');
    wrap.className = 'rwh-nest';
    const mark = document.createElement('span');
    mark.className = 'rwh-nest-mark';
    mark.setAttribute('aria-hidden', 'true');
    wrap.append(mark, block);
    return wrap;
  }

  function renderFlat(body, cards, rows) {
    rows.forEach((host, index) => {
      body.appendChild(buildRow(host, index, rows.length, null));
      if (cards) cards.appendChild(buildCard(host, index, rows.length, null));
    });
    return rows.length;
  }

  function renderXray(body, cards) {
    const groups = xrayGroups();
    groups.forEach((group) => {
      body.appendChild(buildRow(group.parent, 0, 1, { reorder: false }));
      group.children.forEach((child) => {
        body.appendChild(buildRow(child, 0, 1, { reorder: false, nested: true }));
      });
      if (!cards) return;
      const wrap = document.createElement('div');
      wrap.className = 'rwh-xray-group';
      wrap.appendChild(buildCard(group.parent, 0, 1, { reorder: false }));
      if (group.children.length) {
        const nest = document.createElement('div');
        nest.className = 'rwh-xray-children';
        group.children.forEach((child) => {
          nest.appendChild(buildCard(child, 0, 1, { reorder: false, nested: true }));
        });
        wrap.appendChild(nest);
      } else if (!searchQuery()) {
        const hint = document.createElement('div');
        hint.className = 'rwh-xray-empty';
        hint.textContent = 'injectHosts не найдены';
        wrap.appendChild(hint);
      }
      cards.appendChild(wrap);
    });
    return groups.length;
  }

  function render() {
    paintTabs();
    const body = $('rwhBody');
    const cards = $('rwhCards');
    body.replaceChildren();
    if (cards) cards.replaceChildren();
    const count = viewMode === 'xray'
      ? renderXray(body, cards)
      : renderFlat(body, cards, shownHosts());
    const empty = $('rwhEmpty');
    empty.textContent = emptyText();
    empty.classList.toggle('hidden', count > 0);
    lead(viewMode === 'xray' ? count : shownHosts().length);
    pruneSelected();
    paintSelection();
    icons();
    mountHostSortable();
  }

  function pickControl(host) {
    const label = document.createElement('label');
    label.className = 'rwh-pick';
    label.title = 'Выбрать';
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.className = 'rwh-pick-input';
    input.dataset.uuid = host.uuid || '';
    input.checked = selected.has(host.uuid);
    input.addEventListener('click', (e) => e.stopPropagation());
    input.addEventListener('change', () => {
      if (!host.uuid) return;
      if (input.checked) selected.add(host.uuid);
      else selected.delete(host.uuid);
      document.querySelectorAll('.rwh-pick-input').forEach((el) => {
        if (el.dataset.uuid === host.uuid) el.checked = input.checked;
      });
      paintSelection();
    });
    label.appendChild(input);
    return label;
  }

  function shownUuids() {
    return Array.from(document.querySelectorAll('#rwhBody tr[data-uuid]'))
      .map((el) => el.dataset.uuid)
      .filter(Boolean);
  }

  function pruneSelected() {
    const live = new Set(hosts.map((host) => host.uuid));
    Array.from(selected).forEach((id) => {
      if (!live.has(id)) selected.delete(id);
    });
  }

  function paintSelection() {
    const shown = shownUuids();
    const pickedShown = shown.filter((id) => selected.has(id)).length;
    const bar = $('rwhBulkBar');
    if (bar) bar.classList.toggle('hidden', selected.size === 0);
    const count = $('rwhBulkCount');
    if (count) count.textContent = 'Выбрано ' + selected.size;
    const all = $('rwhPickAll');
    if (all) {
      all.checked = shown.length > 0 && pickedShown === shown.length;
      all.indeterminate = pickedShown > 0 && pickedShown < shown.length;
    }
    document.querySelectorAll('#rwhBody tr[data-uuid], #rwhCards .rwh-card[data-uuid]').forEach((el) => {
      el.classList.toggle('is-picked', selected.has(el.dataset.uuid));
    });
  }

  function setShownSelected(on) {
    shownUuids().forEach((id) => {
      if (on) selected.add(id);
      else selected.delete(id);
    });
    document.querySelectorAll('.rwh-pick-input').forEach((input) => {
      const id = input.dataset.uuid;
      if (shownUuids().includes(id)) input.checked = !!on;
    });
    paintSelection();
  }

  function appendCell(tr, text, strong) {
    const td = document.createElement('td');
    if (strong) {
      const b = document.createElement('span');
      b.className = 'font-medium';
      b.textContent = text;
      td.appendChild(b);
    } else {
      td.textContent = text;
    }
    tr.appendChild(td);
  }

  function badge(text, cls) {
    const span = document.createElement('span');
    span.className = 'tw-chip ' + cls;
    span.textContent = text;
    return span;
  }

  function checkList(box, items, name) {
    box.replaceChildren();
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'rwh-empty';
      empty.textContent = 'Список пуст';
      box.appendChild(empty);
      return;
    }
    items.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'rwh-switch-row';
      if (name === 'rwh-node') row.dataset.node = item.value;
      const wrap = document.createElement('label');
      wrap.className = 'tw-switch';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.name = name;
      input.value = item.value;
      input.id = name + '-' + item.value;
      const track = document.createElement('span');
      track.className = 'track';
      const thumb = document.createElement('span');
      thumb.className = 'thumb';
      wrap.append(input, track, thumb);
      const text = document.createElement('div');
      text.className = 'rwh-switch-text';
      const title = document.createElement('label');
      title.className = 'rwh-switch-title';
      title.htmlFor = input.id;
      title.textContent = item.title;
      text.appendChild(title);
      if (item.sub) {
        const hint = document.createElement('div');
        hint.className = 'rwh-switch-hint';
        hint.textContent = item.sub;
        text.appendChild(hint);
      }
      row.append(wrap, text);
      box.appendChild(row);
    });
  }

  function checked(name) {
    return Array.from(document.querySelectorAll('input[name="' + name + '"]:checked')).map((el) => el.value);
  }

  function setChecked(name, values) {
    const set = new Set((values || []).map(String));
    document.querySelectorAll('input[name="' + name + '"]').forEach((el) => {
      el.checked = set.has(el.value);
    });
  }

  function fillAddrSource(selected) {
    const sel = $('rwhAddrSource');
    sel.replaceChildren();
    const custom = document.createElement('option');
    custom.value = '';
    custom.textContent = 'Свой адрес';
    sel.appendChild(custom);
    nodes.forEach((node) => {
      const opt = document.createElement('option');
      opt.value = node.uuid;
      opt.textContent = node.address ? (node.name + ' — ' + node.address) : (node.name + ' — нет адреса');
      opt.disabled = !node.address;
      sel.appendChild(opt);
    });
    sel.value = selected || '';
  }

  function xrayTemplateOf(uuid) {
    const id = String(uuid || '');
    if (!id) return null;
    return xrayTemplates.find((item) => item.uuid === id) || null;
  }

  const SELECT_FROM = { HIDDEN: 'скрытые', NOT_HIDDEN: 'видимые', ALL: 'все' };

  function hostTagList(host) {
    return (host && host.tags || []).map((tag) => String(tag || '').trim()).filter(Boolean);
  }

  function matchesSelectFrom(host, selectFrom) {
    const mode = selectFrom || 'HIDDEN';
    if (mode === 'ALL') return true;
    if (mode === 'NOT_HIDDEN') return !host.isHidden;
    return !!host.isHidden;
  }

  function matchesSelector(host, group, recipient) {
    const type = group.type || '';
    if (type === 'uuids') return (group.values || []).includes(String(host.uuid || ''));
    if (type === 'remarkRegex') {
      if (!group.pattern) return false;
      try { return new RegExp(group.pattern).test(String(host.remark || '')); }
      catch (_) { return false; }
    }
    if (type === 'tagRegex') {
      if (!group.pattern) return false;
      try {
        const re = new RegExp(group.pattern);
        return hostTagList(host).some((tag) => re.test(tag));
      } catch (_) { return false; }
    }
    if (type === 'sameTagAsRecipient') {
      if (!recipient || recipient.uuid === host.uuid) return false;
      const theirs = new Set(hostTagList(recipient));
      return hostTagList(host).some((tag) => theirs.has(tag));
    }
    return false;
  }

  function injectHits(host) {
    const hits = [];
    xrayTemplates.forEach((tpl) => {
      (tpl.injectHosts || []).forEach((group) => {
        if (group.type === 'sameTagAsRecipient') {
          hosts.forEach((recipient) => {
            if (recipient.xrayJsonTemplateUuid !== tpl.uuid) return;
            if (!matchesSelectFrom(host, group.selectFrom)) return;
            if (!matchesSelector(host, group, recipient)) return;
            hits.push(tpl.name + ' · ' + (recipient.remark || 'виртуальный хост'));
          });
          return;
        }
        if (!matchesSelectFrom(host, group.selectFrom)) return;
        if (!matchesSelector(host, group, null)) return;
        hits.push(tpl.name + (group.tag ? ' · ' + group.tag : ''));
      });
    });
    return hits;
  }

  function roleBadges(host) {
    const chips = [];
    const tpl = xrayTemplateOf(host.xrayJsonTemplateUuid);
    const hasInject = tpl && tpl.injectHosts && tpl.injectHosts.length;
    if (tpl && tpl.addVirtualHostAsOutbound) {
      const chip = badge('Outbound proxy', 'rwh-badge-outbound');
      const bits = [tpl.name, 'addVirtualHostAsOutbound: outbound с тегом proxy'];
      if (hasInject) bits.push('injectHosts: ' + injectHostsLabel(tpl.injectHosts));
      chip.title = bits.join(' · ');
      chips.push(chip);
    } else if (hasInject) {
      const chip = badge('Виртуальный хост', 'rwh-badge-virtual');
      chip.title = tpl.name + ' · injectHosts: ' + injectHostsLabel(tpl.injectHosts);
      chips.push(chip);
    }
    const hits = injectHits(host);
    if (hits.length) {
      const chip = badge('injectHosts', 'rwh-badge-inject');
      chip.title = hits.join('\n');
      chips.push(chip);
    }
    return chips;
  }

  function injectHostsLabel(groups) {
    return (groups || []).map((group) => {
      const bits = [];
      if (group.tag) bits.push(group.tag);
      if (group.type) bits.push(group.count ? (group.type + ' · ' + group.count) : group.type);
      const from = SELECT_FROM[group.selectFrom] || group.selectFrom;
      if (from) bits.push(from);
      return bits.join(', ') || 'группа';
    }).join('; ');
  }

  function paintXrayInject() {
    const hint = $('rwhXrayInject');
    if (!hint) return;
    const selected = $('rwhXray').value;
    const tpl = xrayTemplateOf(selected);
    if (!tpl) {
      hint.textContent = selected ? 'Шаблон не найден среди XRAY_JSON' : '';
      return;
    }
    const lines = [];
    if (tpl.addVirtualHostAsOutbound) {
      lines.push('addVirtualHostAsOutbound: виртуальный хост станет outbound с тегом proxy');
    }
    if (tpl.injectHosts && tpl.injectHosts.length) {
      lines.push('injectHosts: ' + injectHostsLabel(tpl.injectHosts));
    }
    hint.textContent = lines.join(' · ');
  }

  function fillXrayTemplates(selected) {
    const sel = $('rwhXray');
    sel.replaceChildren();
    const empty = document.createElement('option');
    empty.value = '';
    empty.textContent = 'Не назначен';
    sel.appendChild(empty);
    xrayTemplates.forEach((tpl) => {
      const opt = document.createElement('option');
      opt.value = tpl.uuid;
      const bits = [tpl.name];
      if (tpl.addVirtualHostAsOutbound) bits.push('outbound proxy');
      if (tpl.injectHosts && tpl.injectHosts.length) bits.push('injectHosts: ' + injectHostsLabel(tpl.injectHosts));
      opt.textContent = bits.join(' · ');
      sel.appendChild(opt);
    });
    if (selected && xrayTemplateOf(selected)) sel.value = selected;
    else if (selected) {
      const missing = document.createElement('option');
      missing.value = selected;
      missing.textContent = 'Шаблон недоступен';
      sel.appendChild(missing);
      sel.value = selected;
    } else {
      sel.value = '';
    }
    paintXrayInject();
  }

  function fillProfiles(selected) {
    const sel = $('rwhProfile');
    sel.replaceChildren();
    if (!profiles.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = 'Профили не загрузились';
      sel.appendChild(opt);
      return;
    }
    profiles.forEach((profile) => {
      const opt = document.createElement('option');
      opt.value = profile.uuid;
      opt.textContent = profile.name;
      sel.appendChild(opt);
    });
    if (selected && profileOf(selected)) sel.value = selected;
    else if (selected) {
      const missing = document.createElement('option');
      missing.value = selected;
      missing.textContent = 'Профиль недоступен';
      sel.appendChild(missing);
      sel.value = selected;
    }
  }

  function inboundLabel(ib) {
    const parts = [ib.tag || ib.type || 'inbound'];
    if (ib.network) parts.push(ib.network);
    if (ib.security) parts.push(ib.security);
    if (ib.port) parts.push(':' + ib.port);
    return parts.join(' · ');
  }

  function fillInbounds(profileUuid, selected) {
    const sel = $('rwhInbound');
    const profile = profileOf(profileUuid);
    const list = profile ? profile.inbounds : [];
    sel.replaceChildren();
    if (!list.length) {
      const opt = document.createElement('option');
      opt.value = selected || '';
      opt.textContent = selected ? 'Инбаунд недоступен' : 'Нет инбаундов';
      sel.appendChild(opt);
      return;
    }
    list.forEach((ib) => {
      const opt = document.createElement('option');
      opt.value = ib.uuid;
      opt.textContent = inboundLabel(ib);
      sel.appendChild(opt);
    });
    if (selected && list.some((ib) => ib.uuid === selected)) sel.value = selected;
    else if (selected) {
      const opt = document.createElement('option');
      opt.value = selected;
      opt.textContent = 'Инбаунд недоступен';
      sel.appendChild(opt);
      sel.value = selected;
    }
  }

  function currentInbound() {
    return inboundOf(profileOf($('rwhProfile').value), $('rwhInbound').value);
  }

  function portHint() {
    const ib = currentInbound();
    const hint = $('rwhPortHint');
    if (!ib) {
      hint.textContent = '';
      return;
    }
    hint.textContent = ib.port
      ? 'Порт инбаунда подставлен автоматически, его можно изменить.'
      : 'У инбаунда в профиле нет порта — укажите его вручную.';
  }

  function applyPort() {
    const ib = currentInbound();
    portHint();
    if (suppressPort || !ib || !ib.port) return;
    $('rwhPort').value = String(ib.port);
  }

  function ensureOption(select, value) {
    if (!value) return;
    if (Array.from(select.options).some((opt) => opt.value === value)) {
      select.value = value;
      return;
    }
    const opt = document.createElement('option');
    opt.value = value;
    opt.textContent = value;
    select.appendChild(opt);
    select.value = value;
  }

  function pretty(val) {
    if (val == null || val === '') return '';
    if (typeof val === 'string') {
      try { return JSON.stringify(JSON.parse(val), null, 2); } catch (_) { return val; }
    }
    try { return JSON.stringify(val, null, 2); } catch (_) { return ''; }
  }

  function showError(text) {
    const box = $('rwhError');
    box.textContent = text || '';
    box.classList.toggle('hidden', !text);
  }

  function openTab(name) {
    document.querySelectorAll('.rwh-tab').forEach((btn) => {
      btn.classList.toggle('is-on', btn.dataset.pane === name);
    });
    document.querySelectorAll('.rwh-pane').forEach((pane) => {
      pane.classList.toggle('is-on', pane.dataset.pane === name);
    });
  }

  function copyText(text, message) {
    const value = String(text || '').trim();
    if (!value) return;
    const done = () => { if (window.adminToast) window.adminToast(message || 'UUID скопирован', 'success'); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(value).then(done).catch(() => {});
      return;
    }
    done();
  }

  const OS_TAGS = [
    { label: 'Компьютер', tokens: ['[PC]', '[P]'] },
    { label: 'Телефон', tokens: ['[MOBILE]', '[M]'] },
    { label: 'Роутер', tokens: ['[ROUTER]', '[R]'] },
    { label: 'Телевизор', tokens: ['[TV]', '[T]'] },
  ];
  const RW_VARS = [
    'DAYS_LEFT', 'TRAFFIC_USED', 'TRAFFIC_LEFT', 'STATUS', 'TOTAL_TRAFFIC',
    'USERNAME', 'EMAIL', 'TELEGRAM_ID', 'SUBSCRIPTION_URL', 'TAG',
    'EXPIRE_UNIX', 'SHORT_UUID', 'ID', 'TRAFFIC_USED_BYTES', 'TRAFFIC_LEFT_BYTES',
    'TOTAL_TRAFFIC_BYTES', 'RESET_STRATEGY', 'LIFETIME_USED_BYTES', 'CREATED_AT_UNIX',
    'LAST_TRAFFIC_RESET_AT_UNIX', 'LAST_TRAFFIC_RESET_AT', 'NEXT_TRAFFIC_RESET_AT_UNIX',
    'NEXT_TRAFFIC_RESET_AT', 'SS_HWID_LIMIT', 'DESCRIPTION',
  ];

  function varItem(token) {
    return `<span class="rwh-var-item"><button type="button" class="rwh-var" data-insert="${token}">${token}</button><button type="button" class="rwh-var-copy" data-copy="${token}" title="Копировать" aria-label="Копировать ${token}"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button></span>`;
  }

  function paintVarsModal() {
    const body = $('rwhVarsBody');
    if (!body || body.dataset.ready === '1') return;
    const os = OS_TAGS.map((row) => (
      `<div class="rwh-os-row"><span class="rwh-os-label">${row.label}</span>${row.tokens.map(varItem).join('')}</div>`
    )).join('');
    const vars = RW_VARS.map((name) => varItem('{{' + name + '}}')).join('');
    body.innerHTML = `
      <section class="rwh-vars-block">
        <h4 class="rwh-vars-title">Фильтрация хоста по OS</h4>
        <p class="rwh-hint">Короткая и полная метка — одна платформа. Хост с меткой виден только этой ОС. Клик подставляет в название.</p>
        ${os}
      </section>
      <section class="rwh-vars-block">
        <h4 class="rwh-vars-title">Переменные Remnawave</h4>
        <p class="rwh-hint">Панель подставит значение в имя хоста в подписке.</p>
        <div class="rwh-vars-cloud">${vars}</div>
      </section>
      <section class="rwh-vars-block">
        <h4 class="rwh-vars-title">Нагрузка</h4>
        <p class="rwh-hint">Клик подставляет в название. В подписке xuiweb заменит [load] на процент онлайна от тега ONLINE:80. Если у хоста несколько нод, их онлайн складывается (отключённые не считаются): 🟢 до 39%, 🟡 40–69%, 🟠 70–89%, 🔴 от 90%. Задача включается в Системных настройках. Нет тега, ноды или данных — переменная сотрётся.</p>
        <div class="rwh-vars-cloud">${varItem('[load]')}</div>
      </section>`;
    body.dataset.ready = '1';
  }

  function insertRemarkToken(token) {
    setNameMode('custom');
    const input = $('rwhRemark');
    if (!input) return;
    const value = input.value || '';
    const start = input.selectionStart == null ? value.length : input.selectionStart;
    const end = input.selectionEnd == null ? value.length : input.selectionEnd;
    const next = value.slice(0, start) + token + value.slice(end);
    if (next.length > 40) {
      if (window.adminToast) window.adminToast('Название длиннее 40 символов', 'warning');
      return;
    }
    input.value = next;
    remarkTouched = !!next.trim();
    const pos = start + token.length;
    input.focus();
    input.setSelectionRange(pos, pos);
  }

  function openVarsModal() {
    paintVarsModal();
    const box = $('rwhVarsModal');
    if (!box) return;
    box.classList.add('is-open');
  }

  function closeVarsModal() {
    const box = $('rwhVarsModal');
    if (box) box.classList.remove('is-open');
  }

  function countriesApi() {
    return window.AdminCountries || null;
  }

  function setNameMode(mode) {
    nameMode = mode === 'custom' ? 'custom' : 'country';
    document.querySelectorAll('[data-name-mode]').forEach((btn) => {
      btn.classList.toggle('is-on', btn.dataset.nameMode === nameMode);
    });
    const country = $('rwhCountry');
    const remarkRow = $('rwhRemarkRow');
    const osHint = $('rwhOsHint');
    if (country) country.classList.toggle('hidden', nameMode !== 'country');
    if (remarkRow) remarkRow.classList.toggle('hidden', nameMode !== 'custom');
    if (osHint) osHint.classList.toggle('hidden', nameMode !== 'custom');
  }

  function countryFromRemark(remark) {
    const api = countriesApi();
    const text = String(remark || '').trim();
    if (!api || !text) return '';
    const hit = (api.list || []).find((item) => api.labelRu(item.code) === text);
    return hit ? hit.code : '';
  }

  function applyRemark(remark, touched) {
    const code = countryFromRemark(remark);
    if (code) {
      setNameMode('country');
      $('rwhCountry').value = code;
      $('rwhRemark').value = '';
    } else if (String(remark || '').trim()) {
      setNameMode('custom');
      $('rwhRemark').value = remark;
    } else {
      setNameMode('country');
      $('rwhRemark').value = '';
      if ($('rwhCountry').querySelector('option[value=""]')) $('rwhCountry').value = '';
    }
    remarkTouched = !!touched;
  }

  function currentRemark() {
    if (nameMode === 'country' && countriesApi()) {
      return countriesApi().labelRu($('rwhCountry').value).slice(0, 40);
    }
    return $('rwhRemark').value.trim().slice(0, 40);
  }

  function extractIp(raw) {
    let s = String(raw || '').trim();
    if (!s) return '';
    const bracket = s.match(/^\[([0-9a-fA-F:.]+)\](?::\d+)?$/);
    if (bracket) s = bracket[1];
    else if (/^(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?$/.test(s)) s = s.split(':')[0];
    if (/^(?:\d{1,3}\.){3}\d{1,3}$/.test(s)) {
      const parts = s.split('.').map(Number);
      if (parts.length === 4 && parts.every((n) => n >= 0 && n <= 255)) return s;
      return '';
    }
    if (/^[0-9a-fA-F:]+$/.test(s) && (s.match(/:/g) || []).length >= 2) return s;
    return '';
  }

  function setCountry(code) {
    const sel = $('rwhCountry');
    const api = countriesApi();
    if (!sel || !api || !code) return;
    const up = String(code).toUpperCase().slice(0, 2);
    if (!Array.from(sel.options).some((opt) => opt.value === up)) return;
    setNameMode('country');
    sel.value = up;
  }

  function scheduleGeo() {
    if (remarkTouched) return;
    if (geoTimer) clearTimeout(geoTimer);
    geoTimer = setTimeout(lookupGeo, 400);
  }

  async function lookupGeo() {
    if (remarkTouched) return;
    const ip = extractIp($('rwhAddress').value);
    if (!ip || ip === geoLastIp) return;
    const seq = ++geoSeq;
    try {
      const base = root.dataset.lookupUrl || '';
      const sep = base.includes('?') ? '&' : '?';
      const resp = await fetch(base + sep + 'ip=' + encodeURIComponent(ip), {
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'fetch' },
      });
      const data = await resp.json();
      if (seq !== geoSeq || remarkTouched) return;
      if (!data || !data.ok || !data.info || !data.info.code) return;
      geoLastIp = ip;
      setCountry(data.info.code);
    } catch (_) {}
  }

  function maybeAutoCountry(node) {
    if (remarkTouched) return;
    const code = node && (node.country_code || node.countryCode);
    if (code && code !== 'XX') {
      geoLastIp = extractIp(node.address || '') || geoLastIp;
      setCountry(code);
      return;
    }
    scheduleGeo();
  }

  function nodeInput(uuid) {
    const safe = window.CSS && CSS.escape ? CSS.escape(uuid) : uuid;
    return document.querySelector('#rwhNodes input[name="rwh-node"][value="' + safe + '"]');
  }

  function paintAddrNode() {
    document.querySelectorAll('#rwhNodes .rwh-switch-row[data-node]').forEach((row) => {
      row.classList.toggle('is-addr', row.dataset.node === addrNodeId);
    });
  }

  function selectAddrNode(nextId) {
    if (addrNodeId && addrNodeId !== nextId) {
      const prev = nodeInput(addrNodeId);
      if (prev) prev.checked = false;
    }
    addrNodeId = nextId || '';
    if (addrNodeId) {
      const next = nodeInput(addrNodeId);
      if (next) next.checked = true;
    }
    paintAddrNode();
  }

  function tagTokens() {
    const seen = [];
    String($('rwhTags').value || '').split(/[,;\s]+/).forEach((part) => {
      const tag = part.trim().toUpperCase();
      if (tag && !seen.includes(tag)) seen.push(tag);
    });
    return seen;
  }

  function knownTags() {
    const seen = [];
    hosts.forEach((host) => {
      (host.tags || []).forEach((tag) => {
        const text = String(tag || '').trim().toUpperCase();
        if (text && !seen.includes(text)) seen.push(text);
      });
    });
    seen.sort();
    return seen;
  }

  function paintTagChips() {
    const box = $('rwhTagList');
    if (!box) return;
    const selected = new Set(tagTokens());
    const tags = knownTags();
    box.replaceChildren();
    if (!tags.length) return;
    tags.forEach((tag) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'rwh-tag' + (selected.has(tag) ? ' is-on' : '');
      btn.textContent = tag;
      btn.addEventListener('click', () => {
        const list = tagTokens();
        const idx = list.indexOf(tag);
        if (idx >= 0) list.splice(idx, 1);
        else if (list.length < 10) list.push(tag);
        $('rwhTags').value = list.join(', ');
        paintTagChips();
      });
      box.appendChild(btn);
    });
  }

  function showUuid(uuid) {
    const row = $('rwhUuidRow');
    const code = $('rwhUuid');
    if (!row || !code) return;
    if (!uuid) {
      row.classList.add('hidden');
      code.textContent = '';
      return;
    }
    code.textContent = uuid;
    row.classList.remove('hidden');
    icons();
  }

  function matchNode(address, bound) {
    const addr = String(address || '').trim().toLowerCase();
    if (!addr) return '';
    const hits = nodes.filter((node) => String(node.address || '').trim().toLowerCase() === addr);
    if (!hits.length) return '';
    const boundSet = new Set(bound || []);
    const hit = hits.find((node) => boundSet.has(node.uuid));
    return (hit || hits[0]).uuid;
  }

  /* ── Подсказки доменов для SNI и Host: индекс Cloudflare / Timeweb (IP → домены) ── */
  const DNS_INDEX_TTL_MS = 60000;
  const DNS_SUGGEST_MAX = 8;
  let dnsIndex = null;
  let dnsIndexAt = 0;
  let dnsIndexLoading = null;

  function loadDnsIndex(force) {
    const url = root.dataset.dnsIndexUrl;
    if (!url) return Promise.resolve(null);
    if (!force && dnsIndex && Date.now() - dnsIndexAt < DNS_INDEX_TTL_MS) return Promise.resolve(dnsIndex);
    if (dnsIndexLoading) return dnsIndexLoading;
    dnsIndexLoading = fetch(url, { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } })
      .then((r) => r.json())
      .then((data) => {
        if (data && data.ok) {
          dnsIndex = data;
          dnsIndexAt = Date.now();
        }
        return dnsIndex;
      })
      .catch(() => dnsIndex)
      .finally(() => { dnsIndexLoading = null; });
    return dnsIndexLoading;
  }

  // IPv6 в индексе в сжатой форме (как отдаёт Python), во вводе может быть полной
  function expandIpv6(ip) {
    const s = String(ip || '').toLowerCase();
    if (!s.includes(':')) return s;
    const [head, tail] = s.split('::');
    const a = head ? head.split(':') : [];
    const b = tail !== undefined && tail ? tail.split(':') : [];
    const fill = tail !== undefined ? Array(Math.max(0, 8 - a.length - b.length)).fill('0') : [];
    return [...a, ...fill, ...b].map((p) => p.replace(/^0+(?=.)/, '')).join(':');
  }

  function dnsDomainsForAddress() {
    const ip = extractIp($('rwhAddress').value);
    const map = dnsIndex && dnsIndex.by_ip;
    if (!ip || !map) return [];
    if (map[ip.toLowerCase()]) return map[ip.toLowerCase()];
    if (!ip.includes(':')) return [];
    const want = expandIpv6(ip);
    const key = Object.keys(map).find((k) => k.includes(':') && expandIpv6(k) === want);
    return key ? map[key] : [];
  }

  function paintDnsSuggest() {
    const domains = dnsDomainsForAddress();
    document.querySelectorAll('[data-dns-suggest]').forEach((box) => {
      const input = $(box.dataset.dnsSuggest);
      box.replaceChildren();
      if (!input || !domains.length) {
        box.classList.add('hidden');
        return;
      }
      const cur = input.value.trim().toLowerCase();
      const bound = domains.some((d) => d.name === cur);
      const label = document.createElement('span');
      label.className = 'rwh-dns-label';
      label.textContent = bound
        ? 'Привязан к этому IP'
        : (cur ? 'К IP привязаны домены:' : 'К IP привязан домен — добавить?');
      box.appendChild(label);
      domains.slice(0, DNS_SUGGEST_MAX).forEach((d) => {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'rwh-dns-chip' + (d.name === cur ? ' is-active' : '');
        const src = document.createElement('span');
        src.className = 'rwh-dns-src';
        src.textContent = d.provider === 'cloudflare' ? 'CF' : 'TW';
        chip.append(src, document.createTextNode(d.name));
        chip.title = (d.provider === 'cloudflare' ? 'Cloudflare' : 'Timeweb') + ' · зона ' + d.zone
          + (d.proxied ? ' · через прокси Cloudflare' : '');
        chip.addEventListener('click', (e) => {
          e.preventDefault();
          input.value = d.name;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          paintDnsSuggest();
        });
        box.appendChild(chip);
      });
      if (domains.length > DNS_SUGGEST_MAX) {
        const more = document.createElement('span');
        more.className = 'rwh-dns-label';
        more.textContent = '+' + (domains.length - DNS_SUGGEST_MAX);
        more.title = domains.slice(DNS_SUGGEST_MAX).map((d) => d.name).join('\n');
        box.appendChild(more);
      }
      box.classList.remove('hidden');
    });
  }

  function openEditor(host, opts) {
    const asNew = !!(opts && opts.asNew);
    editing = host && host.uuid && !asNew ? host : null;
    suppressPort = true;
    geoLastIp = '';
    showError('');
    openTab('main');
    $('rwhTitle').textContent = asNew
      ? 'Копия хоста'
      : (host && host.uuid ? 'Хост «' + (host.remark || '') + '»' : 'Новый хост');
    $('rwhDelete').classList.toggle('hidden', !editing);
    $('rwhDuplicate').classList.toggle('hidden', !editing);
    showUuid(editing ? editing.uuid : '');
    const meta = hostInbound(host || {});
    applyRemark(host ? (host.remark || '') : '', !!(host && String(host.remark || '').trim()));
    $('rwhAddress').value = host ? (host.address || '') : '';
    const matched = host ? matchNode(host.address, host.nodes) : '';
    fillAddrSource(matched);
    addrNodeId = matched;
    paintAddrNode();
    fillProfiles(meta.profileUuid || (profiles[0] && profiles[0].uuid) || '');
    fillInbounds($('rwhProfile').value, meta.inboundUuid || '');
    $('rwhPort').value = host && host.port ? String(host.port) : '';
    $('rwhDesc').value = host ? (host.serverDescription || '') : '';
    $('rwhTags').value = host && host.tags ? host.tags.join(', ') : '';
    paintTagChips();
    setChecked('rwh-node', host ? host.nodes : []);
    $('rwhDisabled').checked = !!(host && host.isDisabled);
    $('rwhHidden').checked = !!(host && host.isHidden);
    $('rwhPath').value = host && host.path ? host.path : '';
    $('rwhSni').value = host && host.sni ? host.sni : '';
    $('rwhHost').value = host && host.host ? host.host : '';
    $('rwhAlpn').value = host && host.alpn ? host.alpn : '';
    ensureOption($('rwhFp'), host && host.fingerprint ? host.fingerprint : '');
    $('rwhSecurity').value = (host && host.securityLayer) || 'DEFAULT';
    $('rwhVless').value = host && host.vlessRouteId != null ? String(host.vlessRouteId) : '';
    $('rwhMihomoIp').value = host && host.mihomoIpVersion ? host.mihomoIpVersion : '';
    $('rwhPin').value = host && host.pinnedPeerCertSha256 ? host.pinnedPeerCertSha256 : '';
    $('rwhVerify').value = host && host.verifyPeerCertByName ? host.verifyPeerCertByName : '';
    fillXrayTemplates(host && host.xrayJsonTemplateUuid ? host.xrayJsonTemplateUuid : '');
    $('rwhOverrideSni').checked = !!(host && host.overrideSniFromAddress);
    $('rwhKeepBlank').checked = !!(host && (host.keepSniBlank || host.keepBlankSni));
    $('rwhShuffle').checked = !!(host && host.shuffleHost);
    $('rwhMihomo').checked = !!(host && host.mihomoX25519);
    setChecked('rwh-squad', host ? host.excludedInternalSquads : []);
    setChecked('rwh-sub', host ? host.excludeFromSubscriptionTypes : []);
    $('rwhXhttp').value = pretty(host && host.xhttpExtraParams);
    $('rwhMux').value = pretty(host && host.muxParams);
    $('rwhSock').value = pretty(host && host.sockoptParams);
    $('rwhMask').value = pretty(host && host.finalMask);
    suppressPort = false;
    if (!host) applyPort();
    else portHint();
    paintDnsSuggest();
    loadDnsIndex().then(paintDnsSuggest);
    modal.classList.add('is-open');
    modal.setAttribute('aria-hidden', 'false');
    if (nameMode === 'custom') $('rwhRemark').focus();
    else $('rwhCountry').focus();
  }

  function closeEditor() {
    modal.classList.remove('is-open');
    modal.setAttribute('aria-hidden', 'true');
    editing = null;
  }

  function jsonField(id, label, obj) {
    const raw = $(id).value.trim();
    if (!raw) return null;
    let parsed;
    try { parsed = JSON.parse(raw); }
    catch (_) { throw new Error(label + ': невалидный JSON'); }
    if (obj && (parsed == null || typeof parsed !== 'object' || Array.isArray(parsed))) {
      throw new Error(label + ': нужен JSON-объект');
    }
    return parsed;
  }

  function payload() {
    const vless = $('rwhVless').value.trim();
    return {
      remark: currentRemark(),
      address: $('rwhAddress').value.trim(),
      port: Number($('rwhPort').value),
      configProfileUuid: $('rwhProfile').value,
      configProfileInboundUuid: $('rwhInbound').value,
      nodes: checked('rwh-node'),
      serverDescription: $('rwhDesc').value.trim(),
      tags: $('rwhTags').value.trim(),
      isDisabled: $('rwhDisabled').checked,
      isHidden: $('rwhHidden').checked,
      path: $('rwhPath').value.trim(),
      sni: $('rwhSni').value.trim(),
      host: $('rwhHost').value.trim(),
      alpn: $('rwhAlpn').value,
      fingerprint: $('rwhFp').value,
      securityLayer: $('rwhSecurity').value,
      vlessRouteId: vless === '' ? null : Number(vless),
      mihomoIpVersion: $('rwhMihomoIp').value,
      pinnedPeerCertSha256: $('rwhPin').value.trim(),
      verifyPeerCertByName: $('rwhVerify').value.trim(),
      xrayJsonTemplateUuid: $('rwhXray').value.trim(),
      overrideSniFromAddress: $('rwhOverrideSni').checked,
      keepSniBlank: $('rwhKeepBlank').checked,
      shuffleHost: $('rwhShuffle').checked,
      mihomoX25519: $('rwhMihomo').checked,
      excludedInternalSquads: checked('rwh-squad'),
      excludeFromSubscriptionTypes: checked('rwh-sub'),
      xhttpExtraParams: jsonField('rwhXhttp', 'XHTTP', true),
      muxParams: jsonField('rwhMux', 'MUX', true),
      sockoptParams: jsonField('rwhSock', 'Sockopt', true),
      finalMask: jsonField('rwhMask', 'Final mask', false),
    };
  }

  async function save() {
    let body;
    try { body = payload(); }
    catch (e) {
      showError(e.message || String(e));
      openTab('json');
      return;
    }
    const btn = $('rwhSave');
    btn.disabled = true;
    try {
      const url = editing
        ? root.dataset.itemUrl.replace('__UUID__', encodeURIComponent(editing.uuid))
        : root.dataset.createUrl;
      const resp = await fetch(url, {
        method: editing ? 'PATCH' : 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Не удалось сохранить');
      const wasEdit = !!editing;
      const host = data.host;
      const idx = hosts.findIndex((item) => item.uuid === host.uuid);
      if (idx >= 0) hosts[idx] = host;
      else hosts.push(host);
      sortHosts();
      render();
      closeEditor();
      if (window.adminToast) window.adminToast(wasEdit ? 'Хост сохранён' : 'Хост создан', 'success');
    } catch (e) {
      showError(e.message || String(e));
      if (window.adminToast) window.adminToast(e.message || 'Ошибка', 'error');
    } finally {
      btn.disabled = false;
    }
  }

  async function removeHost() {
    if (!editing) return;
    const name = editing.remark || editing.uuid;
    if (!confirm('Удалить хост «' + name + '»? Он пропадёт из подписки.')) return;
    const btn = $('rwhDelete');
    btn.disabled = true;
    try {
      const resp = await fetch(root.dataset.itemUrl.replace('__UUID__', encodeURIComponent(editing.uuid)), {
        method: 'DELETE',
        credentials: 'same-origin',
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Не удалось удалить');
      hosts = hosts.filter((item) => item.uuid !== editing.uuid);
      render();
      closeEditor();
      if (window.adminToast) window.adminToast('Хост удалён', 'success');
    } catch (e) {
      showError(e.message || String(e));
    } finally {
      btn.disabled = false;
    }
  }

  checkList($('rwhNodes'), nodes.map((node) => ({
    value: node.uuid,
    title: node.name,
    sub: node.address || 'нет адреса',
  })), 'rwh-node');
  checkList($('rwhSquads'), squads.map((squad) => ({
    value: squad.uuid,
    title: squad.name,
  })), 'rwh-squad');
  checkList($('rwhSubs'), subs.map((item) => ({
    value: item[0],
    title: item[1],
  })), 'rwh-sub');
  checkList($('rwhBulkNodes'), nodes.map((node) => ({
    value: node.uuid,
    title: node.name,
    sub: node.address || 'нет адреса',
  })), 'rwh-bulk-node');
  checkList($('rwhBulkSquads'), squads.map((squad) => ({
    value: squad.uuid,
    title: squad.name,
  })), 'rwh-bulk-squad');
  checkList($('rwhBulkSubs'), subs.map((item) => ({
    value: item[0],
    title: item[1],
  })), 'rwh-bulk-sub');

  function bulkError(text) {
    const box = $('rwhBulkError');
    box.textContent = text || '';
    box.classList.toggle('hidden', !text);
  }

  function fillBulkProfiles() {
    const sel = $('rwhBulkProfile');
    sel.replaceChildren();
    profiles.forEach((profile) => {
      const opt = document.createElement('option');
      opt.value = profile.uuid;
      opt.textContent = profile.name;
      sel.appendChild(opt);
    });
    if (!profiles.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = 'Профили не загрузились';
      sel.appendChild(opt);
    }
    fillBulkInbounds(sel.value);
  }

  function fillBulkInbounds(profileUuid) {
    const sel = $('rwhBulkInbound');
    const profile = profileOf(profileUuid);
    const list = profile ? profile.inbounds : [];
    sel.replaceChildren();
    if (!list.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = 'Нет инбаундов';
      sel.appendChild(opt);
      return;
    }
    list.forEach((ib) => {
      const opt = document.createElement('option');
      opt.value = ib.uuid;
      opt.textContent = inboundLabel(ib);
      sel.appendChild(opt);
    });
  }

  function showBulkPane(action) {
    document.querySelectorAll('#rwhBulkModal .rwh-bulk-pane').forEach((pane) => {
      pane.classList.toggle('is-on', pane.dataset.bulk === action);
    });
    const apply = $('rwhBulkApply');
    const danger = action === 'delete';
    apply.classList.toggle('tw-btn-danger', danger);
    apply.classList.toggle('tw-btn-primary', !danger);
    apply.textContent = danger ? 'Удалить' : (action === 'duplicate' ? 'Дублировать' : 'Применить');
    const lead = $('rwhBulkLead');
    if (lead) {
      lead.textContent = action === 'duplicate'
        ? 'Выбрано хостов: ' + selected.size + '. Каждый станет отдельной копией с общим именем и своим номером.'
        : 'Выбрано хостов: ' + selected.size + '. Меняется только это поле, остальное остаётся.';
    }
    paintDupHint();
  }

  function paintDupHint() {
    const hint = $('rwhBulkDupHint');
    const input = $('rwhBulkDupName');
    if (!hint || !input) return;
    const base = input.value.trim() || 'Авто-Локация';
    const n = Math.max(selected.size, 1);
    const last = base + ' ' + n;
    hint.textContent = n === 1
      ? 'Будет создана копия «' + base + ' 1». Адрес, порт и остальные настройки берутся с исходного хоста.'
      : 'Будут созданы «' + base + ' 1» … «' + last + '». Адрес, порт и остальные настройки копируются с каждого исходного хоста.';
  }

  function fillBulkXray() {
    const sel = $('rwhBulkXray');
    if (!sel) return;
    const current = sel.value;
    sel.replaceChildren();
    const empty = document.createElement('option');
    empty.value = '';
    empty.textContent = 'Не назначен';
    sel.appendChild(empty);
    xrayTemplates.forEach((tpl) => {
      const opt = document.createElement('option');
      opt.value = tpl.uuid;
      const bits = [tpl.name];
      if (tpl.addVirtualHostAsOutbound) bits.push('outbound proxy');
      if (tpl.injectHosts && tpl.injectHosts.length) bits.push('injectHosts');
      opt.textContent = bits.join(' · ');
      sel.appendChild(opt);
    });
    if (current && xrayTemplateOf(current)) sel.value = current;
    else sel.value = '';
    paintBulkXray();
  }

  function paintBulkXray() {
    const hint = $('rwhBulkXrayHint');
    const sel = $('rwhBulkXray');
    if (!hint || !sel) return;
    if (!xrayTemplates.length) {
      hint.textContent = 'Шаблоны Xray JSON не загрузились.';
      return;
    }
    const tpl = xrayTemplateOf(sel.value);
    if (!tpl) {
      hint.textContent = '«Не назначен» снимет шаблон со всех выбранных хостов.';
      return;
    }
    const lines = ['Этот шаблон запишется всем выбранным.'];
    if (tpl.addVirtualHostAsOutbound) lines.push('outbound proxy');
    if (tpl.injectHosts && tpl.injectHosts.length) lines.push('injectHosts: ' + injectHostsLabel(tpl.injectHosts));
    hint.textContent = lines.join(' · ');
  }

  function openBulk() {
    if (!selected.size) return;
    bulkError('');
    fillBulkProfiles();
    fillBulkXray();
    showBulkPane($('rwhBulkAction').value);
    const modalBox = $('rwhBulkModal');
    modalBox.classList.add('is-open');
    modalBox.setAttribute('aria-hidden', 'false');
    icons();
  }

  function closeBulk() {
    const modalBox = $('rwhBulkModal');
    modalBox.classList.remove('is-open');
    modalBox.setAttribute('aria-hidden', 'true');
  }

  function bulkValue(action) {
    if (action === 'port') return Number($('rwhBulkPort').value);
    if (action === 'address') return $('rwhBulkAddress').value.trim();
    if (action === 'profile') {
      return {
        profileUuid: $('rwhBulkProfile').value,
        inboundUuid: $('rwhBulkInbound').value,
      };
    }
    if (action === 'nodes') return checked('rwh-bulk-node');
    if (action === 'tag') return $('rwhBulkTag').value.trim();
    if (action === 'disable') return $('rwhBulkDisable').value === '1';
    if (action === 'hide') return $('rwhBulkHide').value === '1';
    if (action === 'formats') return checked('rwh-bulk-sub');
    if (action === 'squads') return checked('rwh-bulk-squad');
    if (action === 'fingerprint') return $('rwhBulkFp').value;
    if (action === 'alpn') return $('rwhBulkAlpn').value;
    if (action === 'xray') return $('rwhBulkXray').value;
    if (action === 'duplicate') return $('rwhBulkDupName').value.trim();
    return null;
  }

  async function applyBulk() {
    const action = $('rwhBulkAction').value;
    const ids = Array.from(selected);
    if (!ids.length) return;
    if (action === 'delete' && !confirm('Удалить выбранные хосты (' + ids.length + ')? Они пропадут из подписки.')) return;
    if (action === 'duplicate') {
      const base = $('rwhBulkDupName').value.trim();
      if (!base) {
        bulkError('Укажите имя для копий');
        return;
      }
      const last = base + ' ' + ids.length;
      const names = ids.length === 1
        ? '«' + base + ' 1»'
        : '«' + base + ' 1» … «' + last + '»';
      if (!confirm('Создать ' + ids.length + ' копий с именами ' + names + '?')) return;
    }
    const btn = $('rwhBulkApply');
    btn.disabled = true;
    bulkError('');
    try {
      const resp = await fetch(root.dataset.bulkUrl, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ uuids: ids, action: action, value: bulkValue(action) }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok && data.error && !Array.isArray(data.failed)) throw new Error(data.error);
      (data.updated || []).forEach((host) => {
        const idx = hosts.findIndex((item) => item.uuid === host.uuid);
        if (idx >= 0) hosts[idx] = host;
        else hosts.push(host);
        selected.delete(host.uuid);
      });
      (data.deleted || []).forEach((uuid) => {
        hosts = hosts.filter((item) => item.uuid !== uuid);
        selected.delete(uuid);
      });
      sortHosts();
      render();
      const failed = data.failed || [];
      const done = (data.updated || []).length + (data.deleted || []).length;
      if (failed.length) {
        const lines = failed.slice(0, 6).map((item) => {
          const host = hosts.find((row) => row.uuid === item.uuid);
          return (host && host.remark ? host.remark : item.uuid) + ': ' + (item.error || 'ошибка');
        });
        if (failed.length > 6) lines.push('и ещё ' + (failed.length - 6));
        bulkError((done ? 'Готово: ' + done + '. ' : '') + 'Не удалось: ' + failed.length + '.\n' + lines.join('\n'));
        if (window.adminToast) window.adminToast('Часть хостов не обновлена', 'error');
      } else if (!resp.ok) {
        throw new Error(data.error || 'Не удалось применить');
      } else {
        closeBulk();
        if (window.adminToast) {
          window.adminToast(
            action === 'delete' ? 'Хосты удалены' : (action === 'duplicate' ? 'Копии созданы' : 'Изменение применено'),
            'success'
          );
        }
      }
    } catch (e) {
      bulkError(e.message || String(e));
      if (window.adminToast) window.adminToast(e.message || 'Ошибка', 'error');
    } finally {
      btn.disabled = false;
    }
  }

  $('rwhPickAll').addEventListener('change', () => setShownSelected($('rwhPickAll').checked));
  $('rwhPickShown').addEventListener('click', () => setShownSelected(true));
  $('rwhBulkClear').addEventListener('click', () => {
    selected.clear();
    document.querySelectorAll('.rwh-pick-input').forEach((input) => { input.checked = false; });
    paintSelection();
  });
  $('rwhBulkOpen').addEventListener('click', openBulk);
  $('rwhBulkClose').addEventListener('click', closeBulk);
  $('rwhBulkCancel').addEventListener('click', closeBulk);
  $('rwhBulkApply').addEventListener('click', applyBulk);
  $('rwhBulkAction').addEventListener('change', () => showBulkPane($('rwhBulkAction').value));
  const bulkXray = $('rwhBulkXray');
  if (bulkXray) bulkXray.addEventListener('change', paintBulkXray);
  const dupName = $('rwhBulkDupName');
  if (dupName) dupName.addEventListener('input', paintDupHint);
  $('rwhBulkProfile').addEventListener('change', () => fillBulkInbounds($('rwhBulkProfile').value));
  $('rwhBulkModal').addEventListener('click', (e) => { if (e.target === $('rwhBulkModal')) closeBulk(); });

  $('rwhMoveClose').addEventListener('click', closeMove);
  $('rwhMoveModal').addEventListener('click', (e) => { if (e.target === $('rwhMoveModal')) closeMove(); });
  document.querySelectorAll('#rwhMoveModal [data-move]').forEach((btn) => {
    btn.addEventListener('click', () => applyMove(btn.dataset.move));
  });
  $('rwhMoveForm').addEventListener('submit', (e) => {
    e.preventDefault();
    applyMove($('rwhMovePos').value);
  });

  $('rwhCreate').addEventListener('click', () => openEditor(null));
  $('rwhClose').addEventListener('click', closeEditor);
  $('rwhCancel').addEventListener('click', closeEditor);
  $('rwhSave').addEventListener('click', save);
  $('rwhDelete').addEventListener('click', removeHost);
  $('rwhDuplicate').addEventListener('click', () => { if (editing) openEditor(editing, { asNew: true }); });
  $('rwhUuidCopy').addEventListener('click', () => copyText($('rwhUuid').textContent));
  $('rwhTags').addEventListener('input', paintTagChips);
  $('rwhCountry').addEventListener('change', () => { remarkTouched = true; });
  $('rwhRemark').addEventListener('input', () => {
    remarkTouched = !!$('rwhRemark').value.trim();
    if (!remarkTouched) scheduleGeo();
  });
  $('rwhVarsOpen').addEventListener('click', openVarsModal);
  $('rwhVarsClose').addEventListener('click', closeVarsModal);
  $('rwhVarsModal').addEventListener('click', (e) => {
    if (e.target === $('rwhVarsModal')) closeVarsModal();
    const insertBtn = e.target.closest('[data-insert]');
    const copyBtn = e.target.closest('[data-copy]');
    if (copyBtn) copyText(copyBtn.dataset.copy, 'Скопировано');
    else if (insertBtn) insertRemarkToken(insertBtn.dataset.insert);
  });
  document.querySelectorAll('[data-name-mode]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.nameMode;
      if (next === 'custom' && !$('rwhRemark').value.trim() && nameMode === 'country' && countriesApi()) {
        $('rwhRemark').value = countriesApi().labelRu($('rwhCountry').value);
      }
      setNameMode(next);
      if (next === 'custom') remarkTouched = !!$('rwhRemark').value.trim();
      else remarkTouched = true;
    });
  });
  $('rwhSearch').addEventListener('input', render);
  const viewTabs = $('rwhViewTabs');
  const squadTabs = $('rwhSquadTabs');
  if (viewTabs) {
    viewTabs.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-view]');
      if (!btn || btn.dataset.view === viewMode) return;
      viewMode = btn.dataset.view;
      render();
    });
  }
  if (squadTabs) {
    squadTabs.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-squad]');
      if (!btn || btn.dataset.squad === squadMode) return;
      squadMode = btn.dataset.squad;
      render();
    });
  }
  form.addEventListener('submit', (e) => { e.preventDefault(); save(); });
  modal.addEventListener('click', (e) => { if (e.target === modal) closeEditor(); });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if ($('rwhMoveModal').classList.contains('is-open')) closeMove();
    else if ($('rwhVarsModal') && $('rwhVarsModal').classList.contains('is-open')) closeVarsModal();
    else if ($('rwhBulkModal').classList.contains('is-open')) closeBulk();
    else if (modal.classList.contains('is-open')) closeEditor();
  });
  document.querySelectorAll('.rwh-tab').forEach((btn) => {
    btn.addEventListener('click', () => openTab(btn.dataset.pane));
  });
  $('rwhXray').addEventListener('change', paintXrayInject);
  $('rwhProfile').addEventListener('change', () => {
    fillInbounds($('rwhProfile').value, '');
    applyPort();
  });
  $('rwhInbound').addEventListener('change', applyPort);
  $('rwhAddrSource').addEventListener('change', () => {
    const node = nodeById($('rwhAddrSource').value);
    if (!node || !node.address) {
      selectAddrNode('');
      scheduleGeo();
      return;
    }
    addrLock = true;
    $('rwhAddress').value = node.address;
    addrLock = false;
    selectAddrNode(node.uuid);
    maybeAutoCountry(node);
    paintDnsSuggest();
  });
  ['rwhSni', 'rwhHost'].forEach((id) => $(id).addEventListener('input', paintDnsSuggest));
  $('rwhAddress').addEventListener('input', () => {
    if (addrLock) return;
    const node = nodeById($('rwhAddrSource').value);
    if (node && $('rwhAddress').value.trim() !== String(node.address || '')) {
      addrNodeId = '';
      $('rwhAddrSource').value = '';
      paintAddrNode();
    }
    geoLastIp = '';
    scheduleGeo();
    paintDnsSuggest();
  });

  if (countriesApi()) {
    countriesApi().fillSelectRu($('rwhCountry'), 'DE');
    const countrySel = $('rwhCountry');
    const blank = document.createElement('option');
    blank.value = '';
    blank.textContent = 'Не выбрана';
    countrySel.insertBefore(blank, countrySel.firstChild);
    countrySel.value = '';
  }
  sortHosts();
  paintTagChips();
  render();
})();
