(() => {
  const root = document.getElementById('rxtEdit');
  const ta = document.getElementById('rxtJson');
  if (!root || !ta) return;

  const hosts = (() => {
    try { return JSON.parse(document.getElementById('rxtHosts')?.textContent || '[]'); }
    catch (_) { return []; }
  })();
  const byId = new Map(hosts.map((host) => [String(host.uuid || '').toLowerCase(), host]));
  const mode = root.dataset.mode || 'new';
  const saveUrl = root.dataset.saveUrl || '';
  const listUrl = root.dataset.listUrl || '';
  const editBase = root.dataset.editBase || '';

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));

  const dark = document.documentElement.getAttribute('data-theme') === 'dark';
  let cm = null;
  if (typeof CodeMirror !== 'undefined') {
    cm = CodeMirror.fromTextArea(ta, {
      mode: { name: 'javascript', json: true },
      theme: dark ? 'monokai' : 'default',
      lineNumbers: true,
      matchBrackets: true,
      autoCloseBrackets: true,
      styleActiveLine: true,
      foldGutter: true,
      gutters: ['CodeMirror-linenumbers', 'CodeMirror-foldgutter'],
      tabSize: 2,
      indentUnit: 2,
    });
  }

  const text = () => (cm ? cm.getValue() : ta.value);
  const setText = (value) => {
    if (cm) cm.setValue(value);
    else ta.value = value;
  };

  const showError = (message) => {
    const el = document.getElementById('rxtError');
    if (!message) {
      el.classList.add('hidden');
      el.textContent = '';
      return;
    }
    el.textContent = message;
    el.classList.remove('hidden');
  };

  const readDoc = () => {
    let doc;
    try {
      doc = JSON.parse(text());
    } catch (e) {
      return { error: e.message || 'Невалидный JSON' };
    }
    if (!doc || typeof doc !== 'object' || Array.isArray(doc)) {
      return { error: 'Корень шаблона должен быть объектом JSON' };
    }
    return { doc };
  };

  const statusOf = (host) => {
    if (!host) return { cls: 'rxt-bad', text: 'нет хоста' };
    if (host.disabled) return { cls: 'rxt-bad', text: 'выключен' };
    if (!host.hidden) return { cls: 'rxt-warn', text: 'не скрыт' };
    return { cls: 'rxt-ok', text: 'скрыт' };
  };

  const renderPanel = () => {
    const panel = document.getElementById('rxtPanel');
    const parsed = readDoc();
    if (parsed.error) {
      panel.innerHTML = `<p class="rxt-note">${esc(parsed.error)}</p>`;
      return;
    }
    const doc = parsed.doc;
    const groups = doc.remnawave && Array.isArray(doc.remnawave.injectHosts)
      ? doc.remnawave.injectHosts
      : [];
    const templateUuid = String(root.dataset.uuid || '').toLowerCase();
    const virtual = hosts.filter((host) => String(host.templateUuid || '').toLowerCase() === templateUuid && templateUuid);
    const parts = [];

    if (mode === 'edit') {
      parts.push('<div class="rxt-block"><div class="rxt-group-title">Этот шаблон выбран у хостов</div>');
      if (!virtual.length) {
        parts.push('<p class="rxt-note">Ни один хост не использует этот шаблон.</p>');
      } else {
        virtual.forEach((host) => {
          parts.push(`<div class="rxt-host"><span class="rxt-host-name" title="${esc(host.remark)}">${esc(host.remark || host.uuid)}</span><span class="rxt-status ${host.hidden ? 'rxt-warn' : 'rxt-ok'}">${host.hidden ? 'скрыт' : 'в подписке'}</span></div>`);
        });
      }
      parts.push('</div>');
    }

    if (!groups.length) {
      parts.push('<p class="rxt-note">injectHosts нет — шаблон в списке обычных. Добавьте массив remnawave.injectHosts в JSON, и здесь появятся группы.</p>');
      panel.innerHTML = parts.join('');
      return;
    }

    const uuidGroups = [];
    let bound = 0;
    let missing = 0;
    const seenUuid = new Set();
    groups.forEach((group, index) => {
      const selector = group && group.selector && typeof group.selector === 'object' ? group.selector : {};
      if (selector.type !== 'uuids') return;
      uuidGroups.push(index);
      (Array.isArray(selector.values) ? selector.values : []).forEach((uid) => {
        const key = String(uid || '').toLowerCase();
        if (!key || seenUuid.has(key)) return;
        seenUuid.add(key);
        if (byId.has(key)) bound += 1;
        else missing += 1;
      });
    });
    if (seenUuid.size) {
      parts.push(`<div class="rxt-stats"><span>в панели <b>${bound}</b></span>${missing ? `<span class="rxt-miss">нет хоста <b>${missing}</b></span>` : '<span>все UUID на месте</span>'}</div>`);
    }

    groups.forEach((group, index) => {
      const selector = group && group.selector && typeof group.selector === 'object' ? group.selector : {};
      const type = selector.type || '—';
      const selectFrom = group.selectFrom || 'HIDDEN';
      const tag = group.tagPrefix
        ? `tagPrefix ${group.tagPrefix}`
        : (group.useHostRemarkAsTag ? 'тег = название' : (group.useHostTagAsTag ? 'тег = тег хоста' : 'тег не задан'));
      parts.push(`<div class="rxt-group"><div class="rxt-group-title">Группа ${index + 1} · ${esc(type)} · ${esc(selectFrom)}</div><p class="rxt-note">${esc(tag)}</p>`);
      if (selectFrom === 'NOT_HIDDEN') {
        parts.push('<p class="rxt-note">selectFrom = NOT_HIDDEN: скрытые хосты в эту группу не попадут.</p>');
      }
      if (type === 'uuids') {
        const values = Array.isArray(selector.values) ? selector.values : [];
        if (!values.length) parts.push('<p class="rxt-note">UUID пока нет.</p>');
        values.forEach((uid) => {
          const host = byId.get(String(uid).toLowerCase());
          const st = statusOf(host);
          const title = host ? (host.remark || host.uuid) : String(uid);
          parts.push(`<div class="rxt-host"><span class="rxt-host-name" title="${esc(title)}">${esc(title)}</span><code>${esc(String(uid).slice(0, 8))}</code><span class="rxt-status ${st.cls}">${st.text}</span><button type="button" class="tw-btn tw-btn-ghost tw-btn-icon-sm" data-drop="${index}" data-uuid="${esc(uid)}" title="Убрать UUID">×</button></div>`);
        });
      } else if (type === 'remarkRegex' || type === 'tagRegex') {
        let matched = 0;
        let broken = false;
        try {
          const re = new RegExp(selector.pattern || '');
          hosts.forEach((host) => {
            if (!host.hidden || host.disabled) return;
            const source = type === 'remarkRegex' ? (host.remark || '') : (host.tags || []).join('\n');
            const hit = type === 'tagRegex'
              ? (host.tags || []).some((tag) => re.test(tag))
              : re.test(source);
            if (hit) matched += 1;
          });
        } catch (_) {
          broken = true;
        }
        parts.push(`<p class="rxt-note">${broken ? 'Регулярное выражение не разбирается.' : `Скрытых включённых совпадений: ${matched}.`}</p>`);
      } else if (type === 'sameTagAsRecipient') {
        parts.push('<p class="rxt-note">Хосты с тем же тегом, что у виртуального хоста. Список зависит от хоста, которому назначен шаблон.</p>');
      }
      parts.push('</div>');
    });

    const hidden = hosts.filter((host) => host.hidden);
    parts.push('<div class="rxt-group"><div class="rxt-group-title">Добавить скрытый хост</div>');
    if (!uuidGroups.length) {
      parts.push('<p class="rxt-note">Чтобы добавить UUID, в injectHosts нужна группа с selector.type = uuids.</p></div>');
    } else if (!hidden.length) {
      parts.push('<p class="rxt-note">Скрытых хостов нет. Сначала отметьте хост как скрытый в разделе «Хосты».</p></div>');
    } else {
      const options = uuidGroups.map((index) => `<option value="${index}">Группа ${index + 1}</option>`).join('');
      parts.push(`<label class="block"><span class="tw-label">Группа uuids</span><select class="tw-input" id="rxtGroup">${options}</select></label>`);
      parts.push('<input class="tw-input" id="rxtHostSearch" placeholder="Название или UUID" autocomplete="off">');
      parts.push('<div class="rxt-pick" id="rxtPick"></div>');
      parts.push('<button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" id="rxtAdd">Добавить выбранные</button></div>');
    }
    panel.innerHTML = parts.join('');
    bindPanel(hidden);
  };

  const fillPick = (hidden) => {
    const pick = document.getElementById('rxtPick');
    const groupSel = document.getElementById('rxtGroup');
    if (!pick || !groupSel) return;
    const parsed = readDoc();
    const index = Number(groupSel.value);
    const values = new Set();
    if (!parsed.error) {
      const group = parsed.doc.remnawave.injectHosts[index];
      const list = group && group.selector && Array.isArray(group.selector.values) ? group.selector.values : [];
      list.forEach((uid) => values.add(String(uid).toLowerCase()));
    }
    const q = String(document.getElementById('rxtHostSearch')?.value || '').trim().toLowerCase();
    pick.innerHTML = '';
    hidden.forEach((host) => {
      if (values.has(String(host.uuid).toLowerCase())) return;
      const hay = `${host.remark} ${host.uuid}`.toLowerCase();
      if (q && !hay.includes(q)) return;
      const row = document.createElement('label');
      row.innerHTML = `<input type="checkbox" value="${esc(host.uuid)}"><span class="rxt-host-name">${esc(host.remark || host.uuid)}${host.disabled ? ' · выключен' : ''}</span>`;
      pick.appendChild(row);
    });
    if (!pick.children.length) {
      pick.innerHTML = '<p class="rxt-note">Нечего добавить: скрытые хосты уже в этой группе или не найдены.</p>';
    }
  };

  const writeDoc = (doc) => {
    setText(JSON.stringify(doc, null, 2));
    renderPanel();
  };

  const bindPanel = (hidden) => {
    document.getElementById('rxtPanel').querySelectorAll('[data-drop]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const parsed = readDoc();
        if (parsed.error) return;
        const index = Number(btn.dataset.drop);
        const group = parsed.doc.remnawave.injectHosts[index];
        if (!group || !group.selector || !Array.isArray(group.selector.values)) return;
        const drop = String(btn.dataset.uuid || '').toLowerCase();
        group.selector.values = group.selector.values.filter((uid) => String(uid).toLowerCase() !== drop);
        writeDoc(parsed.doc);
      });
    });
    const groupSel = document.getElementById('rxtGroup');
    const search = document.getElementById('rxtHostSearch');
    if (groupSel) {
      fillPick(hidden);
      groupSel.addEventListener('change', () => fillPick(hidden));
    }
    if (search) search.addEventListener('input', () => fillPick(hidden));
    document.getElementById('rxtAdd')?.addEventListener('click', () => {
      const parsed = readDoc();
      if (parsed.error) {
        showError(parsed.error);
        return;
      }
      const index = Number(document.getElementById('rxtGroup').value);
      const group = parsed.doc.remnawave.injectHosts[index];
      if (!group.selector || typeof group.selector !== 'object') group.selector = { type: 'uuids', values: [] };
      if (!Array.isArray(group.selector.values)) group.selector.values = [];
      const have = new Set(group.selector.values.map((uid) => String(uid).toLowerCase()));
      document.querySelectorAll('#rxtPick input:checked').forEach((box) => {
        const uid = box.value;
        const host = byId.get(uid.toLowerCase());
        if (!host || !host.hidden || have.has(uid.toLowerCase())) return;
        group.selector.values.push(uid);
        have.add(uid.toLowerCase());
      });
      showError('');
      writeDoc(parsed.doc);
    });
  };

  let timer = 0;
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(renderPanel, 180);
  };
  if (cm) cm.on('change', schedule);
  else ta.addEventListener('input', schedule);

  document.getElementById('rxtFormat')?.addEventListener('click', () => {
    const parsed = readDoc();
    if (parsed.error) {
      showError(parsed.error);
      return;
    }
    showError('');
    writeDoc(parsed.doc);
  });

  const nameOk = (name) => /^[A-Za-z0-9_ -]{2,255}$/.test(name);

  document.getElementById('rxtSave')?.addEventListener('click', async () => {
    const name = document.getElementById('rxtName').value.trim();
    if (!nameOk(name)) {
      showError('Имя: 2–255 символов, латиница, цифры, пробел, _ и -');
      return;
    }
    const parsed = readDoc();
    if (parsed.error) {
      showError(parsed.error);
      return;
    }
    const btn = document.getElementById('rxtSave');
    btn.disabled = true;
    showError('');
    try {
      const resp = await fetch(saveUrl, {
        method: mode === 'new' ? 'POST' : 'PATCH',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({ name, templateJson: parsed.doc }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) {
        showError(data.error || 'Не удалось сохранить шаблон');
        return;
      }
      if (mode === 'new' && data.template && data.template.uuid) {
        location.href = editBase.replace('__UUID__', data.template.uuid);
        return;
      }
      showError('');
      btn.textContent = 'Сохранено';
      setTimeout(() => { btn.textContent = 'Сохранить'; }, 1200);
    } catch (_) {
      showError('Сеть недоступна');
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById('rxtDelete')?.addEventListener('click', async () => {
    const name = document.getElementById('rxtName').value.trim() || 'шаблон';
    if (!confirm(`Удалить шаблон «${name}»?`)) return;
    const resp = await fetch(saveUrl, { method: 'DELETE', credentials: 'same-origin', headers: { Accept: 'application/json' } });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      showError(data.error || 'Не удалось удалить шаблон');
      return;
    }
    location.href = listUrl;
  });

  renderPanel();
})();
