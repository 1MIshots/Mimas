(function () {
  const dataEl = document.getElementById('notesData');
  const root = document.getElementById('notesRoot');
  if (!dataEl || !root) return;
  const catalog = JSON.parse(dataEl.textContent || '{}');
  let notes = Array.isArray(catalog.notes) ? catalog.notes.slice() : [];
  const colors = Array.isArray(catalog.colors) ? catalog.colors : ['sand'];
  const $ = (id) => document.getElementById(id);
  const modal = $('notesModal');
  let editing = null;
  let color = 'sand';
  let dateMode = 'all';
  let tagMode = 'all';
  let dragId = 0;
  let orderBusy = false;

  const DATES = [
    ['all', 'Все'],
    ['today', 'Сегодня'],
    ['7', '7 дней'],
    ['30', '30 дней'],
  ];

  function icons() {
    if (window.lucide && typeof lucide.createIcons === 'function') {
      try { lucide.createIcons(); } catch (_) {}
    }
  }

  function plural(n, one, few, many) {
    const n10 = n % 10;
    const n100 = n % 100;
    if (n10 === 1 && n100 !== 11) return one;
    if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
    return many;
  }

  function ago(iso) {
    const then = new Date(iso);
    if (Number.isNaN(then.getTime())) return '';
    const sec = Math.max(0, (Date.now() - then.getTime()) / 1000);
    if (sec < 60) return 'только что';
    const min = Math.floor(sec / 60);
    if (min < 60) return min + ' ' + plural(min, 'минуту', 'минуты', 'минут') + ' назад';
    const hours = Math.floor(min / 60);
    if (hours < 24) return hours + ' ' + plural(hours, 'час', 'часа', 'часов') + ' назад';
    const days = Math.floor(hours / 24);
    return days + ' ' + plural(days, 'день', 'дня', 'дней') + ' назад';
  }

  function localStamp(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleString('ru-RU', {
      day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
    });
  }

  function whenLine(iso) {
    const stamp = localStamp(iso);
    const rel = ago(iso);
    return stamp && rel ? stamp + ' · ' + rel : (stamp || rel);
  }

  function sortNotes() {
    notes.sort((a, b) => {
      if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1;
      if (a.position !== b.position) return a.position - b.position;
      return b.id - a.id;
    });
  }

  function knownTags() {
    const seen = [];
    notes.forEach((note) => {
      (note.tags || []).forEach((tag) => {
        if (tag && !seen.some((item) => item.toLowerCase() === tag.toLowerCase())) seen.push(tag);
      });
    });
    seen.sort((a, b) => a.localeCompare(b, 'ru'));
    return seen;
  }

  function matchesDate(note) {
    if (dateMode === 'all') return true;
    const then = new Date(note.createdAt);
    if (Number.isNaN(then.getTime())) return false;
    const now = new Date();
    if (dateMode === 'today') {
      return then.getFullYear() === now.getFullYear()
        && then.getMonth() === now.getMonth()
        && then.getDate() === now.getDate();
    }
    const days = Number(dateMode);
    return (now.getTime() - then.getTime()) <= days * 86400000;
  }

  function matchesFilters(note) {
    if (tagMode !== 'all' && !(note.tags || []).some((tag) => tag.toLowerCase() === tagMode.toLowerCase())) return false;
    if (!matchesDate(note)) return false;
    const q = ($('notesSearch').value || '').trim().toLowerCase();
    if (!q) return true;
    const blob = [note.title, note.body, (note.tags || []).join(' ')].join(' ').toLowerCase();
    return blob.includes(q);
  }

  function paintTabs() {
    const dates = $('notesDateTabs');
    const tags = $('notesTagTabs');
    if (dates) {
      dates.replaceChildren();
      DATES.forEach((item) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'rw-tab tw-btn tw-btn-sm' + (dateMode === item[0] ? ' rw-tab-active' : '');
        btn.dataset.date = item[0];
        btn.textContent = item[1];
        dates.appendChild(btn);
      });
    }
    if (tags) {
      tags.replaceChildren();
      const all = document.createElement('button');
      all.type = 'button';
      all.className = 'rw-tab tw-btn tw-btn-sm' + (tagMode === 'all' ? ' rw-tab-active' : '');
      all.dataset.tag = 'all';
      all.textContent = 'Все';
      tags.appendChild(all);
      knownTags().forEach((tag) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'rw-tab tw-btn tw-btn-sm' + (tagMode.toLowerCase() === tag.toLowerCase() ? ' rw-tab-active' : '');
        btn.dataset.tag = tag;
        btn.textContent = tag;
        tags.appendChild(btn);
      });
    }
  }

  function tile(note) {
    const card = document.createElement('article');
    card.className = 'note-tile tw-card' + (note.pinned ? ' is-pinned' : '');
    card.dataset.id = String(note.id);
    card.dataset.tone = note.color || 'sand';
    card.dataset.noteItem = '1';
    const head = document.createElement('div');
    head.className = 'note-head';
    const grip = document.createElement('span');
    grip.className = 'note-grip';
    grip.draggable = !orderBusy;
    grip.dataset.noteDrag = '1';
    grip.title = 'Перетащите';
    grip.innerHTML = '<i data-lucide="grip-vertical" class="w-3.5 h-3.5"></i>';
    const title = document.createElement('div');
    title.className = 'note-title';
    title.textContent = note.title || '—';
    const pin = document.createElement('button');
    pin.type = 'button';
    pin.className = 'tw-btn tw-btn-ghost tw-btn-icon-sm note-pin';
    pin.title = note.pinned ? 'Открепить' : 'Закрепить';
    pin.innerHTML = '<i data-lucide="pin" class="w-3.5 h-3.5"></i>';
    pin.addEventListener('click', (e) => {
      e.stopPropagation();
      saveNote(Object.assign({}, note, { pinned: !note.pinned }));
    });
    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'tw-btn tw-btn-ghost tw-btn-icon-sm';
    editBtn.title = 'Редактировать';
    editBtn.innerHTML = '<i data-lucide="pencil" class="w-3.5 h-3.5"></i>';
    editBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      openEditor(note);
    });
    head.append(grip, title, editBtn, pin);
    const preview = document.createElement('p');
    preview.className = 'note-preview';
    preview.textContent = note.body || '';
    if (!note.body) preview.classList.add('hidden');
    const tags = document.createElement('div');
    tags.className = 'note-tags';
    (note.tags || []).forEach((tag) => {
      const chip = document.createElement('span');
      chip.className = 'note-tag';
      chip.textContent = tag;
      tags.appendChild(chip);
    });
    const meta = document.createElement('div');
    meta.className = 'note-meta';
    const created = document.createElement('span');
    created.textContent = whenLine(note.createdAt);
    created.title = 'Создано, местное время';
    meta.appendChild(created);
    if (note.updatedAt && note.updatedAt !== note.createdAt) {
      const edited = document.createElement('span');
      edited.textContent = 'изменено ' + ago(note.updatedAt);
      meta.appendChild(edited);
    }
    card.append(head, preview, tags, meta);
    card.addEventListener('click', (e) => {
      if (e.target.closest('[data-note-drag], .note-pin, button')) return;
      openView(note);
    });
    return card;
  }

  function section(title, items) {
    const box = document.createElement('section');
    box.className = 'notes-section';
    box.dataset.pinned = items[0] && items[0].pinned ? '1' : '0';
    if (title) {
      const h = document.createElement('h2');
      h.className = 'notes-section-title';
      h.textContent = title;
      box.appendChild(h);
    }
    const grid = document.createElement('div');
    grid.className = 'notes-grid';
    grid.dataset.pinned = box.dataset.pinned;
    items.forEach((note) => grid.appendChild(tile(note)));
    box.appendChild(grid);
    return box;
  }

  function render() {
    paintTabs();
    const board = $('notesBoard');
    const shown = notes.filter(matchesFilters);
    const pinned = shown.filter((note) => note.pinned);
    const rest = shown.filter((note) => !note.pinned);
    board.replaceChildren();
    if (pinned.length) board.appendChild(section('Закреплённые', pinned));
    if (rest.length) board.appendChild(section(pinned.length ? 'Остальные' : '', rest));
    $('notesEmpty').classList.toggle('hidden', shown.length > 0);
    $('notesEmpty').textContent = notes.length ? 'Ничего не найдено' : 'Заметок пока нет';
    const n = notes.length;
    $('notesLead').textContent = n
      ? n + ' ' + (n % 10 === 1 && n % 100 !== 11 ? 'заметка' : (n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14) ? 'заметки' : 'заметок')) + '. Закреплённые сверху, остальные можно перетаскивать.'
      : 'Общая доска. Закреплённые держатся сверху.';
    icons();
  }

  function showError(text) {
    const box = $('notesError');
    box.textContent = text || '';
    box.classList.toggle('hidden', !text);
  }

  function tagTokens() {
    const seen = [];
    String($('notesTags').value || '').split(/[,;]+/).forEach((part) => {
      const tag = part.trim();
      if (tag && !seen.some((item) => item.toLowerCase() === tag.toLowerCase())) seen.push(tag);
    });
    return seen;
  }

  function paintTagPick() {
    const box = $('notesTagPick');
    const selected = new Set(tagTokens().map((tag) => tag.toLowerCase()));
    box.replaceChildren();
    knownTags().forEach((tag) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = selected.has(tag.toLowerCase()) ? 'is-on' : '';
      btn.textContent = tag;
      btn.addEventListener('click', () => {
        const list = tagTokens();
        const idx = list.findIndex((item) => item.toLowerCase() === tag.toLowerCase());
        if (idx >= 0) list.splice(idx, 1);
        else if (list.length < 8) list.push(tag);
        $('notesTags').value = list.join(', ');
        paintTagPick();
      });
      box.appendChild(btn);
    });
  }

  function paintColors() {
    const box = $('notesColors');
    box.replaceChildren();
    colors.forEach((tone) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'notes-swatch' + (color === tone ? ' is-on' : '');
      btn.dataset.tone = tone;
      btn.title = tone;
      btn.addEventListener('click', () => {
        color = tone;
        paintColors();
      });
      box.appendChild(btn);
    });
  }

  function modalBox() {
    return modal.querySelector('.notes-modal');
  }

  function setPaper(note) {
    const box = modalBox();
    if (!box) return;
    if (note) {
      box.classList.add('is-view');
      box.dataset.tone = note.color || 'sand';
    } else {
      box.classList.remove('is-view');
      delete box.dataset.tone;
    }
  }

  function setMode(mode) {
    $('notesForm').classList.toggle('hidden', mode !== 'edit');
    $('notesView').classList.toggle('hidden', mode !== 'view');
  }

  function openView(note) {
    if (!note) return;
    editing = note;
    setMode('view');
    setPaper(note);
    $('notesTitle').textContent = note.title || 'Заметка';
    const body = $('notesViewBody');
    const empty = !String(note.body || '').trim();
    body.textContent = empty ? 'Без текста' : note.body;
    body.classList.toggle('is-empty', empty);
    const copyBtn = $('notesCopy');
    if (copyBtn) {
      copyBtn.disabled = empty;
      const label = copyBtn.querySelector('span');
      if (label) label.textContent = 'Копировать';
    }
    const tags = $('notesViewTags');
    tags.replaceChildren();
    (note.tags || []).forEach((tag) => {
      const chip = document.createElement('span');
      chip.className = 'note-tag';
      chip.textContent = tag;
      tags.appendChild(chip);
    });
    const when = $('notesViewWhen');
    when.textContent = note.createdAt ? ('Создано ' + whenLine(note.createdAt)) : '';
    if (note.updatedAt && note.updatedAt !== note.createdAt) {
      when.textContent += (when.textContent ? ' · ' : '') + 'изменено ' + ago(note.updatedAt);
    }
    modal.classList.add('is-open');
    modal.setAttribute('aria-hidden', 'false');
    icons();
  }

  async function copyBody() {
    const text = editing && editing.body ? String(editing.body) : '';
    if (!text.trim()) {
      if (window.adminToast) window.adminToast('В заметке нет текста', 'error');
      return;
    }
    const btn = $('notesCopy');
    const label = btn ? btn.querySelector('span') : null;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const area = document.createElement('textarea');
        area.value = text;
        area.setAttribute('readonly', '');
        area.style.position = 'fixed';
        area.style.left = '-9999px';
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        area.remove();
      }
      if (label) label.textContent = 'Скопировано';
      if (window.adminToast) window.adminToast('Текст скопирован');
      window.setTimeout(() => {
        if (label && modal.classList.contains('is-open')) label.textContent = 'Копировать';
      }, 1600);
    } catch (_) {
      if (window.adminToast) window.adminToast('Не удалось скопировать', 'error');
    }
  }

  function openEditor(note) {
    setPaper(null);
    setMode('edit');
    editing = note && note.id ? note : null;
    color = (note && note.color) || 'sand';
    showError('');
    $('notesTitle').textContent = editing ? 'Заметка' : 'Новая заметка';
    $('notesTitleInput').value = note ? (note.title || '') : '';
    $('notesBody').value = note ? (note.body || '') : '';
    $('notesTags').value = note && note.tags ? note.tags.join(', ') : '';
    $('notesPinned').checked = !!(note && note.pinned);
    $('notesDelete').classList.toggle('hidden', !editing);
    const when = $('notesWhen');
    if (editing && editing.createdAt) {
      when.textContent = 'Создано ' + whenLine(editing.createdAt);
      when.classList.remove('hidden');
    } else {
      when.classList.add('hidden');
    }
    paintColors();
    paintTagPick();
    modal.classList.add('is-open');
    modal.setAttribute('aria-hidden', 'false');
    $('notesTitleInput').focus();
    icons();
  }

  function closeEditor() {
    modal.classList.remove('is-open');
    modal.setAttribute('aria-hidden', 'true');
    setPaper(null);
    editing = null;
  }

  async function saveNote(fields) {
    const url = fields.id
      ? root.dataset.itemUrl.replace(/\/0$/, '/' + fields.id)
      : root.dataset.createUrl;
    const resp = await fetch(url, {
      method: fields.id ? 'PATCH' : 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fields),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || 'Не удалось сохранить');
    const note = data.note;
    const idx = notes.findIndex((item) => item.id === note.id);
    if (idx >= 0) notes[idx] = note;
    else notes.unshift(note);
    sortNotes();
    render();
    return note;
  }

  async function submitForm(e) {
    e.preventDefault();
    const btn = $('notesSave');
    btn.disabled = true;
    try {
      const wasNew = !editing;
      const note = await saveNote({
        id: editing ? editing.id : undefined,
        title: $('notesTitleInput').value.trim(),
        body: $('notesBody').value,
        color: color,
        tags: tagTokens(),
        pinned: $('notesPinned').checked,
      });
      if (wasNew) openView(note);
      else closeEditor();
    } catch (err) {
      showError(err.message || String(err));
    } finally {
      btn.disabled = false;
    }
  }

  async function removeNote() {
    if (!editing || !window.confirm('Удалить заметку?')) return;
    const resp = await fetch(root.dataset.itemUrl.replace(/\/0$/, '/' + editing.id), {
      method: 'DELETE',
      credentials: 'same-origin',
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      showError(data.error || 'Не удалось удалить');
      return;
    }
    notes = notes.filter((item) => item.id !== editing.id);
    closeEditor();
    render();
  }

  function groupIds(pinned) {
    return notes.filter((note) => !!note.pinned === !!pinned).map((note) => note.id);
  }

  async function persistGroup(pinned, ids, snapshot) {
    orderBusy = true;
    try {
      const resp = await fetch(root.dataset.reorderUrl, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pinned: !!pinned, ids: ids }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Не удалось сохранить порядок');
      if (Array.isArray(data.notes)) notes = data.notes;
      sortNotes();
    } catch (err) {
      notes = snapshot;
      if (window.adminToast) window.adminToast(err.message || 'Ошибка порядка', 'error');
    } finally {
      orderBusy = false;
      render();
    }
  }

  function bindDrag() {
    const board = $('notesBoard');
    board.addEventListener('dragstart', (e) => {
      const grip = e.target.closest('[data-note-drag]');
      if (!grip || orderBusy) {
        e.preventDefault();
        return;
      }
      const card = grip.closest('[data-note-item]');
      if (!card) return;
      dragId = Number(card.dataset.id);
      card.classList.add('is-dragging');
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', String(dragId));
    });
    board.addEventListener('dragend', () => {
      dragId = 0;
      board.querySelectorAll('.is-dragging, .is-drop-target').forEach((el) => {
        el.classList.remove('is-dragging', 'is-drop-target');
      });
    });
    board.addEventListener('dragover', (e) => {
      if (!dragId) return;
      const card = e.target.closest('[data-note-item]');
      if (!card || Number(card.dataset.id) === dragId) return;
      const from = notes.find((note) => note.id === dragId);
      const to = notes.find((note) => note.id === Number(card.dataset.id));
      if (!from || !to || !!from.pinned !== !!to.pinned) return;
      e.preventDefault();
      board.querySelectorAll('.is-drop-target').forEach((el) => el.classList.remove('is-drop-target'));
      card.classList.add('is-drop-target');
    });
    board.addEventListener('drop', (e) => {
      const card = e.target.closest('[data-note-item]');
      if (!card || !dragId) return;
      const fromNote = notes.find((note) => note.id === dragId);
      const toNote = notes.find((note) => note.id === Number(card.dataset.id));
      dragId = 0;
      if (!fromNote || !toNote || fromNote.id === toNote.id || !!fromNote.pinned !== !!toNote.pinned) return;
      e.preventDefault();
      const pinned = !!fromNote.pinned;
      const ids = groupIds(pinned);
      const from = ids.indexOf(fromNote.id);
      const to = ids.indexOf(toNote.id);
      if (from < 0 || to < 0) return;
      ids.splice(from, 1);
      ids.splice(to, 0, fromNote.id);
      const snapshot = notes.map((note) => Object.assign({}, note));
      ids.forEach((id, index) => {
        const note = notes.find((item) => item.id === id);
        if (note) note.position = index;
      });
      sortNotes();
      render();
      persistGroup(pinned, ids, snapshot);
    });
  }

  $('notesCreate').addEventListener('click', () => openEditor(null));
  $('notesClose').addEventListener('click', closeEditor);
  $('notesViewClose').addEventListener('click', closeEditor);
  $('notesCopy').addEventListener('click', copyBody);
  $('notesToEdit').addEventListener('click', () => { if (editing) openEditor(editing); });
  $('notesCancel').addEventListener('click', closeEditor);
  $('notesDelete').addEventListener('click', removeNote);
  $('notesForm').addEventListener('submit', submitForm);
  $('notesTags').addEventListener('input', paintTagPick);
  $('notesSearch').addEventListener('input', render);
  $('notesDateTabs').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-date]');
    if (!btn || btn.dataset.date === dateMode) return;
    dateMode = btn.dataset.date;
    render();
  });
  $('notesTagTabs').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-tag]');
    if (!btn || btn.dataset.tag === tagMode) return;
    tagMode = btn.dataset.tag;
    render();
  });
  modal.addEventListener('click', (e) => { if (e.target === modal) closeEditor(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && modal.classList.contains('is-open')) closeEditor();
  });
  bindDrag();
  sortNotes();
  render();
  setInterval(() => {
    document.querySelectorAll('.note-meta span').forEach(() => {});
    render();
  }, 60000);
})();
