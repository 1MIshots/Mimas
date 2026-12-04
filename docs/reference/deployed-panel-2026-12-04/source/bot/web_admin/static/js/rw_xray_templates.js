(() => {
  const grid = document.getElementById('rxtGrid');
  const tabs = document.getElementById('rxtTabs');
  const empty = document.getElementById('rxtEmpty');
  if (!grid || !tabs) return;

  let counts = { plain: 0, advanced: 0 };
  try {
    counts = JSON.parse(document.getElementById('rxtCounts')?.textContent || '{}');
  } catch (_) {}

  const modes = [
    { id: 'plain', label: 'Шаблоны Xray JSON', count: counts.plain || 0 },
    { id: 'advanced', label: 'Xray JSON – Advanced', count: counts.advanced || 0 },
  ];
  let mode = 'plain';
  try {
    if (sessionStorage.getItem('rxt-filter') === 'advanced') mode = 'advanced';
  } catch (_) {}

  const apply = () => {
    let shown = 0;
    grid.querySelectorAll('.rxt-card').forEach((card) => {
      const advanced = card.dataset.advanced === '1';
      const on = mode === 'advanced' ? advanced : !advanced;
      card.classList.toggle('hidden', !on);
      if (on) shown += 1;
    });
    if (!empty) return;
    empty.classList.toggle('hidden', shown > 0);
    empty.textContent = mode === 'advanced'
      ? 'Шаблонов с injectHosts пока нет.'
      : 'Обычных шаблонов без injectHosts нет.';
  };

  const renderTabs = () => {
    tabs.innerHTML = '';
    modes.forEach((item) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'rw-tab tw-btn tw-btn-sm' + (mode === item.id ? ' rw-tab-active' : '');
      btn.textContent = `${item.label} · ${item.count}`;
      btn.addEventListener('click', () => {
        mode = item.id;
        try { sessionStorage.setItem('rxt-filter', mode); } catch (_) {}
        renderTabs();
        apply();
      });
      tabs.appendChild(btn);
    });
  };

  renderTabs();
  apply();
})();
