/* JSON-редактор профиля: Monaco на ПК, CodeMirror 5 на телефоне и пока Monaco
   не загружен. Monaco тянется с CDN только при первом открытии вкладки JSON
   или окна изменений, поэтому страница профиля не тяжелеет.
   API: RwJsonCodeEditor.create(opts) → editor, RwJsonCodeEditor.openDiff(opts). */
(function (global) {
  'use strict';

  const MONACO_BASE = 'https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min';
  let monacoPromise = null;

  function isDark() {
    return document.documentElement.getAttribute('data-theme') === 'dark';
  }
  function wantsMonaco() {
    return !!(global.matchMedia && global.matchMedia('(pointer: fine)').matches && global.innerWidth >= 768);
  }
  function onThemeChange(cb) {
    const obs = new MutationObserver(() => cb(isDark()));
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    return obs;
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = src;
      s.onload = resolve;
      s.onerror = () => reject(new Error('Не удалось загрузить ' + src));
      document.head.appendChild(s);
    });
  }

  function loadMonaco() {
    if (global.monaco && global.monaco.editor) return Promise.resolve(global.monaco);
    if (monacoPromise) return monacoPromise;
    monacoPromise = (async () => {
      // Воркер с CDN нельзя создать напрямую (другой origin) — заворачиваем в blob
      const workerSrc = `self.MonacoEnvironment={baseUrl:'${MONACO_BASE}/'};importScripts('${MONACO_BASE}/vs/base/worker/workerMain.js');`;
      const workerUrl = URL.createObjectURL(new Blob([workerSrc], { type: 'text/javascript' }));
      global.MonacoEnvironment = { getWorkerUrl: () => workerUrl };
      await loadScript(MONACO_BASE + '/vs/loader.js');
      const amdRequire = global.require;
      amdRequire.config({ paths: { vs: MONACO_BASE + '/vs' } });
      const monaco = await new Promise((resolve, reject) => {
        amdRequire(['vs/editor/editor.main'], () => resolve(global.monaco), reject);
      });
      // UMD-библиотеки, подгружаемые позже (Sortable, Chart.js), иначе
      // зарегистрируются как AMD-модули и не появятся в window
      if (global.define) global.define.amd = undefined;
      monaco.languages.json.jsonDefaults.setDiagnosticsOptions({
        validate: true, allowComments: false, trailingCommas: 'error', schemas: [],
      });
      return monaco;
    })().catch(e => {
      monacoPromise = null;
      throw e;
    });
    return monacoPromise;
  }

  const MONACO_OPTIONS = {
    language: 'json',
    automaticLayout: true,
    minimap: { enabled: false },
    fontSize: 12.5,
    fontFamily: 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
    tabSize: 2,
    insertSpaces: true,
    wordWrap: 'on',
    folding: true,
    showFoldingControls: 'always',
    formatOnPaste: true,
    scrollBeyondLastLine: false,
    renderLineHighlight: 'all',
    bracketPairColorization: { enabled: true },
    guides: { bracketPairs: true, indentation: true },
    stickyScroll: { enabled: true },
    scrollbar: { useShadows: false, verticalScrollbarSize: 10, horizontalScrollbarSize: 10 },
    mouseWheelZoom: true,
  };

  /* ── CodeMirror 5: ошибка JSON на строке ── */
  function jsonErrorPos(text) {
    try { JSON.parse(text); return null; } catch (e) {
      const msg = String(e.message || '');
      let m = msg.match(/line (\d+) column (\d+)/i);
      if (m) return { line: +m[1] - 1, ch: +m[2] - 1, message: msg };
      m = msg.match(/position (\d+)/i);
      if (m) {
        const before = text.slice(0, +m[1]).split('\n');
        return { line: before.length - 1, ch: before[before.length - 1].length, message: msg };
      }
      return { line: text.split('\n').length - 1, ch: 0, message: msg };
    }
  }

  function createCodeMirror(textarea, onChange) {
    if (typeof CodeMirror === 'undefined') return null;
    const cm = CodeMirror.fromTextArea(textarea, {
      mode: { name: 'javascript', json: true },
      theme: isDark() ? 'monokai' : 'default',
      lineNumbers: true,
      matchBrackets: true,
      autoCloseBrackets: true,
      styleActiveLine: true,
      lineWrapping: true,
      tabSize: 2,
      foldGutter: true,
      gutters: ['CodeMirror-linenumbers', 'CodeMirror-foldgutter', 'rw-json-err-gutter'],
      extraKeys: { 'Ctrl-F': 'findPersistent', 'Cmd-F': 'findPersistent', 'Ctrl-H': 'replace', 'Cmd-Alt-F': 'replace' },
    });
    let errLine = null;
    let lintTimer = null;
    const lint = () => {
      if (errLine !== null) {
        cm.removeLineClass(errLine, 'background', 'rw-json-err-line');
        cm.setGutterMarker(errLine, 'rw-json-err-gutter', null);
        errLine = null;
      }
      const err = jsonErrorPos(cm.getValue());
      if (!err) return;
      errLine = Math.min(err.line, cm.lineCount() - 1);
      cm.addLineClass(errLine, 'background', 'rw-json-err-line');
      const mark = document.createElement('span');
      mark.className = 'rw-json-err-mark';
      mark.title = err.message;
      mark.textContent = '●';
      cm.setGutterMarker(errLine, 'rw-json-err-gutter', mark);
    };
    cm.on('change', () => {
      onChange();
      clearTimeout(lintTimer);
      lintTimer = setTimeout(lint, 400);
    });
    onThemeChange(dark => cm.setOption('theme', dark ? 'monokai' : 'default'));
    setTimeout(lint, 0);
    return cm;
  }

  /* ── редактор вкладки JSON ── */
  function create(opts) {
    const textarea = opts.textarea;
    const host = opts.host;
    const onChange = opts.onChange || (() => {});
    let cm = createCodeMirror(textarea, onChange);
    let mon = null;
    let monaco = null;
    let upgrading = null;
    let fsAnchor = null;

    const api = {
      get kind() { return mon ? 'monaco' : cm ? 'codemirror' : 'textarea'; },
      getValue() {
        if (mon) return mon.getValue();
        return cm ? cm.getValue() : textarea.value;
      },
      // Через edit-операцию, а не setValue: история Ctrl+Z сохраняется
      setValue(text) {
        if (mon) {
          const model = mon.getModel();
          if (model.getValue() === text) return;
          model.pushEditOperations([], [{ range: model.getFullModelRange(), text }], () => null);
          return;
        }
        if (cm) cm.setValue(text); else textarea.value = text;
      },
      refresh() {
        if (mon) mon.layout(); else if (cm) cm.refresh();
      },
      focus() {
        if (mon) mon.focus(); else if (cm) cm.focus(); else textarea.focus();
      },
      find() {
        if (mon) { mon.focus(); mon.getAction('actions.find')?.run(); return; }
        if (cm && cm.execCommand) { cm.focus(); try { cm.execCommand('findPersistent'); } catch (_) {} }
      },
      foldAll(fold) {
        if (mon) { mon.focus(); mon.getAction(fold ? 'editor.foldLevel2' : 'editor.unfoldAll')?.run(); return; }
        if (!cm) return;
        try {
          cm.execCommand(fold ? 'foldAll' : 'unfoldAll');
          // Корневой объект оставляем раскрытым: видны log, inbounds, routing…
          if (fold) cm.foldCode(CodeMirror.Pos(0, 0), null, 'unfold');
        } catch (_) {}
      },
      // На время полного экрана host уходит в body: предок .tw-anim создаёт свой
      // stacking context, и z-index внутри него не поднимет редактор над меню
      toggleFullscreen(force) {
        const on = force === undefined ? !host.classList.contains('is-fullscreen') : !!force;
        if (on === host.classList.contains('is-fullscreen')) return on;
        if (on) {
          fsAnchor = document.createComment('rw-json-editor');
          host.parentNode.insertBefore(fsAnchor, host);
          document.body.appendChild(host);
        } else if (fsAnchor && fsAnchor.parentNode) {
          fsAnchor.parentNode.insertBefore(host, fsAnchor);
          fsAnchor.remove();
          fsAnchor = null;
        }
        host.classList.toggle('is-fullscreen', on);
        document.body.classList.toggle('rw-json-fs-lock', on);
        opts.onFullscreen && opts.onFullscreen(on);
        setTimeout(() => api.refresh(), 30);
        return on;
      },
      // Переход на Monaco без потери текста и без события change
      upgrade() {
        if (mon || !wantsMonaco()) return Promise.resolve(api);
        if (upgrading) return upgrading;
        upgrading = loadMonaco().then(m => {
          monaco = m;
          const value = api.getValue();
          const box = document.createElement('div');
          box.className = 'rw-json-monaco';
          host.querySelector('.rw-json-surface').appendChild(box);
          mon = monaco.editor.create(box, { ...MONACO_OPTIONS, value, theme: isDark() ? 'vs-dark' : 'vs' });
          mon.onDidChangeModelContent(() => onChange());
          onThemeChange(dark => monaco.editor.setTheme(dark ? 'vs-dark' : 'vs'));
          if (cm) cm.getWrapperElement().style.display = 'none';
          else textarea.style.display = 'none';
          host.classList.add('is-monaco');
          opts.onUpgrade && opts.onUpgrade('monaco');
          return api;
        }).catch(e => {
          console.warn('[rw-json] Monaco не загрузился, остаёмся на CodeMirror:', e);
          return api;
        });
        return upgrading;
      },
    };
    return api;
  }

  /* ── окно «Что изменилось» ── */
  function lineDiff(a, b) {
    let start = 0;
    while (start < a.length && start < b.length && a[start] === b[start]) start++;
    let endA = a.length;
    let endB = b.length;
    while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) { endA--; endB--; }
    const midA = a.slice(start, endA);
    const midB = b.slice(start, endB);
    const ops = [];
    for (let i = 0; i < start; i++) ops.push([' ', a[i]]);
    if (midA.length * midB.length > 4e6) {
      midA.forEach(l => ops.push(['-', l]));
      midB.forEach(l => ops.push(['+', l]));
    } else {
      const n = midA.length;
      const m = midB.length;
      const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
      for (let i = n - 1; i >= 0; i--) {
        for (let j = m - 1; j >= 0; j--) {
          dp[i][j] = midA[i] === midB[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
        }
      }
      let i = 0;
      let j = 0;
      while (i < n || j < m) {
        if (i < n && j < m && midA[i] === midB[j]) { ops.push([' ', midA[i]]); i++; j++; }
        else if (j < m && (i >= n || dp[i][j + 1] >= dp[i + 1][j])) { ops.push(['+', midB[j]]); j++; }
        else { ops.push(['-', midA[i]]); i++; }
      }
    }
    for (let i = endA; i < a.length; i++) ops.push([' ', a[i]]);
    return ops;
  }

  function diffStats(original, modified) {
    const ops = lineDiff(original.split('\n'), modified.split('\n'));
    return {
      ops,
      added: ops.filter(o => o[0] === '+').length,
      removed: ops.filter(o => o[0] === '-').length,
    };
  }

  function esc(s) {
    return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  }

  // Простой построчный diff (телефон или без Monaco): изменения и по 3 строки контекста
  function renderPlainDiff(container, ops) {
    const keep = new Uint8Array(ops.length);
    ops.forEach((o, i) => {
      if (o[0] === ' ') return;
      for (let k = Math.max(0, i - 3); k <= Math.min(ops.length - 1, i + 3); k++) keep[k] = 1;
    });
    let html = '';
    let gap = false;
    let lnA = 0;
    let lnB = 0;
    ops.forEach((o, i) => {
      if (o[0] !== '+') lnA++;
      if (o[0] !== '-') lnB++;
      if (!keep[i]) { gap = true; return; }
      if (gap) { html += '<div class="rw-diff-gap">⋯</div>'; gap = false; }
      const cls = o[0] === '+' ? ' is-add' : o[0] === '-' ? ' is-del' : '';
      const num = o[0] === '+' ? lnB : lnA;
      html += `<div class="rw-diff-line${cls}"><span class="rw-diff-num">${num}</span><span class="rw-diff-sign">${o[0] === ' ' ? '' : o[0]}</span><span class="rw-diff-text">${esc(o[1]) || ' '}</span></div>`;
    });
    container.innerHTML = `<div class="rw-diff-plain">${html}</div>`;
  }

  /* opts: { container, original, modified } → Promise<{ dispose, stats, kind }> */
  async function openDiff(opts) {
    const container = opts.container;
    const stats = diffStats(opts.original, opts.modified);
    container.innerHTML = '';
    if (wantsMonaco()) {
      try {
        const monaco = await loadMonaco();
        const ed = monaco.editor.createDiffEditor(container, {
          readOnly: true,
          originalEditable: false,
          automaticLayout: true,
          renderSideBySide: container.clientWidth >= 900,
          minimap: { enabled: false },
          fontSize: 12,
          scrollBeyondLastLine: false,
          hideUnchangedRegions: { enabled: true, contextLineCount: 3, minimumLineCount: 5 },
          theme: isDark() ? 'vs-dark' : 'vs',
        });
        const original = monaco.editor.createModel(opts.original, 'json');
        const modified = monaco.editor.createModel(opts.modified, 'json');
        ed.setModel({ original, modified });
        return {
          kind: 'monaco',
          stats,
          dispose() { ed.dispose(); original.dispose(); modified.dispose(); container.innerHTML = ''; },
        };
      } catch (e) {
        console.warn('[rw-json] diff: Monaco недоступен', e);
      }
    }
    renderPlainDiff(container, stats.ops);
    return { kind: 'plain', stats, dispose() { container.innerHTML = ''; } };
  }

  global.RwJsonCodeEditor = { create, openDiff, loadMonaco, diffStats };
})(window);
