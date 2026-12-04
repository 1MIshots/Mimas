/* Remnawave config profile editor — Xray JSON */
(function () {
  'use strict';

  const root = document.getElementById('rwPeRoot');
  if (!root) return;
  const Core = window.RwProfileCore;

  // Секретный путь берём из data-атрибута шаблона (Jinja подставляет его там),
  // т.к. статический JS не видит {{ }} и глобальный SECRET_PATH может быть ещё не
  // определён на момент выполнения этого скрипта.
  let secretPath = root.dataset.secretPath;
  if (secretPath === undefined) {
    secretPath = (typeof SECRET_PATH !== 'undefined' && SECRET_PATH) ? SECRET_PATH : '';
  }
  // cleanPath: '' (нет секретного пути) → запросы вида '/api/...';
  // иначе '/<secret>' → '/<secret>/api/...'. Без двойного слэша (//api = другой хост).
  const cleanPath = secretPath ? (secretPath.startsWith('/') ? secretPath : '/' + secretPath) : '';

  const MODE = root.dataset.mode || 'new';
  const PROFILE_UUID = root.dataset.uuid || '';
  const initialEl = document.getElementById('rwPeInitialConfig');

  let config = {};
  let jsonEd = null;
  let modalCtx = null;
  let wildcardCerts = [];

  // Внутри формы RAW зовётся tcp/tcpSettings; в сохранённый JSON уходит raw/rawSettings
  // (RwProfileCore.canonicalStream), как пишут Remnawave и актуальный Xray.
  const NETWORKS = [
    { value: 'tcp', label: 'RAW (TCP)' },
    { value: 'ws', label: 'WebSocket' },
    { value: 'xhttp', label: 'XHTTP' },
    { value: 'grpc', label: 'gRPC' },
  ];
  const NETWORK_VALUES = NETWORKS.map(n => n.value);
  const TRANSPORT_KEYS = { tcp: 'tcpSettings', ws: 'wsSettings', xhttp: 'xhttpSettings', grpc: 'grpcSettings' };
  /* Поля xhttp, которые в Xray ≥25.9 хранятся в xhttpSettings.extra. */
  const XHTTP_ROOT_KEYS = new Set(['path', 'host', 'mode']);
  const XHTTP_EXTRA_FIELD_KEYS = [
    'headers', 'xPaddingBytes', 'xPaddingObfsMode', 'xPaddingKey', 'xPaddingHeader',
    'xPaddingPlacement', 'xPaddingMethod', 'uplinkHTTPMethod', 'sessionPlacement', 'sessionKey',
    'seqPlacement', 'seqKey', 'uplinkDataPlacement', 'uplinkDataKey', 'uplinkChunkSize',
    'scMaxEachPostBytes', 'scMinPostsIntervalMs', 'scMaxBufferedPosts', 'scStreamUpServerSecs',
    'serverMaxHeaderBytes', 'noGRPCHeader', 'noSSEHeader', 'xmux', 'downloadSettings',
  ];
  const XHTTP_INBOUND_SKIP = new Set(['noGRPCHeader', 'scMinPostsIntervalMs', 'xmux', 'downloadSettings']);
  const XHTTP_PLACEMENT_OPTS = ['', 'queryInHeader', 'query', 'header', 'cookie'];
  const XHTTP_PLACEMENT_SESSION_OPTS = ['', 'path', 'query', 'header', 'cookie'];
  const XHTTP_PADDING_METHOD_OPTS = ['', 'repeat-x', 'tokenish'];
  const UPLINK_HTTP_METHODS = ['', 'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'];
  const TRANSPORT_FIELD_LABELS = {
    path: 'Путь (path)', host: 'Host', mode: 'Режим (mode)', headers: 'Заголовки (JSON)',
    serviceName: 'Имя сервиса (serviceName)', authority: 'Authority (:authority)', multiMode: 'Мультирежим',
    userAgent: 'User-Agent', idleTimeout: 'Таймаут простоя (с)', healthCheckTimeout: 'Health-check (с)',
    permitWithoutStream: 'Разрешить без потока', initialWindowsSize: 'Начальный размер окна',
    xPaddingBytes: 'X-Padding Bytes', xPaddingObfsMode: 'X-Padding Obfs Mode', xPaddingKey: 'X-Padding Key',
    xPaddingHeader: 'X-Padding Header', xPaddingPlacement: 'X-Padding Placement', xPaddingMethod: 'X-Padding Method',
    uplinkHTTPMethod: 'HTTP-метод uplink', sessionPlacement: 'Размещение сессии', sessionKey: 'Ключ сессии',
    seqPlacement: 'Размещение последовательности', seqKey: 'Ключ последовательности',
    uplinkDataPlacement: 'Размещение данных uplink', uplinkDataKey: 'Ключ данных uplink',
    uplinkChunkSize: 'Размер чанка uplink', scMaxEachPostBytes: 'SC: макс. байт на POST',
    scMinPostsIntervalMs: 'SC: мин. интервал POST (мс)', scMaxBufferedPosts: 'SC: макс. буферизованных POST',
    scStreamUpServerSecs: 'SC: stream-up сервера (с)', serverMaxHeaderBytes: 'Макс. заголовок сервера (байт)',
    noGRPCHeader: 'Без заголовка gRPC (клиент)', noSSEHeader: 'Без заголовка SSE',
    xmux: 'XMUX (JSON)', downloadSettings: 'downloadSettings (JSON, клиент)',
  };
  const INBOUND_TRANSPORT_SCHEMA = {
    tcp: [
      { key: 'headerType', kind: 'select', options: ['none', 'http'], label: 'header type' },
      { key: 'header', kind: 'json', label: 'HTTP obfuscation (header JSON)', showIf: 'httpHeader' },
    ],
    ws: [
      { key: 'path', kind: 'text', placeholder: '/' },
      { key: 'host', kind: 'text', placeholder: 'cdn.example.com' },
      { key: 'headers', kind: 'json', placeholder: '{"Host":"cdn.example.com"}' },
    ],
    grpc: [
      { key: 'serviceName', kind: 'text' }, { key: 'authority', kind: 'text' }, { key: 'multiMode', kind: 'bool' },
      { key: 'userAgent', kind: 'text' }, { key: 'idleTimeout', kind: 'number' },
      { key: 'healthCheckTimeout', kind: 'number' }, { key: 'permitWithoutStream', kind: 'bool' },
      { key: 'initialWindowsSize', kind: 'number' },
    ],
    xhttp: [
      { key: 'path', kind: 'text', level: 'root', placeholder: '/v1/' },
      { key: 'host', kind: 'text', level: 'root', placeholder: 'cdn.example.com' },
      { key: 'mode', kind: 'select', level: 'root', options: ['auto', 'packet-up', 'stream-up', 'stream-one'] },
      { key: 'xPaddingObfsMode', kind: 'bool', level: 'extra', section: 'xpadding' },
      { key: 'xPaddingBytes', kind: 'text', level: 'extra', section: 'xpadding', placeholder: '100-1000' },
      { key: 'xPaddingKey', kind: 'text', level: 'extra', section: 'xpaddingAdvanced' },
      { key: 'xPaddingHeader', kind: 'text', level: 'extra', section: 'xpaddingAdvanced' },
      { key: 'xPaddingPlacement', kind: 'select', level: 'extra', section: 'xpaddingAdvanced', options: XHTTP_PLACEMENT_OPTS },
      { key: 'xPaddingMethod', kind: 'select', level: 'extra', section: 'xpaddingAdvanced', options: XHTTP_PADDING_METHOD_OPTS },
      { key: 'headers', kind: 'json', level: 'extra', placeholder: '{"Referer":"https://example.com"}' },
      { key: 'uplinkHTTPMethod', kind: 'select', level: 'extra', options: UPLINK_HTTP_METHODS },
      { key: 'sessionPlacement', kind: 'select', level: 'extra', options: XHTTP_PLACEMENT_SESSION_OPTS },
      { key: 'sessionKey', kind: 'text', level: 'extra' },
      { key: 'seqPlacement', kind: 'select', level: 'extra', options: XHTTP_PLACEMENT_SESSION_OPTS },
      { key: 'seqKey', kind: 'text', level: 'extra' },
      { key: 'uplinkDataPlacement', kind: 'select', level: 'extra', options: XHTTP_PLACEMENT_SESSION_OPTS },
      { key: 'uplinkDataKey', kind: 'text', level: 'extra' },
      { key: 'uplinkChunkSize', kind: 'text', level: 'extra' },
      { key: 'scMaxEachPostBytes', kind: 'text', level: 'extra' },
      { key: 'scMinPostsIntervalMs', kind: 'text', level: 'extra' },
      { key: 'scMaxBufferedPosts', kind: 'text', level: 'extra' },
      { key: 'scStreamUpServerSecs', kind: 'text', level: 'extra' },
      { key: 'serverMaxHeaderBytes', kind: 'number', level: 'extra' },
      { key: 'noGRPCHeader', kind: 'bool', level: 'extra' },
      { key: 'noSSEHeader', kind: 'bool', level: 'extra' },
      { key: 'xmux', kind: 'json', level: 'extra', placeholder: '{"maxConcurrency":"16-32"}' },
      { key: 'downloadSettings', kind: 'json', level: 'extra' },
    ],
  };
  const HYSTERIA_CONGESTION = ['reno', 'bbr', 'brutal', 'force-brutal'];
  // Задержка перед тем, как набранный вручную JSON применится к форме
  const JSON_APPLY_DELAY_MS = 600;

  // network в правиле маршрутизации — это L4, а не транспорт. Xray принимает
  // только нижний регистр: "TCP,UDP" правило не сматчит.
  const RULE_NETWORKS = [
    ['', '— любой —'],
    ['tcp', 'TCP'],
    ['udp', 'UDP'],
    ['tcp,udp', 'TCP,UDP'],
  ];
  function normalizeRuleNetwork(v) {
    const s = String(v || '').toLowerCase().replace(/\s+/g, '');
    if (!s) return '';
    const parts = s.split(',').filter(p => p === 'tcp' || p === 'udp');
    // tcp,udp в любом порядке приводим к одному виду — иначе select не выберется
    const uniq = [...new Set(parts)];
    if (!uniq.length) return '';
    return uniq.includes('tcp') && uniq.includes('udp') ? 'tcp,udp' : uniq[0];
  }

  // Инбаунды/прокси: vless, trojan, shadowsocks, hysteria (нативный Xray, не hysteria2).
  // vmess вырезан из выбора; если уже лежит в JSON — оставляем в селекте, чтобы Save не сменил протокол.
  const INBOUND_PROTOCOLS = ['vless', 'trojan', 'shadowsocks', 'hysteria'];
  const OUTBOUND_PROTOCOLS = ['freedom', 'blackhole', 'vless', 'trojan', 'shadowsocks', 'socks', 'http', 'hysteria', 'wireguard'];
  const WG_DOMAIN_STRATEGY = ['ForceIP', 'ForceIPv4', 'ForceIPv4v6', 'ForceIPv6', 'ForceIPv6v4'];
  // streamSettings.sockopt.domainStrategy — резолв адреса аутбаунда, не routing.domainStrategy.
  const SOCKOPT_DOMAIN_STRATEGY = [
    'AsIs', 'UseIP', 'UseIPv4', 'UseIPv6', 'UseIPv4v6', 'UseIPv6v4',
    'ForceIP', 'ForceIPv4', 'ForceIPv6', 'ForceIPv4v6', 'ForceIPv6v4',
  ];
  // settings.domainStrategy у freedom — тот же набор, что у sockopt.
  const FREEDOM_DOMAIN_STRATEGY = SOCKOPT_DOMAIN_STRATEGY;
  const FREEDOM_FINAL_RULES_EXAMPLE = [
    { ip: ['::/0'], action: 'block' },
    { ip: ['geoip:private'], action: 'block' },
    { action: 'allow' },
  ];
  // Поля sockopt, у которых есть свои контролы; остальное — в JSON-поле «прочие».
  const INBOUND_SOCKOPT_FORM_KEYS = ['acceptProxyProtocol', 'trustedXForwardedFor'];
  const OUTBOUND_SOCKOPT_FORM_KEYS = ['domainStrategy', 'dialerProxy'];
  // Примеры для JSON-полей: кнопка «Пример» подставляет их в поле с этим id.
  const JSON_SAMPLES = {
    rwPeLogError: '/var/log/remnanode/error.log',
    rwPeLogAccess: '/var/log/remnanode/access.log',
    rwPeMSockoptRest: { tcpFastOpen: true, tcpKeepAliveIdle: 300, tcpKeepAliveInterval: 30, tcpCongestion: 'bbr', V6Only: false },
    rwPeMOutSockoptRest: { tcpFastOpen: true, tcpKeepAliveIdle: 300, tcpCongestion: 'bbr', tcpMptcp: true, interface: 'eth0', mark: 255 },
    rwPeMFinalmask: {
      tcp: [{ type: 'fragment', settings: { packets: 'tlshello', length: '100-200', interval: '10-20' } }],
      udp: [{ type: 'salamander', settings: { password: 'change-me' } }],
    },
    rwPeMFrNoises: [
      { type: 'rand', packet: '10-20', delay: '10-16' },
      { type: 'str', packet: 'hello', delay: '5' },
    ],
    rwPeMFrFinalRules: FREEDOM_FINAL_RULES_EXAMPLE,
    rwPeDnsHosts: {
      'domain:example.com': 'REDACTED_CONFIG_VALUE',
      'geosite:category-ads-all': 'REDACTED_CONFIG_VALUE',
      'dns.google': ['8.8.8.8', '8.8.4.4'],
    },
  };
  function jsonPlaceholder(id) {
    return JSON_SAMPLES[id] ? JSON.stringify(JSON_SAMPLES[id], null, 2) : '';
  }
  function sampleBtnHtml(id) {
    return `<button type="button" class="rw-pe-sample-btn" data-json-sample="${id}" title="Подставить пример"><i data-lucide="sparkles" class="w-3 h-3"></i> Пример</button>`;
  }
  function insertJsonSample(id) {
    const ta = document.getElementById(id);
    const sample = JSON_SAMPLES[id];
    if (!ta || sample === undefined) return;
    const text = typeof sample === 'string' ? sample : JSON.stringify(sample, null, 2);
    if (ta.value.trim() && ta.value.trim() !== text && !confirm('Заменить содержимое поля примером?')) return;
    ta.value = text;
    ta.dispatchEvent(new Event('input', { bubbles: true }));
    ta.focus();
  }

  // Аутбаунд: любые методы Xray. Инбаунд — без xchacha и без
  // 2022-blake3-chacha20-poly1305. Пароль инбаунда только у SS2022 (ключ сервера).
  const SS_METHODS = [
    'aes-256-gcm', 'aes-128-gcm', 'chacha20-poly1305', 'chacha20-ietf-poly1305',
    '2022-blake3-aes-256-gcm', '2022-blake3-aes-128-gcm', '2022-blake3-chacha20-poly1305',
  ];
  const SS_INBOUND_METHODS = [
    'aes-128-gcm', 'aes-256-gcm', 'chacha20-ietf-poly1305', 'chacha20-poly1305',
    '2022-blake3-aes-128-gcm', '2022-blake3-aes-256-gcm',
  ];
  const SS_2022_INBOUND_METHODS = new Set(['2022-blake3-aes-128-gcm', '2022-blake3-aes-256-gcm']);
  const SS_INBOUND_NETWORKS = [
    { value: 'tcp', label: 'TCP' },
    { value: 'udp', label: 'UDP' },
    { value: 'tcp,udp', label: 'TCP,UDP' },
  ];
  const UTLS_FP = ['chrome', 'firefox', 'safari', 'ios', 'android', 'edge', '360', 'qq', 'random', 'randomized', 'randomizednoalpn', 'unsafe'];
  const SECURITIES = ['none', 'tls', 'reality'];
  const REALITY_NETWORKS = new Set(['tcp', 'xhttp', 'grpc']);
  const DEFAULT_SNIFF_DEST = ['http', 'tls', 'quic'];
  const SNIFF_DEST_OPTS = ['http', 'tls', 'quic', 'fakedns'];
  const TRUSTED_XFF_PRESETS = ['CF-Connecting-IP', 'X-Real-IP', 'True-Client-IP', 'X-Client-IP'];
  const RANDOM_INBOUND_PORT_MIN = 10000;
  const RANDOM_INBOUND_PORT_MAX = 65535;
  const SS_2022_PREFIX = '2022-blake3-';
  const TLS_VERSIONS = ['1.0', '1.1', '1.2', '1.3'];
  const ALPN_OPTS = ['h3', 'h2', 'http/1.1'];
  const USAGE_OPTS = ['encipherment', 'verify', 'issue'];
  const TLS_CIPHERS = [
    'TLS_AES_128_GCM_SHA256', 'TLS_AES_256_GCM_SHA384', 'TLS_CHACHA20_POLY1305_SHA256',
    'REDACTED_SECRET_VALUE', 'REDACTED_SECRET_VALUE',
    'REDACTED_SECRET_VALUE', 'REDACTED_SECRET_VALUE',
    'REDACTED_SECRET_VALUE', 'REDACTED_SECRET_VALUE',
    'REDACTED_SECRET_VALUE', 'REDACTED_SECRET_VALUE',
    'REDACTED_SECRET_VALUE', 'REDACTED_SECRET_VALUE',
  ];

  function randomHex(len) {
    let s = '';
    const c = '0123456789abcdef';
    for (let i = 0; i < len; i++) s += c[Math.floor(Math.random() * 16)];
    return s;
  }
  function randomShortIds() {
    const lens = [0, 2, 4, 6, 8, 10, 12, 14, 16];
    return lens.map(l => randomHex(l));
  }
  function randomUuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const b = new Uint8Array(16);
    crypto.getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const h = [...b].map(x => x.toString(16).padStart(2, '0')).join('');
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
  }
  function randomB64(nbytes) {
    const b = new Uint8Array(nbytes);
    crypto.getRandomValues(b);
    let s = '';
    for (let i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
    return btoa(s).replace(/=+$/, '');
  }
  function generatePassword(len) {
    const letters = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ';
    const numbers = '0123456789';
    const special = '_';
    let password = special;
    for (let i = 1; i < (len || 24); i++) {
      const set = Math.random() < 0.7 ? letters : numbers;
      password += set[Math.floor(Math.random() * set.length)];
    }
    return password.split('').sort(() => Math.random() - 0.5).join('');
  }
  function generateSsPassword(method) {
    const m = String(method || '');
    if (m.includes('2022-blake3-aes-128')) return randomB64(16);
    if (m.startsWith(SS_2022_PREFIX)) return randomB64(32);
    return generatePassword(24);
  }
  function isSs2022InboundMethod(method) {
    return SS_2022_INBOUND_METHODS.has(String(method || ''));
  }
  function isDisallowedSsInboundMethod(method) {
    const m = String(method || '');
    return m.startsWith('x') || m === '2022-blake3-chacha20-poly1305';
  }
  function ssInboundNetwork(raw) {
    const s = String(raw || '').toLowerCase().replace(/\s+/g, '');
    if (s === 'udp') return 'udp';
    if (s === 'tcp') return 'tcp';
    return 'tcp,udp';
  }
  function ssInboundMethodOptionsHtml(current) {
    const cur = String(current || 'chacha20-ietf-poly1305');
    const opts = SS_INBOUND_METHODS.slice();
    if (cur && !opts.includes(cur)) opts.unshift(cur);
    return opts.map(m => `<option value="${esc(m)}"${cur === m ? ' selected' : ''}>${esc(m)}</option>`).join('');
  }
  function randomInboundPort() {
    const used = new Set((config.inbounds || []).map(ib => parseInt(ib.port, 10)).filter(n => Number.isFinite(n)));
    const range = RANDOM_INBOUND_PORT_MAX - RANDOM_INBOUND_PORT_MIN + 1;
    for (let i = 0; i < 50; i++) {
      const p = RANDOM_INBOUND_PORT_MIN + Math.floor(Math.random() * range);
      if (!used.has(p)) return p;
    }
    return RANDOM_INBOUND_PORT_MIN + Math.floor(Math.random() * range);
  }
  function pickInboundPort(preferred) {
    const used = new Set((config.inbounds || []).map(ib => parseInt(ib.port, 10)).filter(n => Number.isFinite(n)));
    const p = parseInt(preferred, 10);
    if (p && p > 0 && p <= 65535 && !used.has(p)) return p;
    return randomInboundPort();
  }
  function genBtn(id, title) {
    return `<button type="button" class="rw-pe-mini-btn" id="${id}" title="${esc(title)}"><i data-lucide="dices" class="w-3 h-3"></i></button>`;
  }
  function twSwitch(id, on, extraAttr) {
    return `<label class="tw-switch">
      <input type="checkbox" id="${id}" ${on ? 'checked' : ''}${extraAttr ? ' ' + extraAttr : ''}>
      <span class="track"></span><span class="thumb"></span>
    </label>`;
  }
  function twSwitchRow(id, on, label) {
    return `<div class="rw-pe-switch-row"><span>${label}</span>${twSwitch(id, on)}</div>`;
  }
  function chipRow(items, selected, dataAttr, wrapId) {
    const sel = new Set(selected || []);
    const inner = items.map(a => `<label class="rw-pe-chip ${sel.has(a) ? 'is-active' : ''}"><input type="checkbox" class="hidden" ${dataAttr}="${esc(a)}" ${sel.has(a) ? 'checked' : ''}>${esc(a)}</label>`).join('');
    return `<div class="rw-pe-chip-row"${wrapId ? ` id="${esc(wrapId)}"` : ''}>${inner}</div>`;
  }
  function inboundSecurityChoices(protocol, net) {
    const p = normalizeProtocol(protocol);
    if (p === 'hysteria') return ['tls'];
    if (p === 'shadowsocks') return ['none', 'tls'];
    if ((p === 'vless' || p === 'trojan') && !REALITY_NETWORKS.has(canonicalNetwork(net, p))) return ['none', 'tls'];
    return SECURITIES;
  }
  function coerceInboundCombo(d) {
    const p = normalizeProtocol(d.protocol);
    const ss = d.streamSettings = d.streamSettings || {};
    if (p === 'hysteria') {
      ss.network = 'hysteria';
      ss.security = 'tls';
      ss.hysteriaSettings = { ...(ss.hysteriaSettings || {}), version: 2 };
      if (!ss.finalmask) ss.finalmask = { quicParams: { congestion: 'bbr' } };
      ss.tlsSettings = ss.tlsSettings || { certificates: [{ certificateFile: '', keyFile: '' }] };
      ss.tlsSettings.alpn = ['h3'];
      return d;
    }
    const net = canonicalNetwork(ss.network, p);
    ss.network = net;
    if (p === 'shadowsocks' && ss.security === 'reality') ss.security = 'tls';
    if ((p === 'vless' || p === 'trojan') && ss.security === 'reality' && !REALITY_NETWORKS.has(net)) {
      ss.network = 'tcp';
    }
    return d;
  }

  const DEFAULT_LOG_LEVEL = 'none';

  const INBOUND_PRESETS = {
    vless_reality: {
      tag: 'VLESS_REALITY', port: 443, listen: '0.0.0.0', protocol: 'vless',
      settings: { clients: [], decryption: 'none' },
      sniffing: { enabled: true, destOverride: ['http', 'tls', 'quic'] },
      streamSettings: {
        network: 'raw', security: 'reality',
        realitySettings: { target: '', serverNames: [], shortIds: [''], privateKey: '', fingerprint: 'firefox' },
      },
    },
    vless_ws: {
      tag: 'VLESS_WS', port: 443, listen: '0.0.0.0', protocol: 'vless',
      settings: { clients: [], decryption: 'none' },
      sniffing: { enabled: true, destOverride: ['http', 'tls', 'quic'] },
      streamSettings: {
        network: 'ws', security: 'tls',
        wsSettings: { path: '/', host: '' },
        tlsSettings: { certificates: [{ certificateFile: '', keyFile: '' }] },
      },
    },
    shadowsocks: {
      tag: 'SS', port: 8388, listen: '0.0.0.0', protocol: 'shadowsocks',
      settings: { clients: [], method: 'chacha20-ietf-poly1305', network: 'tcp,udp' },
      sniffing: { enabled: true, destOverride: ['http', 'tls', 'quic'] },
    },
    trojan_tls: {
      tag: 'TROJAN', port: 443, listen: '0.0.0.0', protocol: 'trojan',
      settings: { clients: [] },
      sniffing: { enabled: true, destOverride: ['http', 'tls', 'quic'] },
      streamSettings: {
        network: 'raw', security: 'tls',
        tlsSettings: { certificates: [{ certificateFile: '', keyFile: '' }] },
      },
    },
    trojan_reality: {
      tag: 'TROJAN_REALITY', port: 443, listen: '0.0.0.0', protocol: 'trojan',
      settings: { clients: [] },
      sniffing: { enabled: true, destOverride: ['http', 'tls', 'quic'] },
      streamSettings: {
        network: 'raw', security: 'reality',
        realitySettings: { target: '', serverNames: [], shortIds: [''], privateKey: '', fingerprint: 'firefox' },
      },
    },
    hysteria: {
      tag: 'HYSTERIA', port: 443, listen: '0.0.0.0', protocol: 'hysteria',
      settings: { version: 2, clients: [] },
      sniffing: { enabled: true, destOverride: ['http', 'tls', 'quic'] },
      streamSettings: {
        network: 'hysteria', security: 'tls',
        hysteriaSettings: { version: 2 },
        finalmask: { quicParams: { congestion: 'bbr', debug: false } },
        tlsSettings: { alpn: ['h3'], certificates: [{ certificateFile: '', keyFile: '' }] },
      },
    },
  };

  const OUTBOUND_PRESETS = {
    freedom: { tag: 'DIRECT', protocol: 'freedom' },
    blackhole: { tag: 'BLOCK', protocol: 'blackhole' },
  };

  const RULE_PRESETS = {
    block_private: [
      { type: 'field', ip: ['geoip:private'], outboundTag: 'BLOCK' },
      { type: 'field', domain: ['geosite:private'], outboundTag: 'BLOCK' },
    ],
    block_bt: { type: 'field', protocol: ['bittorrent'], outboundTag: 'BLOCK' },
  };

  /* ── utils ── */
  function deepClone(o) { return JSON.parse(JSON.stringify(o)); }
  function esc(s) {
    return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function linesToArr(t) { return String(t || '').split('\n').map(s => s.trim()).filter(Boolean); }
  function arrToLines(a) { return Array.isArray(a) ? a.join('\n') : ''; }
  function val(id) { const e = document.getElementById(id); return e ? e.value : undefined; }
  function checked(id) { const e = document.getElementById(id); return e ? e.checked : undefined; }

  /* ── балансировщики (routing.balancers) и источники задержек ── */
  const BALANCER_STRATEGIES = [
    ['', 'по умолчанию (random)'],
    ['random', 'random — случайный'],
    ['roundRobin', 'roundRobin — по кругу'],
    ['leastPing', 'leastPing — минимальный пинг'],
    ['leastLoad', 'leastLoad — наименьшая нагрузка'],
  ];
  const OBSERVATION_EXCLUDED_PROTOCOLS = new Set(['freedom', 'blackhole', 'dns', 'loopback']);
  const PROBE_URL_DEFAULT = 'https://www.google.com/generate_204';

  function balancerNeedsObservation(b) {
    const t = b?.strategy?.type;
    return t === 'leastPing' || t === 'leastLoad';
  }
  function observableOutboundTags(c) {
    return (c.outbounds || [])
      .filter(ob => ob?.tag && !OBSERVATION_EXCLUDED_PROTOCOLS.has(normalizeProtocol(ob.protocol)))
      .map(ob => ob.tag);
  }
  // Наблюдать нужно аутбаунды, из которых балансировщики выбирают.
  function balancerSubjectSelectors(c) {
    const sel = new Set();
    for (const b of (c.routing?.balancers || [])) (b?.selector || []).forEach(s => s && sel.add(s));
    return sel.size ? [...sel] : observableOutboundTags(c);
  }
  function defaultObservatory(subjectSelector) {
    return { subjectSelector, probeURL: PROBE_URL_DEFAULT, probeInterval: '10m', enableConcurrency: true };
  }
  function defaultBurstObservatory(subjectSelector) {
    return {
      subjectSelector,
      pingConfig: { destination: PROBE_URL_DEFAULT, connectivity: '', interval: '1m', sampling: 3, timeout: '5s' },
    };
  }
  function ensureObservation(c) {
    if (c.observatory || c.burstObservatory) return false;
    if (!(c.routing?.balancers || []).some(balancerNeedsObservation)) return false;
    c.burstObservatory = defaultBurstObservatory(balancerSubjectSelectors(c));
    return true;
  }
  function balancerSelectorMatches(c, selector) {
    const tags = (c.outbounds || []).map(o => o.tag).filter(Boolean);
    return tags.filter(t => (selector || []).some(s => s && t.startsWith(s)));
  }

  function uniqueTag(base, existing) {
    const tags = new Set((existing || []).map(x => x.tag).filter(Boolean));
    const raw = String(base || 'IN').trim() || 'IN';
    if (!tags.has(raw)) return raw;
    const stem = raw.replace(/\d+$/, '') || raw;
    let i = 2;
    while (tags.has(`${stem}${i}`)) i++;
    return `${stem}${i}`;
  }

  function ensureConfigStructure(c) {
    if (!c || typeof c !== 'object') c = {};
    if (!c.log || typeof c.log !== 'object') c.log = {};
    if (!c.log.loglevel) c.log.loglevel = DEFAULT_LOG_LEVEL;
    if (!Array.isArray(c.inbounds)) c.inbounds = [];
    if (!Array.isArray(c.outbounds)) c.outbounds = [{ tag: 'DIRECT', protocol: 'freedom' }, { tag: 'BLOCK', protocol: 'blackhole' }];
    if (!c.routing || typeof c.routing !== 'object') c.routing = { domainStrategy: 'AsIs', rules: [] };
    if (!c.routing.domainStrategy) c.routing.domainStrategy = 'AsIs';
    if (!Array.isArray(c.routing.rules)) c.routing.rules = [];
    return c;
  }

  function splitDomainField(arr) {
    const matchers = [], plain = [];
    for (const d of (arr || [])) (/^(geosite:|regexp:|full:|domain:|ext:)/.test(d) ? matchers : plain).push(d);
    return { matchers, plain };
  }
  // Поле regexp показывает строку так же, как она выглядит внутри JSON.
  // «regexp:\\.ru$» в поле — это значение regexp:\.ru$, а не двойное экранирование.
  function unescapeRegexpLine(line) {
    const s = String(line || '');
    if (!s.startsWith('regexp:')) return s;
    return s.replace(/\\\\/g, '\\');
  }
  function escapeRegexpLine(line) {
    const s = unescapeRegexpLine(line);
    if (!s.startsWith('regexp:')) return s;
    return s.replace(/\\/g, '\\\\');
  }
  function normalizeRuleDomains(rule) {
    if (!rule || !Array.isArray(rule.domain)) return rule;
    let changed = false;
    const domain = rule.domain.map(item => {
      if (typeof item !== 'string') return item;
      const next = unescapeRegexpLine(item);
      if (next !== item) changed = true;
      return next;
    });
    return changed ? { ...rule, domain } : rule;
  }
  function splitIpField(arr) {
    const geoip = [], plain = [];
    for (const i of (arr || [])) (i.startsWith('geoip:') || i.startsWith('ext:') ? geoip : plain).push(i);
    return { geoip, plain };
  }
  /* Секции верхнего уровня, которые собираем сами. Остальные (policy, fakeDns,
     reverse, metrics…) сохраняются как есть.
     В режиме Telegram Free api и stats нода добавляет сама: их не пишем. */
  const MODELED_TOP_LEVEL_KEYS = new Set(['log', 'inbounds', 'outbounds', 'routing', 'dns', 'observatory', 'burstObservatory']);
  const LOCAL_MODE_STRIP_KEYS = ['api', 'stats'];

  function deepPruneEmpty(value) {
    if (value === null || value === undefined) return undefined;
    if (typeof value !== 'object') return value;
    if (Array.isArray(value)) return value.length ? value : undefined;
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (v === null || v === undefined) continue;
      if (typeof v === 'string' && !v.trim()) continue;
      const pruned = deepPruneEmpty(v);
      if (pruned === undefined) continue;
      if (typeof pruned === 'object' && !Array.isArray(pruned) && !Object.keys(pruned).length) continue;
      out[k] = pruned;
    }
    return Object.keys(out).length ? out : undefined;
  }
  function pruneStreamSettings(ss) {
    if (!ss || typeof ss !== 'object') return undefined;
    const sockopt = ss.sockopt;
    const pruned = deepPruneEmpty({ ...ss });
    if (!pruned) return undefined;
    if (sockopt && typeof sockopt === 'object') pruned.sockopt = sockopt;
    return Object.keys(pruned).length ? pruned : undefined;
  }
  function stripOutboundEnvelope(ob) {
    const out = { ...ob };
    for (const key of ['mux', 'proxySettings']) {
      if (!(key in out)) continue;
      const pruned = deepPruneEmpty(out[key]);
      if (pruned === undefined) delete out[key]; else out[key] = pruned;
    }
    if ('sendThrough' in out) {
      const st = String(out.sendThrough || '').trim();
      if (!st || st === '0.0.0.0') delete out.sendThrough;
    }
    if ('targetStrategy' in out && !out.targetStrategy) delete out.targetStrategy;
    if (out.streamSettings) {
      const ss = pruneStreamSettings(out.streamSettings);
      if (ss) out.streamSettings = ss; else delete out.streamSettings;
    }
    return out;
  }
  function stripUnmodeledTopLevel(c) {
    if (!c || typeof c !== 'object' || !root.dataset.saveUrl) return c;
    for (const key of LOCAL_MODE_STRIP_KEYS) delete c[key];
    return c;
  }
  function buildPersistedConfig(c) {
    c = cleanConfig(c);
    const out = {};
    if (c.log && typeof c.log === 'object') {
      const log = deepPruneEmpty({ ...c.log });
      if (log) out.log = log;
    }
    if (c.dns) {
      const dns = deepPruneEmpty({ ...c.dns });
      if (dns) out.dns = dns;
    }
    out.inbounds = c.inbounds || [];
    out.outbounds = c.outbounds || [];
    const routing = c.routing || { domainStrategy: 'AsIs', rules: [] };
    out.routing = Array.isArray(routing.rules)
      ? { ...routing, rules: routing.rules.map(normalizeRuleDomains) }
      : routing;
    if (Array.isArray(out.routing.balancers) && !out.routing.balancers.length) {
      out.routing = { ...out.routing };
      delete out.routing.balancers;
    }
    // connectivity: "" у burstObservatory значимо (проверка связности выключена) — не прореживаем.
    for (const key of ['observatory', 'burstObservatory']) {
      if (c[key] && typeof c[key] === 'object') out[key] = deepClone(c[key]);
    }
    for (const [key, value] of Object.entries(c)) {
      if (!MODELED_TOP_LEVEL_KEYS.has(key) && value !== undefined) out[key] = deepClone(value);
    }
    return out;
  }

  /* ── адаптер формата панели / Xray ≥25.9 ──
     Читаем legacy (vnext, servers, raw, hysteria2) и пишем плоский outbound
     + network tcp/hysteria + tcpSettings/hysteriaSettings/finalmask. */
  function normalizeProtocol(p) {
    const x = String(p || '').toLowerCase();
    if (x === 'hysteria2' || x === 'hy2') return 'hysteria';
    return x;
  }
  function protocolOptionsHtml(current, list) {
    const p = normalizeProtocol(current);
    const opts = list.includes(p) ? list : [p, ...list];
    return opts.map(x => `<option value="${x}"${p === x ? ' selected' : ''}>${x}</option>`).join('');
  }
  function isWireguardProtocol(p) {
    return normalizeProtocol(p) === 'wireguard';
  }
  function isHysteriaProtocol(p) {
    return normalizeProtocol(p) === 'hysteria';
  }
  function canonicalNetwork(net, protocol) {
    const t = String(net || '').toLowerCase();
    if (normalizeProtocol(protocol) === 'hysteria') return 'hysteria';
    if (!t || t === 'none' || t === 'raw' || t === 'tcp' || t === 'http') return 'tcp';
    if (t === 'hysteria' || t === 'hysteria2') return 'hysteria';
    if (NETWORK_VALUES.includes(t)) return t;
    return 'tcp';
  }
  function setOrDrop(obj, key, value) {
    if (value === '' || value === 0 || value === false || value === undefined || value === null) delete obj[key];
    else obj[key] = value;
  }
  function readOutboundEndpoint(ob) {
    const s = ob?.settings || {};
    if (s.address) return { address: String(s.address), port: parseInt(s.port, 10) || 443 };
    if (Array.isArray(s.vnext) && s.vnext[0]) {
      const vn = s.vnext[0];
      return { address: String(vn.address || ''), port: parseInt(vn.port, 10) || 443 };
    }
    if (Array.isArray(s.servers) && s.servers[0]) {
      const srv = s.servers[0];
      return { address: String(srv.address || ''), port: parseInt(srv.port, 10) || 443 };
    }
    return { address: '', port: 443 };
  }
  function readOutboundCredentials(ob) {
    const s = ob?.settings || {};
    const p = normalizeProtocol(ob?.protocol);
    if (p === 'vless' || p === 'vmess') {
      if (s.id) return { id: s.id, encryption: s.encryption || (p === 'vmess' ? 'auto' : 'none'), flow: s.flow || '' };
      const u = s.vnext?.[0]?.users?.[0] || {};
      return { id: u.id || '', encryption: u.encryption || (p === 'vmess' ? 'auto' : 'none'), flow: u.flow || '' };
    }
    const hs = ob?.streamSettings?.hysteriaSettings || {};
    const pass = s.password || s.servers?.[0]?.password || hs.auth || s.auth || '';
    const method = s.method || s.servers?.[0]?.method || 'chacha20-ietf-poly1305';
    return { password: pass, method };
  }
  function expandOutboundForEdit(ob) {
    if (!ob) return ob;
    if (ob.protocol === 'freedom' || ob.protocol === 'blackhole') {
      const d = deepClone(ob);
      normalizeStreamSettingsForEdit(d);
      return d;
    }
    const d = deepClone(ob);
    d.protocol = normalizeProtocol(d.protocol);
    if (d.protocol === 'wireguard') {
      const sockopt = d.streamSettings?.sockopt;
      if (sockopt && typeof sockopt === 'object') d.streamSettings = { sockopt };
      else delete d.streamSettings;
      return d;
    }
    const s = d.settings || {};
    const ep = readOutboundEndpoint(d);
    const cred = readOutboundCredentials(d);
    if (d.protocol === 'vless' || d.protocol === 'vmess') {
      // level, email и прочее из vnext[0].users[0] держим в плоском черновике:
      // при сохранении RwProfileCore вернёт их в users[0]
      const vn = (Array.isArray(s.vnext) && s.vnext[0]) || {};
      const user = (Array.isArray(vn.users) && vn.users[0]) || {};
      const { users: _users, ...vnRest } = vn;
      d.settings = { ...s, ...vnRest, ...user, address: ep.address, port: ep.port, id: cred.id, encryption: cred.encryption };
      if (cred.flow) d.settings.flow = cred.flow; else delete d.settings.flow;
      delete d.settings.vnext;
    } else if (d.protocol === 'trojan' || d.protocol === 'shadowsocks') {
      const srv = (Array.isArray(s.servers) && s.servers[0]) || {};
      d.settings = { ...s, ...srv, address: ep.address, port: ep.port, password: cred.password };
      if (d.protocol === 'shadowsocks') d.settings.method = cred.method;
      delete d.settings.servers;
    } else if (d.protocol === 'hysteria') {
      d.settings = { address: ep.address, port: ep.port, password: cred.password };
      const ss = d.streamSettings = d.streamSettings || {};
      ss.network = 'hysteria';
      ss.hysteriaSettings = { ...(ss.hysteriaSettings || {}), version: 2, auth: cred.password };
      if (!ss.finalmask) ss.finalmask = {};
    } else if (d.protocol === 'socks' || d.protocol === 'http') {
      d.settings = { ...s, address: ep.address, port: ep.port };
      if (cred.password) { d.settings.user = s.user || cred.password.split(':')[0] || ''; d.settings.pass = s.pass || cred.password; }
      delete d.settings.servers;
    }
    normalizeStreamSettingsForEdit(d);
    return d;
  }
  function expandInboundForEdit(ib) {
    if (!ib) return ib;
    const d = deepClone(ib);
    d.protocol = normalizeProtocol(d.protocol);
    normalizeStreamSettingsForEdit(d);
    if (d.protocol === 'hysteria') {
      d.settings = d.settings || {};
      if (d.settings.version == null) d.settings.version = 2;
      const ss = d.streamSettings = d.streamSettings || {};
      ss.network = 'hysteria';
      ss.security = 'tls';
      ss.hysteriaSettings = { ...(ss.hysteriaSettings || {}), version: 2 };
      if (!ss.finalmask) ss.finalmask = { quicParams: { congestion: 'bbr' } };
      // legacy obfs → finalmask.udp salamander
      if (d.settings.obfs?.type === 'salamander' && !ss.finalmask?.udp?.length) {
        ss.finalmask = ss.finalmask || {};
        ss.finalmask.udp = [{ type: 'salamander', settings: { password: d.settings.obfs.password || '' } }];
      }
    } else if (d.streamSettings?.xhttpSettings) {
      migrateXhttpRootToExtra(d.streamSettings.xhttpSettings);
    }
    if ((d.protocol === 'vless' || d.protocol === 'trojan') && Array.isArray(d.fallbacks) && !(d.settings?.fallbacks || []).length) {
      d.settings = d.settings || {};
      d.settings.fallbacks = d.fallbacks;
    }
    delete d.fallbacks;
    return d;
  }
  function parseFinalmaskParam(raw) {
    if (!raw) return null;
    try {
      const parsed = JSON.parse(decodeURIComponent(raw));
      if (parsed && typeof parsed === 'object') {
        if (parsed.quicParams || parsed.udp || parsed.tcp) return parsed;
        return { quicParams: parsed };
      }
    } catch (_) {}
    return null;
  }
  // header none — значение по умолчанию: в JSON его не пишем.
  function buildTcpSettings(ss, net) {
    const t = readTransport(ss, net);
    const base = { ...(ss.tcpSettings || ss.rawSettings || {}) };
    if (t.header?.type === 'http' && typeof t.header === 'object') base.header = { ...t.header, type: 'http' };
    else delete base.header;
    return Object.keys(base).length ? base : undefined;
  }
  function outboundTlsSettings(tlsIn, hysteria) {
    const tls = { ...(tlsIn || {}) };
    const fp = tls.fingerprint || tls.settings?.fingerprint;
    if (fp) tls.fingerprint = fp; else delete tls.fingerprint;
    if (tls.settings && typeof tls.settings === 'object') {
      const rest = { ...tls.settings };
      delete rest.fingerprint;
      if (Object.keys(rest).length) tls.settings = rest; else delete tls.settings;
    }
    if (!tls.allowInsecure) delete tls.allowInsecure;
    if (!tls.alpn?.length) {
      if (hysteria) tls.alpn = ['h3']; else delete tls.alpn;
    }
    return tls;
  }
  /* Берём исходный streamSettings целиком (sockopt, finalmask и всё, чего нет
     в форме) и переписываем только транспорт и security. */
  function buildOutboundStream(d) {
    const p = normalizeProtocol(d.protocol);
    const ss = d.streamSettings || {};
    const stream = { ...ss };
    for (const key of Object.values(TRANSPORT_KEYS)) delete stream[key];
    delete stream.rawSettings;
    if (p === 'hysteria') {
      const hs = { ...(ss.hysteriaSettings || {}), version: 2 };
      const auth = (d.settings?.password || hs.auth || '').trim();
      if (auth) hs.auth = auth; else delete hs.auth;
      stream.network = 'hysteria';
      stream.hysteriaSettings = hs;
      delete stream.realitySettings;
      const sni = (ss.tlsSettings?.serverName || '').trim();
      if (sni) {
        stream.security = 'tls';
        stream.tlsSettings = outboundTlsSettings({ ...ss.tlsSettings, serverName: sni }, true);
      } else {
        stream.security = 'none';
        delete stream.tlsSettings;
      }
      return stream;
    }
    delete stream.hysteriaSettings;
    const net = canonicalNetwork(ss.network, p);
    const sec = SECURITIES.includes(ss.security) ? ss.security : 'none';
    stream.network = net;
    stream.security = sec;
    if (net === 'tcp') {
      const tcp = buildTcpSettings(ss, net);
      if (tcp) stream.tcpSettings = tcp;
    } else if (net === 'ws') {
      const t = readTransport(ss, net);
      stream.wsSettings = { ...(ss.wsSettings || {}), path: t.path || '/', host: t.host || '' };
    } else if (net === 'xhttp') {
      const t = readTransport(ss, net);
      stream.xhttpSettings = { ...(ss.xhttpSettings || {}), path: t.path || '/', host: t.host || '', mode: t.mode || 'auto' };
    } else if (net === 'grpc') {
      const t = readTransport(ss, net);
      stream.grpcSettings = { ...(ss.grpcSettings || {}), serviceName: t.serviceName || '', authority: t.authority || '', multiMode: !!t.multiMode };
    }
    if (sec === 'reality') {
      const r = { ...(ss.realitySettings || {}) };
      const pass = r.password || r.publicKey;
      delete r.publicKey;
      if (pass) r.password = pass; else delete r.password;
      if (r.show === false) delete r.show;
      stream.realitySettings = r;
    } else delete stream.realitySettings;
    if (sec === 'tls') stream.tlsSettings = outboundTlsSettings(ss.tlsSettings, false);
    else delete stream.tlsSettings;
    return stream;
  }
  function validateConfig(c) {
    const issues = [];
    const tags = new Set();
    const allTags = [];
    for (const ib of (c.inbounds || [])) {
      if (!ib.tag) issues.push('Инбаунд без tag');
      else if (tags.has(ib.tag)) issues.push(`Дубликат tag: ${ib.tag}`);
      else { tags.add(ib.tag); allTags.push(ib.tag); }
      if (!ib.port) issues.push(`Инбаунд ${ib.tag || '?'}: не указан port`);
      const p = normalizeProtocol(ib.protocol);
      const ss = ib.streamSettings || {};
      if (p === 'hysteria' && ss.security && ss.security !== 'tls') {
        issues.push(`Инбаунд ${ib.tag || '?'}: Hysteria требует TLS`);
      }
      if ((p === 'vless' || p === 'trojan') && ss.security === 'reality' && !REALITY_NETWORKS.has(canonicalNetwork(ss.network, p))) {
        issues.push(`Инбаунд ${ib.tag || '?'}: REALITY только с tcp / xhttp / grpc`);
      }
      if (p === 'shadowsocks' && ss.security === 'reality') {
        issues.push(`Инбаунд ${ib.tag || '?'}: Shadowsocks не использует REALITY`);
      }
      if (p === 'shadowsocks') {
        const method = String(ib.settings?.method || '');
        if (isDisallowedSsInboundMethod(method)) {
          issues.push(`Инбаунд ${ib.tag || '?'}: метод ${method} панель не принимает (нет xchacha / 2022-blake3-chacha20-poly1305)`);
        }
        if (isSs2022InboundMethod(method) && !String(ib.settings?.password || '').trim()) {
          issues.push(`Инбаунд ${ib.tag || '?'}: SS2022 требует password инбаунда — ключ сервера (base64)`);
        }
      }
    }
    tags.clear();
    for (const ob of (c.outbounds || [])) {
      if (!ob.tag) issues.push('Аутбаунд без tag');
      else if (tags.has(ob.tag)) issues.push(`Дубликат tag: ${ob.tag}`);
      else tags.add(ob.tag);
      const p = normalizeProtocol(ob.protocol);
      if (p === 'freedom' || p === 'blackhole') continue;
      if (p === 'wireguard') {
        const s = ob.settings || {};
        if (!String(s.secretKey || '').trim()) issues.push(`Аутбаунд ${ob.tag}: WireGuard без secretKey`);
        if (!Array.isArray(s.peers) || !s.peers[0]?.publicKey || !s.peers[0]?.endpoint) {
          issues.push(`Аутбаунд ${ob.tag}: WireGuard без peer publicKey/endpoint`);
        }
        continue;
      }
      const ep = readOutboundEndpoint(ob);
      if (!ep.address) issues.push(`Аутбаунд ${ob.tag}: не указан address`);
      if (p === 'vless' || p === 'vmess') {
        const cred = readOutboundCredentials(ob);
        if (!cred.id) issues.push(`Аутбаунд ${ob.tag}: не указан UUID`);
      }
      if (p === 'trojan' || p === 'shadowsocks' || p === 'hysteria') {
        const cred = readOutboundCredentials(ob);
        if (!cred.password) issues.push(`Аутбаунд ${ob.tag}: не указан password/auth`);
      }
      const sec = ob.streamSettings?.security;
      if (sec === 'reality') {
        const r = ob.streamSettings?.realitySettings || {};
        if (!r.serverName) issues.push(`Аутбаунд ${ob.tag}: Reality без serverName`);
        if (!r.password && !r.publicKey) issues.push(`Аутбаунд ${ob.tag}: Reality без password (публичного ключа)`);
      }
    }
    const outTags = (c.outbounds || []).map(o => o.tag).filter(Boolean);
    const balancers = Array.isArray(c.routing?.balancers) ? c.routing.balancers : [];
    const balTags = new Set();
    for (const [i, b] of balancers.entries()) {
      const name = b?.tag ? `Балансировщик ${b.tag}` : `Балансировщик #${i + 1}`;
      if (!b?.tag) issues.push(`${name}: не указан tag`);
      else if (balTags.has(b.tag)) issues.push(`Дубликат tag балансировщика: ${b.tag}`);
      else if (outTags.includes(b.tag)) issues.push(`${name}: tag совпадает с тегом аутбаунда`);
      else balTags.add(b.tag);
      const sel = (b?.selector || []).filter(Boolean);
      if (!sel.length) issues.push(`${name}: пустой selector — выберите хотя бы один аутбаунд`);
      for (const s of sel) {
        if (!outTags.some(t => t.startsWith(s))) issues.push(`${name}: selector «${s}» не совпадает ни с одним аутбаундом`);
      }
      if (b?.fallbackTag && !outTags.includes(b.fallbackTag)) issues.push(`${name}: неизвестный fallbackTag «${b.fallbackTag}»`);
      if (balancerNeedsObservation(b) && !c.observatory && !c.burstObservatory) {
        issues.push(`${name}: стратегия ${b.strategy.type} работает только с observatory или burstObservatory`);
      }
    }
    for (const key of ['observatory', 'burstObservatory']) {
      const o = c[key];
      if (!o) continue;
      const subj = (o.subjectSelector || []).filter(Boolean);
      if (!subj.length) issues.push(`${key}: пустой subjectSelector — нечего проверять`);
      if (key === 'burstObservatory' && !String(o.pingConfig?.destination || '').trim()) {
        issues.push('burstObservatory: не указан pingConfig.destination');
      }
    }
    for (const [i, rule] of (c.routing?.rules || []).entries()) {
      if (rule.outboundTag && rule.balancerTag) issues.push(`Правило #${i + 1}: указаны и outboundTag, и balancerTag — Xray возьмёт outboundTag`);
      if (!rule.outboundTag && !rule.balancerTag) issues.push(`Правило #${i + 1}: не указан ни аутбаунд, ни балансировщик`);
      else if (rule.outboundTag && !outTags.includes(rule.outboundTag)) issues.push(`Правило #${i + 1}: неизвестный outboundTag «${rule.outboundTag}»`);
      else if (!rule.outboundTag && !balTags.has(rule.balancerTag)) issues.push(`Правило #${i + 1}: неизвестный balancerTag «${rule.balancerTag}»`);
      const inTag = rule.inboundTag;
      const inList = Array.isArray(inTag) ? inTag : (inTag ? [inTag] : []);
      for (const t of inList) {
        if (t && !c.inbounds?.some(ib => ib.tag === t)) issues.push(`Правило #${i + 1}: неизвестный inboundTag «${t}»`);
      }
    }
    return issues;
  }

  /* ── summaries ── */
  function inboundSummary(ib) {
    const proto = normalizeProtocol(ib.protocol);
    if (proto === 'hysteria') {
      const sec = ib.streamSettings?.security || 'tls';
      const sni = ib.streamSettings?.tlsSettings?.serverName;
      const obfs = ib.streamSettings?.finalmask?.udp?.[0]?.type;
      const cong = ib.streamSettings?.finalmask?.quicParams?.congestion;
      const masq = ib.streamSettings?.hysteriaSettings?.masquerade?.type;
      const parts = ['hysteria', sec];
      if (sni) parts.push(sni);
      if (cong) parts.push(cong);
      if (obfs) parts.push('obfs:' + obfs);
      if (masq) parts.push('masq:' + masq);
      return parts.join(' · ');
    }
    const ss = ib.streamSettings || {};
    const net = canonicalNetwork(ss.network, ib.protocol);
    const sec = ss.security || 'none';
    const tr = transportHint(ss, ib.protocol);
    const xff = ss.sockopt?.trustedXForwardedFor;
    const xffHint = Array.isArray(xff) && xff.length ? ' · xff:' + xff.join(',') : '';
    return tr + (sec !== 'none' ? ' · ' + sec : '') + xffHint;
  }
  function transportHint(ss, protocol) {
    const net = canonicalNetwork(ss?.network, protocol);
    if (net === 'tcp') {
      const hdr = readTransport(ss, net).header?.type;
      return hdr && hdr !== 'none' ? `tcp/${hdr}` : 'tcp';
    }
    if (net === 'hysteria') return 'hysteria';
    const t = readTransport(ss, net);
    if (net === 'ws' || net === 'xhttp') {
      const bits = [net];
      if (t.host) bits.push(t.host);
      if (t.path && t.path !== '/') bits.push(t.path);
      if (net === 'xhttp' && t.mode && t.mode !== 'auto') bits.push(t.mode);
      return bits.join(' · ');
    }
    if (net === 'grpc') return t.serviceName ? `grpc · ${t.serviceName}` : 'grpc';
    return net;
  }
  function outboundSummary(ob) {
    if (ob.protocol === 'freedom' || ob.protocol === 'blackhole') {
      const s = ob.settings || {};
      const parts = [];
      if (s.response?.type) parts.push('response:' + s.response.type);
      if (s.domainStrategy) parts.push(s.domainStrategy);
      if (s.redirect) parts.push('→ ' + s.redirect);
      if (s.fragment) parts.push('fragment');
      if (Array.isArray(s.noises) && s.noises.length) parts.push('noises');
      if (Array.isArray(s.finalRules) && s.finalRules.length) parts.push('finalRules: ' + s.finalRules.length);
      const so = ob.streamSettings?.sockopt || {};
      if (so.domainStrategy) parts.push('sockopt:' + so.domainStrategy);
      if (so.dialerProxy) parts.push('via ' + so.dialerProxy);
      return parts.length ? parts.join(' · ') : '—';
    }
    if (normalizeProtocol(ob.protocol) === 'wireguard') {
      const peer = ob.settings?.peers?.[0] || {};
      const parts = ['wireguard'];
      if (peer.endpoint) parts.push(peer.endpoint);
      if (ob.settings?.domainStrategy) parts.push(ob.settings.domainStrategy);
      return parts.join(' · ');
    }
    const addr = outboundAddress(ob);
    const ss = ob.streamSettings || {};
    const parts = [addr];
    if (normalizeProtocol(ob.protocol) === 'hysteria') {
      parts.push('hysteria');
      if (ss.security && ss.security !== 'none') parts.push(ss.security);
      const sni = ss.tlsSettings?.serverName;
      if (sni) parts.push(sni);
      const cong = ss.finalmask?.quicParams?.congestion;
      if (cong) parts.push(cong);
      if (ss.sockopt?.domainStrategy) parts.push(ss.sockopt.domainStrategy);
      return parts.join(' · ');
    }
    const tr = transportHint(ss, ob.protocol);
    if (tr && tr !== 'tcp') parts.push(tr);
    else if (ss.network && ss.network !== 'tcp' && ss.network !== 'raw') parts.push(canonicalNetwork(ss.network, ob.protocol));
    if (ss.security && ss.security !== 'none') parts.push(ss.security);
    if (ss.sockopt?.domainStrategy) parts.push(ss.sockopt.domainStrategy);
    return parts.join(' · ');
  }
  function outboundAddress(ob) {
    if (ob.protocol === 'freedom' || ob.protocol === 'blackhole') return '—';
    if (normalizeProtocol(ob.protocol) === 'wireguard') {
      return ob.settings?.peers?.[0]?.endpoint || '—';
    }
    const ep = readOutboundEndpoint(ob);
    if (ep.address) return `${ep.address}:${ep.port || ''}`;
    return '—';
  }
  function ruleMatchSummary(rule) {
    const parts = [];
    if (rule.inboundTag) {
      const t = Array.isArray(rule.inboundTag) ? rule.inboundTag.join(', ') : rule.inboundTag;
      parts.push('in: ' + t);
    }
    if (rule.domain?.length) parts.push('domain: ' + rule.domain.slice(0, 2).join(', ') + (rule.domain.length > 2 ? '…' : ''));
    if (rule.ip?.length) parts.push('ip: ' + rule.ip.slice(0, 2).join(', ') + (rule.ip.length > 2 ? '…' : ''));
    if (rule.source?.length) parts.push('src: ' + rule.source.slice(0, 2).join(', ') + (rule.source.length > 2 ? '…' : ''));
    if (rule.protocol?.length) parts.push('proto: ' + rule.protocol.join(', '));
    if (rule.network) parts.push('net: ' + rule.network);
    if (rule.port) parts.push('port: ' + rule.port);
    if (rule.sourcePort) parts.push('srcPort: ' + rule.sourcePort);
    return parts.join(' · ') || '—';
  }
  function ruleVlessRouteText(rule) {
    const v = rule?.vlessRoute;
    if (v == null) return '';
    return String(v).trim();
  }
  function normalizeVlessRoute(raw) {
    const s = String(raw ?? '').trim();
    if (!s) return '';
    const parts = s.split(',').map(x => x.trim()).filter(Boolean);
    const ok = parts.every(t => {
      if (/^\d+$/.test(t)) {
        const n = Number(t);
        return n >= 1 && n <= 65535;
      }
      const range = t.match(/^(\d+)-(\d+)$/);
      if (!range) return false;
      const from = Number(range[1]);
      const to = Number(range[2]);
      return from >= 1 && to <= 65535 && from <= to;
    });
    if (!ok) {
      throw new Error('VLESS Route ID: число или список, как 1 или 1,2,5-8');
    }
    return parts.join(',');
  }
  function ruleInboundLabel(rule) {
    const t = rule?.inboundTag;
    if (!t || (Array.isArray(t) && !t.length)) return 'все';
    if (Array.isArray(t)) return t.join(', ');
    return String(t);
  }
  function ruleInboundFormValue(d) {
    const t = d?.inboundTag;
    if (!t) return '';
    if (Array.isArray(t)) return t[0] || '';
    return String(t);
  }

  /* ── transport key ── */
  function normalizeNetwork(type, protocol) {
    return canonicalNetwork(type, protocol);
  }
  function normalizeStreamSettingsForEdit(d) {
    const ss = d?.streamSettings;
    if (!ss || typeof ss !== 'object') return;
    if (ss.network === 'raw' || ss.network === 'tcp') ss.network = 'tcp';
    if (ss.network === 'hysteria2') ss.network = 'hysteria';
    if (ss.rawSettings && !ss.tcpSettings) {
      ss.tcpSettings = ss.rawSettings;
      delete ss.rawSettings;
    }
    if (normalizeProtocol(d.protocol) === 'hysteria') ss.network = 'hysteria';
  }
  function networkKey(net) {
    const n = net === 'raw' ? 'tcp' : net;
    return TRANSPORT_KEYS[n] || null;
  }
  function normalizeTransportMetaKey(key) {
    return String(key || '').replace(/[^a-zA-Z0-9]/g, '').toLowerCase();
  }
  function resolveTransportKey(obj, fieldKey) {
    if (!obj || typeof obj !== 'object') return null;
    const want = normalizeTransportMetaKey(fieldKey);
    for (const k of Object.keys(obj)) {
      if (normalizeTransportMetaKey(k) === want) return k;
    }
    return null;
  }
  function readTransportField(obj, fieldKey) {
    if (!obj || typeof obj !== 'object') return undefined;
    const k = resolveTransportKey(obj, fieldKey);
    return k ? obj[k] : undefined;
  }
  function writeTransportField(obj, fieldKey, value) {
    const k = resolveTransportKey(obj, fieldKey) || fieldKey;
    if (value === undefined || value === null || value === '' || value === false) delete obj[k];
    else obj[k] = value;
  }
  function getXhttpExtraRecord(xhttpSettings) {
    if (!xhttpSettings || typeof xhttpSettings !== 'object') return {};
    const extra = xhttpSettings.extra;
    if (extra && typeof extra === 'object' && !Array.isArray(extra)) return { ...extra };
    return {};
  }
  function migrateXhttpRootToExtra(xhttpSettings) {
    if (!xhttpSettings || typeof xhttpSettings !== 'object') return;
    const extra = getXhttpExtraRecord(xhttpSettings);
    let changed = false;
    for (const fieldKey of XHTTP_EXTRA_FIELD_KEYS) {
      const want = normalizeTransportMetaKey(fieldKey);
      for (const k of Object.keys(xhttpSettings)) {
        if (k === 'extra' || XHTTP_ROOT_KEYS.has(k)) continue;
        if (normalizeTransportMetaKey(k) !== want) continue;
        if (readTransportField(extra, fieldKey) === undefined) extra[k] = xhttpSettings[k];
        delete xhttpSettings[k];
        changed = true;
      }
    }
    if (changed) {
      if (Object.keys(extra).length) xhttpSettings.extra = extra;
      else delete xhttpSettings.extra;
    }
  }
  function readWsHost(wsSettings) {
    if (!wsSettings || typeof wsSettings !== 'object') return '';
    if (wsSettings.host) return String(wsSettings.host);
    const headers = wsSettings.headers;
    if (!headers || typeof headers !== 'object') return '';
    const h = headers.Host ?? headers.host;
    if (Array.isArray(h)) return String(h[0] || '');
    if (typeof h === 'string') return h;
    return '';
  }
  function readTransport(ss, net) {
    const n = net === 'raw' ? 'tcp' : net;
    const key = networkKey(n);
    const raw = key ? (ss[key] || {}) : {};
    if (n === 'ws') {
      return { ...raw, path: raw.path || '/', host: readWsHost(raw), headers: raw.headers || {} };
    }
    if (n === 'xhttp') {
      migrateXhttpRootToExtra(raw);
      const extra = getXhttpExtraRecord(raw);
      const out = { ...raw, path: raw.path || '/', host: raw.host || '', mode: raw.mode || 'auto', extra };
      for (const fk of XHTTP_EXTRA_FIELD_KEYS) {
        const v = readTransportField(extra, fk);
        if (v !== undefined) out[fk] = v;
      }
      return out;
    }
    if (n === 'tcp') return raw;
    return raw;
  }
  function transportFieldId(net, key) {
    return `rwPeMTr_${net}_${key}`;
  }
  function stringifyTransportValue(v) {
    if (v === undefined || v === null) return '';
    if (typeof v === 'boolean') return v ? '1' : '';
    if (typeof v === 'object') {
      try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }
    }
    return String(v);
  }
  function parseTransportFieldValue(field, raw) {
    if (field.kind === 'bool') return !!raw;
    if (field.kind === 'number') {
      const s = String(raw ?? '').trim();
      if (!s) return undefined;
      const n = Number(s);
      return Number.isFinite(n) ? n : undefined;
    }
    if (field.kind === 'json') {
      const s = String(raw ?? '').trim();
      if (!s) return undefined;
      try { return JSON.parse(s); } catch (_) { return undefined; }
    }
    const s = String(raw ?? '').trim();
    return s || undefined;
  }
  function defaultTcpHttpHeader() {
    return {
      type: 'http',
      request: { version: '1.1', method: 'GET', path: ['/'], headers: {} },
      response: { version: '1.1', status: '200', reason: 'OK', headers: {} },
    };
  }
  function mergeInboundTransportSettings(ss, net, sourceSs) {
    const src = sourceSs || ss;
    const t = readTransport(src, net);
    const tkey = networkKey(net);
    if (!tkey) return;
    const base = { ...(ss[tkey] || {}) };

    if (net === 'tcp') {
      const hdrType = (t.header?.type === 'http') ? 'http' : 'none';
      if (hdrType === 'http') {
        base.header = t.header && typeof t.header === 'object' ? { ...t.header, type: 'http' } : defaultTcpHttpHeader();
      } else {
        delete base.header;
      }
      if (Object.keys(base).length) ss[tkey] = base; else delete ss[tkey];
      return;
    }
    if (net === 'ws') {
      const next = { ...base, path: t.path || '/' };
      const host = (t.host || '').trim();
      if (host) {
        next.host = host;
        next.headers = { ...(t.headers && typeof t.headers === 'object' ? t.headers : {}), Host: host };
      } else {
        delete next.host;
        if (next.headers && typeof next.headers === 'object') {
          const headers = { ...next.headers };
          delete headers.Host;
          delete headers.host;
          if (Object.keys(headers).length) next.headers = headers; else delete next.headers;
        }
      }
      ss[tkey] = next;
      return;
    }
    if (net === 'grpc') {
      const next = { ...base };
      writeTransportField(next, 'serviceName', t.serviceName || undefined);
      writeTransportField(next, 'authority', t.authority || undefined);
      writeTransportField(next, 'multiMode', t.multiMode ? true : undefined);
      writeTransportField(next, 'userAgent', t.userAgent || undefined);
      writeTransportField(next, 'idleTimeout', t.idleTimeout || undefined);
      writeTransportField(next, 'healthCheckTimeout', t.healthCheckTimeout || undefined);
      writeTransportField(next, 'permitWithoutStream', t.permitWithoutStream ? true : undefined);
      writeTransportField(next, 'initialWindowsSize', t.initialWindowsSize || undefined);
      ss[tkey] = next;
      return;
    }
    if (net === 'xhttp') {
      migrateXhttpRootToExtra(base);
      const next = { ...base };
      writeTransportField(next, 'path', t.path || '/');
      writeTransportField(next, 'host', t.host || undefined);
      writeTransportField(next, 'mode', t.mode || 'auto');
      const extra = { ...getXhttpExtraRecord(next) };
      for (const fk of XHTTP_EXTRA_FIELD_KEYS) {
        if (XHTTP_INBOUND_SKIP.has(fk)) continue;
        const v = t[fk];
        if (v === undefined || v === null || v === '' || v === false) writeTransportField(extra, fk, undefined);
        else writeTransportField(extra, fk, v);
      }
      if (Object.keys(extra).length) next.extra = extra;
      else delete next.extra;
      for (const fk of XHTTP_EXTRA_FIELD_KEYS) writeTransportField(next, fk, undefined);
      ss[tkey] = next;
    }
  }

  function normalizeInboundDraft(d) {
    return expandInboundForEdit(d);
  }
  function normalizeOutboundDraft(d) {
    return expandOutboundForEdit(d);
  }
  /* Инбаунды и аутбаунды пересобирает только форма (applyModal). Здесь —
     лишь переименования без потерь: raw, password, vnext/servers. Иначе
     сохранение стирало то, чего в форме нет: finalRules, sockopt, tag DNS… */
  function cleanConfig(c) {
    c = ensureConfigStructure(stripUnmodeledTopLevel(deepClone(c)));
    if (Array.isArray(c.routing?.rules)) {
      c.routing.rules.forEach(r => {
        if (!r || typeof r !== 'object') return;
        const net = normalizeRuleNetwork(r.network);
        if (net && net !== r.network) r.network = net;
      });
    }
    return Core.canonicalConfig(c);
  }

  /* ── CLEAN builders ──
     Форма моделирует лишь часть полей Xray. Поэтому не пересобираем объект с нуля,
     а копируем исходный и переписываем только то, что реально редактируем: иначе
     всё, что задавали в самой панели (allocate, sockopt, ECH, лимиты Reality),
     молча пропадает при первом же сохранении. */
  function cleanInbound(d) {
    const out = { ...d, tag: d.tag, port: d.port, listen: d.listen || '0.0.0.0', protocol: normalizeProtocol(d.protocol) };
    const s = d.settings || {};

    if (out.protocol === 'vless') {
      out.settings = { ...s, clients: s.clients || [], decryption: s.decryption || 'none' };
      const enc = String(s.encryption || '').trim();
      if (enc && enc !== 'none') out.settings.encryption = enc;
      else delete out.settings.encryption;
    }
    else if (out.protocol === 'vmess') out.settings = { ...s, clients: s.clients || [] };
    else if (out.protocol === 'trojan') out.settings = { ...s, clients: s.clients || [] };
    else if (out.protocol === 'shadowsocks') {
      const method = s.method || 'chacha20-ietf-poly1305';
      out.settings = { ...s, clients: s.clients || [], method, network: ssInboundNetwork(s.network) };
      if (isSs2022InboundMethod(method)) {
        const pw = String(s.password || '').trim();
        if (pw) out.settings.password = pw;
        else delete out.settings.password;
      } else {
        delete out.settings.password;
      }
    }
    else if (out.protocol === 'hysteria') {
      out.settings = { ...s, version: 2, clients: s.clients || [] };
      delete out.settings.obfs;
      delete out.settings.up;
      delete out.settings.down;
      delete out.settings.ignoreClientBandwidth;
      const ss = d.streamSettings || {};
      const hs = { ...(ss.hysteriaSettings || {}), version: 2 };
      delete hs.auth;
      if (hs.udpIdleTimeout === '' || hs.udpIdleTimeout == null) delete hs.udpIdleTimeout;
      if (!hs.masquerade || !hs.masquerade.type) delete hs.masquerade;
      const stream = { ...ss, network: 'hysteria', security: 'tls', hysteriaSettings: hs };
      for (const key of Object.values(TRANSPORT_KEYS)) delete stream[key];
      delete stream.rawSettings;
      delete stream.realitySettings;
      const tls = cleanTls(ss.tlsSettings || {}, { hysteria: true });
      tls.alpn = ['h3'];
      stream.tlsSettings = tls;
      const fm = ss.finalmask;
      if (!(fm && (fm.quicParams || fm.udp?.length || fm.tcp?.length))) delete stream.finalmask;
      out.streamSettings = stream;
    } else out.settings = s;

    // domainsExcluded и прочие поля sniffing, которых нет в форме, сохраняем
    if (d.sniffing && d.sniffing.enabled) {
      out.sniffing = {
        ...d.sniffing,
        enabled: true,
        destOverride: (d.sniffing.destOverride && d.sniffing.destOverride.length) ? d.sniffing.destOverride : DEFAULT_SNIFF_DEST.slice(),
      };
      if (d.sniffing.metadataOnly) out.sniffing.metadataOnly = true; else delete out.sniffing.metadataOnly;
      if (d.sniffing.routeOnly) out.sniffing.routeOnly = true; else delete out.sniffing.routeOnly;
      if (Array.isArray(out.sniffing.domainsExcluded) && !out.sniffing.domainsExcluded.length) delete out.sniffing.domainsExcluded;
    } else {
      delete out.sniffing;
    }

    if (out.protocol !== 'hysteria') {
      const ss = d.streamSettings || {};
      let net = canonicalNetwork(ss.network, out.protocol);
      let sec = SECURITIES.includes(ss.security) ? ss.security : 'none';
      if (out.protocol === 'shadowsocks' && sec === 'reality') sec = 'tls';
      if (sec === 'reality' && !REALITY_NETWORKS.has(net)) net = 'tcp';
      const stream = { ...ss, network: net, security: sec };
      for (const [n, key] of Object.entries(TRANSPORT_KEYS)) if (n !== net) delete stream[key];
      delete stream.hysteriaSettings;
      delete stream.rawSettings;

      const tkey = networkKey(net);
      if (tkey) {
        const holder = { [tkey]: { ...(ss[tkey] || {}) } };
        mergeInboundTransportSettings(holder, net, ss);
        if (holder[tkey]) stream[tkey] = holder[tkey]; else delete stream[tkey];
      }

      if (sec === 'reality') stream.realitySettings = cleanReality(ss.realitySettings || {});
      else delete stream.realitySettings;
      if (sec === 'tls') stream.tlsSettings = cleanTls(ss.tlsSettings || {});
      else delete stream.tlsSettings;
      if (ss.sockopt && typeof ss.sockopt === 'object') stream.sockopt = { ...ss.sockopt };
      const pruned = pruneStreamSettings(stream);
      out.streamSettings = pruned || stream;
      if ((out.protocol === 'vless' || out.protocol === 'trojan') && net === 'tcp' && Array.isArray(out.settings?.fallbacks) && out.settings.fallbacks.length) {
        /* keep */
      } else if (out.settings) {
        delete out.settings.fallbacks;
      }
      delete out.fallbacks;
    }
    return out;
  }

  function parseReserved(raw) {
    if (Array.isArray(raw)) return raw.map(n => parseInt(n, 10)).filter(n => Number.isFinite(n));
    return String(raw || '').split(/[,\s]+/).map(s => parseInt(s, 10)).filter(n => Number.isFinite(n));
  }
  function cleanWireguardSettings(s) {
    const peers = (Array.isArray(s.peers) ? s.peers : []).map(p => {
      const peer = {
        publicKey: String(p.publicKey || '').trim(),
        endpoint: String(p.endpoint || '').trim(),
      };
      const allowed = Array.isArray(p.allowedIPs) ? p.allowedIPs.map(x => String(x).trim()).filter(Boolean) : [];
      if (allowed.length) peer.allowedIPs = allowed;
      const psk = String(p.preSharedKey || p.psk || '').trim();
      if (psk) peer.preSharedKey = psk;
      const ka = parseInt(p.keepAlive, 10);
      if (ka > 0) peer.keepAlive = ka;
      return peer;
    }).filter(p => p.publicKey || p.endpoint);
    const address = Array.isArray(s.address)
      ? s.address.map(x => String(x).trim()).filter(Boolean)
      : String(s.address || '').split(/[\n,]+/).map(x => x.trim()).filter(Boolean);
    const out = {
      secretKey: String(s.secretKey || '').trim(),
      address,
      peers,
    };
    const mtu = parseInt(s.mtu, 10);
    if (mtu > 0) out.mtu = mtu;
    const workers = parseInt(s.workers, 10);
    if (workers > 0) out.workers = workers;
    if (WG_DOMAIN_STRATEGY.includes(s.domainStrategy)) out.domainStrategy = s.domainStrategy;
    const reserved = parseReserved(s.reserved);
    if (reserved.length) out.reserved = reserved;
    if (s.noKernelTun) out.noKernelTun = true;
    return out;
  }

  function setOutboundStream(out, stream) {
    const pruned = pruneStreamSettings(stream);
    if (pruned) out.streamSettings = pruned; else delete out.streamSettings;
  }
  /* Возвращает аутбаунд в виде для JSON: vnext/servers, raw, REALITY password.
     d — черновик формы (плоский settings) или уже готовый аутбаунд. */
  function cleanOutbound(src) {
    const protocol = normalizeProtocol(src.protocol);
    const d = (protocol === 'freedom' || protocol === 'blackhole') ? deepClone(src) : expandOutboundForEdit(src);
    const out = { ...d, tag: d.tag, protocol };
    if (protocol === 'freedom' || protocol === 'blackhole') {
      const s = deepPruneEmpty(d.settings || {});
      if (s) out.settings = s; else delete out.settings;
      setOutboundStream(out, d.streamSettings);
      return Core.canonicalOutbound(stripOutboundEnvelope(out));
    }
    if (protocol === 'wireguard') {
      out.settings = cleanWireguardSettings(d.settings || {});
      const sockopt = d.streamSettings?.sockopt;
      if (sockopt && Object.keys(sockopt).length) out.streamSettings = { sockopt };
      else delete out.streamSettings;
      return stripOutboundEnvelope(out);
    }
    const ep = readOutboundEndpoint(d);
    const cred = readOutboundCredentials(d);
    const base = { ...(d.settings || {}) };
    delete base.vnext;
    delete base.servers;

    if (protocol === 'vless') {
      out.settings = { ...base, address: ep.address, port: ep.port || 443, id: cred.id, encryption: cred.encryption || 'none' };
      if (cred.flow) out.settings.flow = cred.flow; else delete out.settings.flow;
    } else if (protocol === 'vmess') {
      out.settings = { ...base, address: ep.address, port: ep.port || 443, id: cred.id, encryption: cred.encryption || 'auto' };
    } else if (protocol === 'trojan') {
      out.settings = { ...base, address: ep.address, port: ep.port || 443, password: cred.password };
    } else if (protocol === 'shadowsocks') {
      out.settings = { ...base, address: ep.address, port: ep.port || 443, password: cred.password, method: cred.method || 'chacha20-ietf-poly1305' };
    } else if (protocol === 'hysteria') {
      // Xray ≥26.1.13: version: 2 обязателен в settings аутбаунда (PR #5537),
      // иначе «version != 2». auth — только в streamSettings.hysteriaSettings.
      out.settings = { ...base, version: 2, address: ep.address, port: ep.port || 443 };
      delete out.settings.password;
    } else if (protocol === 'socks' || protocol === 'http') {
      out.settings = { ...base, address: ep.address, port: ep.port || (protocol === 'http' ? 8080 : 1080) };
    } else {
      out.settings = d.settings || {};
    }

    setOutboundStream(out, buildOutboundStream(d));
    return Core.canonicalOutbound(stripOutboundEnvelope(out));
  }

  function cleanRule(d) {
    // Сохраняем поля, которых нет в форме: balancerTag, ruleTag, user, attrs,
    // domainMatcher. Пустые значения выкидываем, чтобы не плодить мусор.
    const out = { ...d, type: d.type || 'field' };
    if (!d.domain?.length) delete out.domain;
    if (!d.ip?.length) delete out.ip;
    if (!d.source?.length) delete out.source;
    if (!d.protocol?.length) delete out.protocol;
    const net = normalizeRuleNetwork(d.network);
    if (net) out.network = net; else delete out.network;
    if (!d.port) delete out.port;
    if (!d.sourcePort) delete out.sourcePort;
    const route = ruleVlessRouteText(d);
    if (route) out.vlessRoute = route; else delete out.vlessRoute;
    if (!d.outboundTag) delete out.outboundTag;
    if (!d.balancerTag) delete out.balancerTag;
    delete out.__target;
    if (Array.isArray(d.inboundTag)) {
      if (d.inboundTag.length) out.inboundTag = d.inboundTag; else delete out.inboundTag;
    } else if (typeof d.inboundTag === 'string' && d.inboundTag.trim()) {
      out.inboundTag = d.inboundTag.trim();
    } else delete out.inboundTag;
    return out;
  }

  /* ── config sync ── */
  function loadInitialConfig() {
    try {
      config = stripUnmodeledTopLevel(ensureConfigStructure(JSON.parse(initialEl ? initialEl.textContent : '{}')));
    }
    catch (e) { config = ensureConfigStructure({}); showToast('Ошибка JSON: ' + e.message, true); }
  }
  function syncGeneralFromConfig() {
    document.getElementById('rwPeLogLevel').value = config.log?.loglevel || DEFAULT_LOG_LEVEL;
    document.getElementById('rwPeLogError').value = config.log?.error || '';
    document.getElementById('rwPeLogAccess').value = config.log?.access || '';
    document.getElementById('rwPeDomainStrategy').value = config.routing?.domainStrategy || 'AsIs';
    const hasDns = !!config.dns;
    document.getElementById('rwPeDnsEnabled').checked = hasDns;
    document.getElementById('rwPeDnsBody').style.display = hasDns ? '' : 'none';
    document.getElementById('rwPeDnsOffHint').style.display = hasDns ? 'none' : '';
    if (hasDns) fillDnsForm(config.dns);
    const dnsTa = document.getElementById('rwPeDnsJson');
    if (dnsTa && dnsView === 'json' && document.activeElement !== dnsTa) dnsTa.value = dnsJsonText();
  }

  /* ── DNS ──
     Форма правит только свои поля поверх прежнего config.dns: tag,
     disableFallback: false и всё, чего в форме нет, переживают сохранение. */
  const DNS_TEXT_FIELDS = [['rwPeDnsTag', 'tag'], ['rwPeDnsClientIp', 'clientIp'], ['rwPeDnsQueryStrategy', 'queryStrategy']];
  const DNS_BOOL_FIELDS = [
    ['rwPeDnsDisableFallback', 'disableFallback'],
    ['rwPeDnsDisableFallbackIfMatch', 'disableFallbackIfMatch'],
    ['rwPeDnsDisableCache', 'disableCache'],
    ['rwPeDnsServeStale', 'serveStale'],
    ['rwPeDnsParallel', 'enableParallelQuery'],
    ['rwPeDnsUseSystemHosts', 'useSystemHosts'],
  ];
  const DNS_FORM_IDS = ['rwPeDnsServers', 'rwPeDnsHosts', 'rwPeDnsServeTtl',
    ...DNS_TEXT_FIELDS.map(f => f[0]), ...DNS_BOOL_FIELDS.map(f => f[0])];
  let dnsStash = null;

  function fillDnsForm(dns) {
    document.getElementById('rwPeDnsServers').value = Core.dnsServersToText(dns.servers);
    const qsSel = document.getElementById('rwPeDnsQueryStrategy');
    if (qsSel && dns.queryStrategy && ![...qsSel.options].some(o => o.value === dns.queryStrategy)) {
      qsSel.add(new Option(dns.queryStrategy, dns.queryStrategy));
    }
    for (const [id, key] of DNS_TEXT_FIELDS) {
      const el = document.getElementById(id);
      if (el) el.value = dns[key] == null ? '' : String(dns[key]);
    }
    for (const [id, key] of DNS_BOOL_FIELDS) {
      const el = document.getElementById(id);
      if (el) el.checked = dns[key] === true;
    }
    const ttl = document.getElementById('rwPeDnsServeTtl');
    if (ttl) ttl.value = dns.serveExpiredTTL == null ? '' : String(dns.serveExpiredTTL);
    const hosts = document.getElementById('rwPeDnsHosts');
    if (hosts) hosts.value = Core.isObj(dns.hosts) && Object.keys(dns.hosts).length ? JSON.stringify(dns.hosts, null, 2) : '';
    setDnsError('');
  }
  function setDnsError(text) {
    const el = document.getElementById('rwPeDnsError');
    if (!el) return;
    el.textContent = text;
    el.style.display = text ? '' : 'none';
  }
  function collectDnsForm(prev) {
    const dns = { ...(Core.isObj(prev) ? prev : {}) };
    const errors = [];
    const parsed = Core.parseDnsServers(val('rwPeDnsServers'));
    errors.push(...parsed.errors.map(e => `Серверы, ${e}`));
    if (!parsed.errors.length) {
      if (parsed.servers.length) dns.servers = parsed.servers; else delete dns.servers;
    }
    for (const [id, key] of DNS_TEXT_FIELDS) {
      const v = (val(id) || '').trim();
      if (v) dns[key] = v; else delete dns[key];
    }
    // Выключенный тумблер пишем false, только если поле уже было в конфиге
    for (const [id, key] of DNS_BOOL_FIELDS) {
      if (checked(id)) dns[key] = true;
      else if (key in dns) dns[key] = false;
    }
    const ttlRaw = (val('rwPeDnsServeTtl') || '').trim();
    if (ttlRaw && Number.isFinite(Number(ttlRaw))) dns.serveExpiredTTL = Number(ttlRaw);
    else delete dns.serveExpiredTTL;
    const hostsRaw = (val('rwPeDnsHosts') || '').trim();
    if (!hostsRaw) delete dns.hosts;
    else {
      try {
        const hosts = JSON.parse(hostsRaw);
        if (!Core.isObj(hosts)) throw new Error('нужен объект { "домен": "IP" }');
        dns.hosts = hosts;
      } catch (e) { errors.push('hosts: ' + e.message); }
    }
    setDnsError(errors.join('; '));
    return dns;
  }
  /* Вкладка DNS: «Форма» или «JSON» всей секции dns. Правка JSON сразу
     переносится в форму, так что оба вида всегда показывают одно и то же. */
  let dnsView = 'form';
  function dnsJsonText() {
    return JSON.stringify(config.dns || {}, null, 2);
  }
  function setDnsJsonError(text) {
    const el = document.getElementById('rwPeDnsJsonError');
    if (!el) return;
    el.textContent = text;
    el.style.display = text ? '' : 'none';
  }
  function setDnsView(view) {
    dnsView = view === 'json' ? 'json' : 'form';
    document.querySelectorAll('[data-dns-view]').forEach(b => b.classList.toggle('is-active', b.dataset.dnsView === dnsView));
    document.getElementById('rwPeDnsFormWrap').style.display = dnsView === 'form' ? '' : 'none';
    document.getElementById('rwPeDnsJsonWrap').style.display = dnsView === 'json' ? '' : 'none';
    if (dnsView === 'json') {
      syncGeneralToConfig();
      document.getElementById('rwPeDnsJson').value = dnsJsonText();
      setDnsJsonError('');
    } else if (config.dns) {
      fillDnsForm(config.dns);
    }
  }
  function onDnsJsonInput() {
    const raw = (val('rwPeDnsJson') || '').trim();
    let parsed;
    try {
      parsed = raw ? JSON.parse(raw) : {};
      if (!Core.isObj(parsed)) throw new Error('нужен объект { … }');
    } catch (e) {
      setDnsJsonError('JSON: ' + e.message + ' — форма не обновлена');
      return;
    }
    setDnsJsonError('');
    config.dns = parsed;
    fillDnsForm(parsed);
    updateJsonEditor();
    updateDirtyState();
  }
  function syncGeneralToConfig() {
    config.log = config.log || {};
    config.log.loglevel = document.getElementById('rwPeLogLevel').value;
    const errPath = (document.getElementById('rwPeLogError').value || '').trim();
    const accPath = (document.getElementById('rwPeLogAccess').value || '').trim();
    if (errPath) config.log.error = errPath; else delete config.log.error;
    if (accPath) config.log.access = accPath; else delete config.log.access;
    config.routing = config.routing || { rules: [] };
    config.routing.domainStrategy = document.getElementById('rwPeDomainStrategy').value;
    if (document.getElementById('rwPeDnsEnabled').checked) {
      config.dns = collectDnsForm(config.dns || dnsStash);
    } else {
      if (config.dns) dnsStash = config.dns;
      delete config.dns;
    }
  }
  function buildConfigJson() { syncGeneralToConfig(); return buildPersistedConfig(config); }

  /* ── синхронизация формы и JSON ──
     jsonDirty означает «в редакторе есть текст, ещё не применённый к конфигу».
     Пока он поднят, форма не перезаписывает JSON — иначе набранное руками
     пропадало при любом изменении формы или переключении вкладки. */
  let jsonDirty = false;
  let jsonApplyTimer = null;
  let writingJson = false;

  function jsonEditorValue() {
    return jsonEd ? jsonEd.getValue() : (document.getElementById('rwPeJsonTextarea')?.value || '');
  }
  function setJsonStatus(text, isError) {
    const el = document.getElementById('rwPeJsonStatus');
    if (!el) return;
    el.textContent = text;
    el.style.color = isError ? '#ef4444' : '';
  }
  function isJsonTabActive() {
    return !!document.querySelector('.rw-pe-pane[data-pane="json"].is-active');
  }
  function discardPendingJsonEdits() {
    clearTimeout(jsonApplyTimer);
    jsonDirty = false;
  }
  function updateJsonEditor() {
    // Грязный JSON бережём только пока открыта вкладка JSON.
    // На «Новый профиль» CodeMirror часто помечает jsonDirty при старте:
    // тогда «Применить» в инбаунде писало в config, а через 600 мс
    // applyJsonToGui откатывал пустой исходный JSON — кнопка «не работала».
    if (jsonDirty && isJsonTabActive()) return;
    if (jsonDirty) discardPendingJsonEdits();
    const json = JSON.stringify(buildConfigJson(), null, 2);
    if (json === jsonEditorValue()) return;
    writingJson = true;
    try {
      if (jsonEd) jsonEd.setValue(json);
      else document.getElementById('rwPeJsonTextarea').value = json;
    } finally { writingJson = false; }
    setJsonStatus('синхронизировано с формой');
  }
  function onJsonInput() {
    if (writingJson) return;
    jsonDirty = true;
    setJsonStatus('применяется…');
    updateDirtyState();
    clearTimeout(jsonApplyTimer);
    jsonApplyTimer = setTimeout(() => applyJsonToGui({ silent: true }), JSON_APPLY_DELAY_MS);
  }
  // Возвращает true, если JSON применён (или применять нечего).
  function flushJsonToConfig() {
    if (!jsonDirty) return true;
    clearTimeout(jsonApplyTimer);
    return applyJsonToGui();
  }

  /* ── несохранённые изменения ──
     baseline — конфиг и имя ровно в том виде, в каком их отдала панель.
     Сравниваем с ним, а не держим один флаг: вернул значение назад — и кнопка
     «Отменить» снова гаснет. */
  let baselineJson = null;
  let baselineName = '';
  function captureBaseline() {
    baselineJson = JSON.stringify(buildConfigJson());
    baselineName = (document.getElementById('rwPeName')?.value || '').trim();
    updateDirtyState();
  }
  function isDirty() {
    if (baselineJson === null) return false;
    if ((document.getElementById('rwPeName')?.value || '').trim() !== baselineName) return true;
    if (jsonDirty) {
      // Текст ещё не применён: сравниваем то, что видит пользователь
      try { return JSON.stringify(ensureConfigStructure(JSON.parse(jsonEditorValue()))) !== baselineJson; }
      catch (_) { return true; }
    }
    return JSON.stringify(buildConfigJson()) !== baselineJson;
  }
  function updateDirtyState() {
    const dirty = isDirty();
    const label = document.getElementById('rwPeDirtyState');
    const discard = document.getElementById('rwPeDiscardBtn');
    if (label) {
      label.textContent = dirty ? 'Есть несохранённые изменения' : '';
      label.style.color = dirty ? '#f59e0b' : '';
    }
    if (discard) discard.style.display = dirty ? '' : 'none';
    return dirty;
  }
  function discardChanges() {
    if (baselineJson === null) return;
    if (!confirm('Отменить все изменения и вернуться к сохранённому конфигу?')) return;
    clearTimeout(jsonApplyTimer);
    jsonDirty = false;
    config = ensureConfigStructure(JSON.parse(baselineJson));
    const nameEl = document.getElementById('rwPeName');
    if (nameEl) nameEl.value = baselineName;
    renderAll();
  }

  /* ── render tables ── */
  function renderInbounds() {
    const tbody = document.getElementById('rwPeInboundTbody');
    const list = config.inbounds || [];
    document.getElementById('rwPeInboundEmpty').style.display = list.length ? 'none' : '';
    tbody.innerHTML = list.map((ib, i) => `
      <tr class="rw-pe-dnd-row" data-dnd-row="${i}">
        ${dragCellHtml()}
        <td><code>${esc(ib.tag)}</code></td><td>${esc(ib.protocol)}</td><td>${esc(ib.port)}</td>
        <td class="text-muted2">${esc(inboundSummary(ib))}</td>
        <td><div class="rw-pe-row-actions">
          ${moveButtonsHtml('in', i, list.length)}
          <button type="button" class="rw-pe-icon-btn" data-in-edit="${i}" title="Редактировать"><i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn" data-in-clone="${i}" title="Клонировать инбаунд"><i data-lucide="copy" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn is-danger" data-in-del="${i}" title="Удалить"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
        </div></td>
      </tr>`).join('');
    refreshIcons();
  }
  function renderOutbounds() {
    const tbody = document.getElementById('rwPeOutboundTbody');
    const list = config.outbounds || [];
    document.getElementById('rwPeOutboundEmpty').style.display = list.length ? 'none' : '';
    tbody.innerHTML = list.map((ob, i) => `
      <tr class="rw-pe-dnd-row" data-dnd-row="${i}">
        ${dragCellHtml()}
        <td><code>${esc(ob.tag)}</code>${i === 0 ? ' <span class="rw-pe-default-badge" title="Трафик без подходящего правила уходит в первый аутбаунд">по умолчанию</span>' : ''}</td><td>${esc(ob.protocol)}</td>
        <td class="text-muted2">${esc(outboundSummary(ob))}</td>
        <td>${outboundCheckCellHtml(ob, i)}</td>
        <td><div class="rw-pe-row-actions">
          ${moveButtonsHtml('out', i, list.length)}
          <button type="button" class="rw-pe-icon-btn" data-out-edit="${i}" title="Редактировать"><i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn is-danger" data-out-del="${i}" title="Удалить"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
        </div></td>
      </tr>`).join('');
    updateCheckAllBtn();
    refreshIcons();
  }
  function renderRules() {
    const tbody = document.getElementById('rwPeRuleTbody');
    const list = config.routing?.rules || [];
    document.getElementById('rwPeRuleEmpty').style.display = list.length ? 'none' : '';
    tbody.innerHTML = list.map((rule, i) => `
      <tr class="rw-pe-rule-row" data-rule-row="${i}">
        <td class="rw-pe-drag-cell">
          <span class="rw-pe-drag-handle" data-rule-drag draggable="true" title="Перетащите для изменения порядка">
            <i data-lucide="grip-vertical" class="w-3.5 h-3.5"></i>
          </span>
        </td>
        <td>${i + 1}</td><td>${esc(rule.type || 'field')}</td>
        <td><code>${esc(ruleInboundLabel(rule))}</code></td>
        <td>${ruleVlessRouteText(rule) ? `<code>${esc(ruleVlessRouteText(rule))}</code>` : '<span class="text-muted2">—</span>'}</td>
        <td class="text-muted2">${esc(ruleMatchSummary(rule))}</td>
        <td>${!rule.outboundTag && rule.balancerTag
          ? `<span class="rw-pe-bal-badge" title="Балансировщик"><i data-lucide="scale" class="w-3 h-3"></i><code>${esc(rule.balancerTag)}</code></span>`
          : `<code>${esc(rule.outboundTag)}</code>`}</td>
        <td><div class="rw-pe-row-actions">
          <button type="button" class="rw-pe-icon-btn" data-rule-up="${i}" ${i === 0 ? 'disabled' : ''}><i data-lucide="chevron-up" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn" data-rule-down="${i}" ${i >= list.length - 1 ? 'disabled' : ''}><i data-lucide="chevron-down" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn" data-rule-edit="${i}"><i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn is-danger" data-rule-del="${i}"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
        </div></td>
      </tr>`).join('');
    refreshIcons();
  }
  function renderAll() { syncGeneralFromConfig(); renderInbounds(); renderOutbounds(); renderRules(); renderBalancers(); updateJsonEditor(); updateDirtyState(); }
  function refreshIcons() { if (window.lucide) lucide.createIcons(); }
  function moveRule(oldIdx, newIdx) {
    const r = config.routing.rules;
    if (newIdx < 0 || newIdx >= r.length) return;
    r.splice(newIdx, 0, r.splice(oldIdx, 1)[0]);
    renderAll();
  }
  function moveListItem(list, oldIdx, newIdx) {
    if (!Array.isArray(list) || newIdx < 0 || newIdx >= list.length || oldIdx === newIdx) return;
    list.splice(newIdx, 0, list.splice(oldIdx, 1)[0]);
    renderAll();
  }
  function dragCellHtml() {
    return `<td class="rw-pe-drag-cell">
          <span class="rw-pe-drag-handle" data-dnd-handle draggable="true" title="Перетащите для изменения порядка">
            <i data-lucide="grip-vertical" class="w-3.5 h-3.5"></i>
          </span>
        </td>`;
  }
  function moveButtonsHtml(prefix, i, total) {
    return `<button type="button" class="rw-pe-icon-btn" data-${prefix}-up="${i}" title="Выше" ${i === 0 ? 'disabled' : ''}><i data-lucide="chevron-up" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn" data-${prefix}-down="${i}" title="Ниже" ${i >= total - 1 ? 'disabled' : ''}><i data-lucide="chevron-down" class="w-3.5 h-3.5"></i></button>`;
  }
  // Перетаскивание строк инбаундов / аутбаундов за ручку.
  function bindTableDragDrop(tbodyId, getList) {
    const tbody = document.getElementById(tbodyId);
    if (!tbody || tbody.dataset.dndBound) return;
    tbody.dataset.dndBound = '1';
    let from = null;
    const clearTargets = () => tbody.querySelectorAll('.is-drop-target').forEach(el => el.classList.remove('is-drop-target'));
    tbody.addEventListener('dragstart', e => {
      if (!e.target.closest('[data-dnd-handle]')) return;
      const row = e.target.closest('tr[data-dnd-row]');
      if (!row) return;
      from = +row.dataset.dndRow;
      row.classList.add('is-dragging');
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', String(from));
      e.dataTransfer.setDragImage(row, 16, 16);
    });
    tbody.addEventListener('dragend', e => {
      e.target.closest('tr[data-dnd-row]')?.classList.remove('is-dragging');
      from = null;
      clearTargets();
    });
    tbody.addEventListener('dragover', e => {
      if (from === null) return;
      const row = e.target.closest('tr[data-dnd-row]');
      if (!row) return;
      e.preventDefault();
      clearTargets();
      row.classList.add('is-drop-target');
    });
    tbody.addEventListener('drop', e => {
      e.preventDefault();
      const row = e.target.closest('tr[data-dnd-row]');
      if (!row || from === null) return;
      const to = +row.dataset.dndRow;
      if (from !== to) moveListItem(getList(), from, to);
      from = null;
      clearTargets();
    });
  }

  let ruleDragIndex = null;

  function bindRuleDragDrop() {
    const tbody = document.getElementById('rwPeRuleTbody');
    if (!tbody || tbody.dataset.dndBound) return;
    tbody.dataset.dndBound = '1';

    tbody.addEventListener('dragstart', (e) => {
      if (!e.target.closest('[data-rule-drag]')) return;
      const row = e.target.closest('tr[data-rule-row]');
      if (!row) return;
      ruleDragIndex = +row.dataset.ruleRow;
      row.classList.add('is-dragging');
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', String(ruleDragIndex));
    });

    tbody.addEventListener('dragend', (e) => {
      const row = e.target.closest('tr[data-rule-row]');
      if (row) row.classList.remove('is-dragging');
      ruleDragIndex = null;
      tbody.querySelectorAll('.is-drop-target').forEach((el) => el.classList.remove('is-drop-target'));
    });

    tbody.addEventListener('dragover', (e) => {
      if (ruleDragIndex === null) return;
      const row = e.target.closest('tr[data-rule-row]');
      if (!row) return;
      e.preventDefault();
      tbody.querySelectorAll('.is-drop-target').forEach((el) => el.classList.remove('is-drop-target'));
      row.classList.add('is-drop-target');
    });

    tbody.addEventListener('drop', (e) => {
      e.preventDefault();
      const row = e.target.closest('tr[data-rule-row]');
      if (!row || ruleDragIndex === null) return;
      const toIdx = +row.dataset.ruleRow;
      row.classList.remove('is-drop-target');
      if (toIdx !== ruleDragIndex) moveRule(ruleDragIndex, toIdx);
      ruleDragIndex = null;
    });
  }

  /* ── modal ── */
  function openItemModal(title, kind, index, draft) {
    modalCtx = { kind, index, draft, view: 'form', jsonStash: {}, jsonErrors: [] };
    document.getElementById('rwPeModalTitle').textContent = title;
    document.getElementById('rwPeModal').classList.add('is-open');
    renderModalBody();
  }
  const MODAL_JSON_KINDS = new Set(['inbound', 'outbound', 'rule']);
  function modalViewTabsHtml() {
    if (!MODAL_JSON_KINDS.has(modalCtx.kind)) return '';
    const v = modalCtx.view;
    return `<div class="rw-pe-modal-views" role="tablist">
      <button type="button" data-modal-view="form" class="${v === 'form' ? 'is-active' : ''}"><i data-lucide="list" class="w-3.5 h-3.5"></i> Форма</button>
      <button type="button" data-modal-view="json" class="${v === 'json' ? 'is-active' : ''}"><i data-lucide="braces" class="w-3.5 h-3.5"></i> JSON</button>
    </div>`;
  }
  function itemJsonHtml() {
    return `<div class="rw-pe-field">
      <textarea id="rwPeMItemJson" class="rw-pe-item-json" spellcheck="false">${esc(modalCtx.jsonText || '')}</textarea>
      <p class="text-[11px] text-muted2 mb-0 mt-1">Элемент целиком, в том виде, в каком уйдёт в профиль. «Применить» сохраняет JSON как есть — любые поля Xray, даже которых нет в форме.</p>
    </div>`;
  }
  function renderModalBody() {
    if (!modalCtx) return;
    let html = '';
    if (modalCtx.view === 'json') { html = itemJsonHtml(); }
    else if (modalCtx.kind === 'inbound') { html = inboundFormHtml(normalizeInboundDraft(modalCtx.draft)); }
    else if (modalCtx.kind === 'outbound') { html = outboundFormHtml(normalizeOutboundDraft(modalCtx.draft)); }
    else if (modalCtx.kind === 'balancer') { html = balancerFormHtml(modalCtx.draft); }
    else if (modalCtx.kind === 'observation') { html = observationFormHtml(modalCtx.draft); }
    else { html = ruleFormHtml(modalCtx.draft); }
    document.getElementById('rwPeModalBody').innerHTML = modalViewTabsHtml() + html;
    refreshIcons();
    document.querySelectorAll('#rwPeModalBody [data-modal-view]').forEach(btn => {
      btn.addEventListener('click', () => switchModalView(btn.dataset.modalView));
    });
    if (modalCtx.view === 'json') return;
    bindModalDynamic();
  }
  function closeModal() { document.getElementById('rwPeModal').classList.remove('is-open'); modalCtx = null; }

  function takeModalJsonErrors() {
    const errs = (modalCtx && modalCtx.jsonErrors) || [];
    if (modalCtx) modalCtx.jsonErrors = [];
    if (!errs.length) return false;
    alert('Исправьте JSON в форме:\n\n' + errs.join('\n'));
    return true;
  }
  // Элемент из формы в том виде, в каком он попадёт в config; null — ошибка уже показана.
  function buildItemFromForm() {
    const { kind, draft } = modalCtx;
    if (kind === 'inbound') {
      collectInbound(draft);
      if (takeModalJsonErrors()) return null;
      return Core.canonicalInbound(cleanInbound(deepClone(draft)));
    }
    if (kind === 'outbound') {
      collectOutbound(draft);
      if (takeModalJsonErrors()) return null;
      return cleanOutbound(deepClone(draft));
    }
    return cleanRule(collectRule(draft));
  }
  function parseItemJson() {
    try {
      const v = JSON.parse(val('rwPeMItemJson') || '');
      if (!Core.isObj(v)) throw new Error('нужен объект { … }');
      return v;
    } catch (e) {
      alert('JSON элемента не разобран: ' + e.message);
      return null;
    }
  }
  function switchModalView(view) {
    if (!modalCtx || modalCtx.view === view) return;
    if (view === 'json') {
      const item = buildItemFromForm();
      if (!item) return;
      modalCtx.jsonText = JSON.stringify(item, null, 2);
    } else {
      const item = parseItemJson();
      if (!item) return;
      const { kind } = modalCtx;
      modalCtx.draft = kind === 'inbound' ? expandInboundForEdit(item) : kind === 'outbound' ? expandOutboundForEdit(item) : item;
      modalCtx.jsonStash = {};
    }
    modalCtx.view = view;
    renderModalBody();
  }

  function bindModalDynamic() {
    if (!modalCtx) return;
    if (modalCtx.kind === 'rule') {
      document.getElementById('rwPeMRuleTarget')?.addEventListener('change', () => {
        const next = val('rwPeMRuleTarget');
        collectRule(modalCtx.draft);
        modalCtx.draft.__target = next;
        renderModalBody();
      });
      return;
    }
    if (modalCtx.kind === 'balancer') { bindBalancerForm(); return; }
    if (modalCtx.kind === 'observation') { bindObservationForm(); return; }
    if (modalCtx.kind === 'inbound') {
      const refreshInbound = async () => {
        collectInbound(modalCtx.draft);
        coerceInboundCombo(modalCtx.draft);
        const d = modalCtx.draft;
        const ss = d.streamSettings || {};
        if (ss.security === 'reality') {
          const rs = ss.realitySettings = ss.realitySettings || {};
          if (!String(rs.target || '').trim()) {
            const host = pickRealityTarget();
            rs.target = host + ':443';
            if (!rs.serverNames?.length) rs.serverNames = [host];
          }
          if (!rs.shortIds?.some(Boolean)) rs.shortIds = randomShortIds().filter(Boolean);
          if (!rs.fingerprint) rs.fingerprint = 'firefox';
          await ensureRealityKeys(d);
        }
        if (normalizeProtocol(d.protocol) === 'hysteria' && !ss.tlsSettings) {
          ss.tlsSettings = { alpn: ['h3'], certificates: [{ certificateFile: '', keyFile: '' }] };
        }
        const net = canonicalNetwork(ss.network, d.protocol);
        if (net === 'grpc') {
          ss.grpcSettings = ss.grpcSettings || {};
          if (!String(ss.grpcSettings.serviceName || '').trim()) ss.grpcSettings.serviceName = randomHex(8);
        }
        if (net === 'ws') {
          ss.wsSettings = ss.wsSettings || {};
          if (!String(ss.wsSettings.path || '').trim()) ss.wsSettings.path = '/' + randomHex(8);
        }
        renderModalBody();
      };
      ['rwPeMProtocol', 'rwPeMNetwork', 'rwPeMSecurity'].forEach(id => {
        document.getElementById(id)?.addEventListener('change', () => { void refreshInbound(); });
      });
      document.getElementById(transportFieldId('tcp', 'headerType'))?.addEventListener('change', () => { collectInbound(modalCtx.draft); renderModalBody(); });
      document.getElementById(transportFieldId('xhttp', 'xPaddingObfsMode'))?.addEventListener('change', () => { collectInbound(modalCtx.draft); renderModalBody(); });
      document.getElementById('rwPeMSniffEnabled')?.addEventListener('change', () => { collectInbound(modalCtx.draft); renderModalBody(); });
      document.getElementById('rwPeMHyMasqType')?.addEventListener('change', () => { collectInbound(modalCtx.draft); renderModalBody(); });
      document.getElementById('rwPeMHyObfsType')?.addEventListener('change', () => {
        const t = val('rwPeMHyObfsType');
        const pass = document.getElementById('rwPeMHyObfsPass');
        if (t && pass && !pass.value.trim()) pass.value = generatePassword(24);
        collectInbound(modalCtx.draft);
        renderModalBody();
      });
      document.getElementById('rwPeMSSMethod')?.addEventListener('change', () => {
        collectInbound(modalCtx.draft);
        const method = modalCtx.draft.settings?.method;
        if (isSs2022InboundMethod(method)) {
          if (!String(modalCtx.draft.settings?.password || '').trim()) {
            modalCtx.draft.settings.password = generateSsPassword(method);
          }
        } else {
          delete modalCtx.draft.settings.password;
        }
        renderModalBody();
      });
      document.getElementById('rwPeMRandPort')?.addEventListener('click', () => {
        const inp = document.getElementById('rwPeMPort');
        if (inp) inp.value = String(randomInboundPort());
      });
      document.getElementById('rwPeMVlessNone')?.addEventListener('click', () => {
        const dec = document.getElementById('rwPeMDecryption');
        const enc = document.getElementById('rwPeMEncryption');
        if (dec) dec.value = 'none';
        if (enc) enc.value = '';
      });
      document.getElementById('rwPeMGenVlessEnc')?.addEventListener('click', genVlessEncryption);
      document.getElementById('rwPeMGenMldsaBtn')?.addEventListener('click', genMldsa65);
      document.querySelectorAll('#rwPeMSniffDest [data-sniff-dest]').forEach(cb => {
        cb.addEventListener('change', () => cb.closest('.rw-pe-chip')?.classList.toggle('is-active', cb.checked));
      });
      document.querySelectorAll('#rwPeMXffChips [data-xff-header]').forEach(cb => {
        cb.addEventListener('change', () => cb.closest('.rw-pe-chip')?.classList.toggle('is-active', cb.checked));
      });
      const fbs = document.getElementById('rwPeMFallbacks');
      const onFbClick = e => {
        const add = e.target.closest('[data-fb-add]');
        const del = e.target.closest('[data-fb-del]');
        if (!add && !del) return;
        collectInbound(modalCtx.draft);
        modalCtx.draft.settings = modalCtx.draft.settings || {};
        const list = Array.isArray(modalCtx.draft.settings.fallbacks) ? modalCtx.draft.settings.fallbacks.slice() : [];
        if (add) list.push({});
        if (del) list.splice(+del.dataset.fbDel, 1);
        modalCtx.draft.settings.fallbacks = list;
        renderModalBody();
      };
      fbs?.addEventListener('click', onFbClick);
      document.querySelector('.rw-pe-card-title [data-fb-add]')?.addEventListener('click', onFbClick);
      document.getElementById('rwPeMGenSsPass')?.addEventListener('click', () => {
        const inp = document.getElementById('rwPeMSSPassword');
        const method = val('rwPeMSSMethod');
        if (inp && isSs2022InboundMethod(method)) inp.value = generateSsPassword(method);
      });
      document.getElementById('rwPeMGenHyObfs')?.addEventListener('click', () => {
        const sel = document.getElementById('rwPeMHyObfsType');
        if (sel && !sel.value) sel.value = 'salamander';
        const inp = document.getElementById('rwPeMHyObfsPass');
        if (inp) { inp.disabled = false; inp.value = generatePassword(24); }
      });
      document.getElementById('rwPeMGenRealityKeys')?.addEventListener('click', genRealityKeys);
      document.getElementById('rwPeMGenShortIds')?.addEventListener('click', () => {
        const ta = document.getElementById('rwPeMRealityShort'); if (ta) ta.value = randomShortIds().join('\n');
      });
      document.getElementById('rwPeMReRandTarget')?.addEventListener('click', () => {
        const host = pickRealityTarget();
        const t = document.getElementById('rwPeMRealityTarget'); if (t) t.value = host + ':443';
        const sni = document.getElementById('rwPeMRealitySni'); if (sni) sni.value = host;
      });
      document.getElementById('rwPeMRealityTarget')?.addEventListener('change', e => {
        const sni = document.getElementById('rwPeMRealitySni');
        if (!sni || sni.value.trim()) return;
        const host = (e.target.value || '').trim().replace(/^\w+:\/\//, '').split('/')[0].split(':')[0];
        if (host) sni.value = host;
      });
      document.querySelectorAll('#rwPeMTlsAlpn [data-alpn]').forEach(cb => {
        cb.addEventListener('change', () => cb.closest('.rw-pe-chip')?.classList.toggle('is-active', cb.checked));
      });
      document.getElementById('rwPeMTlsSni')?.addEventListener('input', fillLetsencryptCertInputsFromSni);
      document.getElementById('rwPeMTlsSni')?.addEventListener('change', fillLetsencryptCertInputsFromSni);
      const certs = document.getElementById('rwPeMCerts');
      if (certs) {
        certs.addEventListener('click', e => {
          const add = e.target.closest('[data-cert-add]');
          const del = e.target.closest('[data-cert-del]');
          const modeBtn = e.target.closest('[data-cert-mode-set]');
          if (add) { collectInbound(modalCtx.draft); ensureTls(modalCtx.draft).certificates.push({ certificateFile: '', keyFile: '', usage: 'encipherment', ocspStapling: 3600, mode: 'path' }); renderModalBody(); }
          if (del) { collectInbound(modalCtx.draft); ensureTls(modalCtx.draft).certificates.splice(+del.dataset.certDel, 1); renderModalBody(); }
          if (modeBtn) {
            collectInbound(modalCtx.draft);
            const idx = +modeBtn.dataset.certModeSet;
            const list = ensureTls(modalCtx.draft).certificates;
            if (list[idx]) list[idx].mode = modeBtn.dataset.mode === 'content' ? 'content' : 'path';
            renderModalBody();
          }
        });
        certs.addEventListener('change', e => {
          if (e.target.matches('[data-cert-usage]')) { collectInbound(modalCtx.draft); renderModalBody(); }
          const pick = e.target.closest('[data-cert-wildcard]');
          if (!pick || !pick.value) return;
          const item = wildcardCerts.find(c => c.id === pick.value);
          if (!item) return;
          collectInbound(modalCtx.draft);
          const list = ensureTls(modalCtx.draft).certificates;
          const cert = list[+pick.dataset.certWildcard];
          if (!cert) return;
          cert.mode = 'content';
          cert.certificate = pemLines(item.certificate);
          cert.key = pemLines(item.key);
          delete cert.certificateFile;
          delete cert.keyFile;
          renderModalBody();
        });
      }
      const rs = modalCtx.draft.streamSettings?.realitySettings;
      if (modalCtx.draft.streamSettings?.security === 'reality' && rs && !String(rs.privateKey || '').trim()) {
        void ensureRealityKeys(modalCtx.draft).then(() => {
          const priv = document.getElementById('rwPeMRealityPrivate');
          const pub = document.getElementById('rwPeMRealityPublic');
          if (priv && !priv.value) priv.value = modalCtx.draft.streamSettings.realitySettings.privateKey || '';
          const drs = modalCtx?.draft?.streamSettings?.realitySettings || {};
          if (pub && !pub.value) pub.value = drs.password || drs.publicKey || '';
        });
      }
    }
    if (modalCtx.kind === 'outbound') {
      ['rwPeMProtocol', 'rwPeMOutNetwork', 'rwPeMOutSecurity'].forEach(id => {
        document.getElementById(id)?.addEventListener('change', () => { collectOutbound(modalCtx.draft); renderModalBody(); });
      });
      document.getElementById('rwPeMGenUuid')?.addEventListener('click', () => {
        const inp = document.getElementById('rwPeMUser');
        if (inp) inp.value = randomUuid();
      });
      document.getElementById('rwPeMGenPass')?.addEventListener('click', () => {
        const inp = document.getElementById('rwPeMUser');
        const method = val('rwPeMSSMethod');
        if (inp) inp.value = method ? generateSsPassword(method) : generatePassword(24);
      });
      document.getElementById('rwPeMGenOutHyObfs')?.addEventListener('click', () => {
        const sel = document.getElementById('rwPeMOutHyObfsType');
        if (sel && !sel.value) sel.value = 'salamander';
        const inp = document.getElementById('rwPeMOutHyObfsPass');
        if (inp) inp.value = generatePassword(24);
      });
      document.getElementById('rwPeMOutHyObfsType')?.addEventListener('change', () => {
        const t = val('rwPeMOutHyObfsType');
        const pass = document.getElementById('rwPeMOutHyObfsPass');
        if (t && pass && !pass.value.trim()) pass.value = generatePassword(24);
      });
      document.getElementById('rwPeMGenOutSid')?.addEventListener('click', () => {
        const inp = document.getElementById('rwPeMOutReSid');
        if (inp) inp.value = randomHex(8);
      });
      document.getElementById('rwPeMWgPeerAdd')?.addEventListener('click', () => {
        collectOutbound(modalCtx.draft);
        modalCtx.draft.settings = modalCtx.draft.settings || {};
        const peers = Array.isArray(modalCtx.draft.settings.peers) ? modalCtx.draft.settings.peers.slice() : [];
        peers.push({ allowedIPs: ['0.0.0.0/0', '::/0'] });
        modalCtx.draft.settings.peers = peers;
        renderModalBody();
      });
      document.getElementById('rwPeMWgPeers')?.addEventListener('click', e => {
        const del = e.target.closest('[data-wg-peer-del]');
        if (!del) return;
        collectOutbound(modalCtx.draft);
        const peers = Array.isArray(modalCtx.draft.settings?.peers) ? modalCtx.draft.settings.peers.slice() : [];
        peers.splice(+del.dataset.wgPeerDel, 1);
        modalCtx.draft.settings.peers = peers.length ? peers : [{ allowedIPs: ['0.0.0.0/0', '::/0'] }];
        renderModalBody();
      });
    }
  }

  function ensureTls(d) {
    d.streamSettings = d.streamSettings || {};
    d.streamSettings.tlsSettings = d.streamSettings.tlsSettings || { certificates: [] };
    if (!Array.isArray(d.streamSettings.tlsSettings.certificates)) d.streamSettings.tlsSettings.certificates = [];
    return d.streamSettings.tlsSettings;
  }

  async function genRealityKeys(e) {
    const btn = e.currentTarget; btn.disabled = true;
    try {
      const data = await fetchRealityKeyPair();
      if (document.getElementById('rwPeMRealityPrivate')) document.getElementById('rwPeMRealityPrivate').value = data.privateKey;
      if (document.getElementById('rwPeMRealityPublic')) document.getElementById('rwPeMRealityPublic').value = data.publicKey || '';
    } catch (err) { alert(err.message || String(err)); }
    finally { btn.disabled = false; }
  }
  async function genVlessEncryption(e) {
    const btn = e.currentTarget; btn.disabled = true;
    try {
      const resp = await fetch(`${cleanPath}/api/remnawave/profiles/vlessenc`, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          variant: val('rwPeMVlessAuth') || 'x25519',
          method: val('rwPeMVlessEncMethod') || 'native',
        }),
      });
      const data = await resp.json();
      if (!data.ok) throw new Error(data.error || 'Ошибка генерации');
      const dec = document.getElementById('rwPeMDecryption');
      const enc = document.getElementById('rwPeMEncryption');
      if (dec) dec.value = data.decryption || '';
      if (enc) enc.value = data.encryption || '';
    } catch (err) { alert(err.message || String(err)); }
    finally { btn.disabled = false; }
  }
  async function genMldsa65(e) {
    const btn = e.currentTarget; btn.disabled = true;
    try {
      const resp = await fetch(`${cleanPath}/api/remnawave/profiles/mldsa65`, { method: 'POST', credentials: 'same-origin' });
      const data = await resp.json();
      if (!data.ok) throw new Error(data.error || 'Ошибка генерации');
      const seed = document.getElementById('rwPeMReMldsaSeed');
      const verify = document.getElementById('rwPeMReMldsa');
      if (seed) seed.value = data.seed || '';
      if (verify) verify.value = data.verify || '';
    } catch (err) { alert(err.message || String(err)); }
    finally { btn.disabled = false; }
  }
  async function addWarpOutbound(e) {
    const btn = e.currentTarget;
    const existing = (config.outbounds || []).findIndex(o => o.tag === 'warp');
    if (existing >= 0 && !confirm('Аутбаунд warp уже есть. Заменить новой регистрацией Cloudflare WARP?')) return;
    btn.disabled = true;
    try {
      const resp = await fetch(`${cleanPath}/api/remnawave/profiles/warp`, { method: 'POST', credentials: 'same-origin' });
      const data = await resp.json();
      if (!data.ok || !data.outbound) throw new Error(data.error || 'Не удалось создать WARP');
      if (existing >= 0) config.outbounds[existing] = data.outbound;
      else config.outbounds.push(data.outbound);
      renderAll();
      showToast('WARP outbound добавлен');
    } catch (err) { alert(err.message || String(err)); }
    finally { btn.disabled = false; }
  }

  const OUTBOUND_CHECK_SKIP = ['freedom', 'blackhole', 'dns', 'loopback'];
  const outboundChecks = new Map();
  let outboundCheckBusy = false;

  function outboundCheckable(ob) {
    return !!ob && !OUTBOUND_CHECK_SKIP.includes(String(ob.protocol || '').toLowerCase());
  }
  const CHECK_VIA_STORAGE = 'rwPeCheckVia';
  function isWireguardOutbound(ob) { return String(ob?.protocol || '').toLowerCase() === 'wireguard'; }
  function checkViaCandidates() {
    return (config.outbounds || []).filter(ob => outboundCheckable(ob) && !isWireguardOutbound(ob) && ob.tag);
  }
  function checkViaOutbound() {
    const tag = document.getElementById('rwPeCheckVia')?.value || '';
    return tag ? checkViaCandidates().find(ob => ob.tag === tag) || null : null;
  }
  function renderCheckVia() {
    const sel = document.getElementById('rwPeCheckVia');
    if (!sel) return;
    const hasWg = (config.outbounds || []).some(isWireguardOutbound);
    sel.style.display = hasWg ? '' : 'none';
    const wanted = sel.value || localStorage.getItem(CHECK_VIA_STORAGE) || '';
    const tags = checkViaCandidates().map(ob => ob.tag);
    sel.innerHTML = '<option value="">WG напрямую</option>'
      + tags.map(t => `<option value="${esc(t)}">WG через ${esc(t)}</option>`).join('');
    sel.value = tags.includes(wanted) ? wanted : '';
    sel.disabled = outboundCheckBusy;
  }
  const CHECK_WHERE_STORAGE = 'rwPeCheckWhere';
  let outboundCheckers = [];
  function checkWhereId() { return +(document.getElementById('rwPeCheckWhere')?.value || 0); }
  async function loadOutboundCheckers() {
    const sel = document.getElementById('rwPeCheckWhere');
    if (!sel) return;
    try {
      const resp = await fetch(`${cleanPath}/api/outbound-checkers`, { credentials: 'same-origin' });
      const data = await resp.json();
      outboundCheckers = (data.checkers || []).filter(c => c.enabled !== false)
        .map(c => ({ id: c.id, name: c.name, loc: c.loc || c.last_info?.loc || '' }));
    } catch (_) { outboundCheckers = []; }
    const saved = +(localStorage.getItem(CHECK_WHERE_STORAGE) || 0);
    sel.innerHTML = '<option value="0">С сервера бота</option>'
      + outboundCheckers.map(c => `<option value="${c.id}">С чекера: ${esc(c.name)}${c.loc ? ' · ' + esc(c.loc) : ''}</option>`).join('');
    sel.value = outboundCheckers.some(c => c.id === saved) ? String(saved) : '0';
    sel.style.display = outboundCheckers.length ? '' : 'none';
    renderOutbounds();
  }
  function outboundFingerprint(ob) {
    let fp = '';
    try { fp = JSON.stringify(ob); } catch (_) { return ''; }
    fp += '|at:' + checkWhereId();
    return isWireguardOutbound(ob) ? fp + '|via:' + (checkViaOutbound()?.tag || '') : fp;
  }
  function outboundCheckFor(ob) {
    const st = outboundChecks.get(ob.tag || '');
    return st && st.fp === outboundFingerprint(ob) ? st : null;
  }
  function outboundCheckTitle(st) {
    if (st.state === 'busy') return 'Проверяется…';
    const from = st.source ? 'Проверено: ' + st.source : '';
    if (st.state === 'fail') return [st.error || 'Недоступен', st.hint, st.note, from].filter(Boolean).join('\n\n');
    const r = st.result || {};
    const parts = [from, `Задержка ${r.latency_ms} мс (первый запрос ${r.first_ms} мс)`].filter(Boolean);
    if (r.ip) parts.push('IP выхода: ' + r.ip);
    if (r.loc) parts.push('Страна: ' + r.loc + (r.colo ? ' · ' + r.colo : ''));
    if (r.warp && r.warp !== 'off') parts.push('WARP: ' + r.warp);
    if (r.note) parts.push(r.note);
    return parts.join('\n');
  }
  function outboundCheckCellHtml(ob, i) {
    if (!outboundCheckable(ob)) return '<span class="text-muted2">—</span>';
    const st = outboundCheckFor(ob);
    const busy = st?.state === 'busy';
    const btn = `<button type="button" class="rw-pe-icon-btn" data-out-check="${i}" ${busy || outboundCheckBusy ? 'disabled' : ''}
      title="Проверить доступность"><i data-lucide="${busy ? 'loader-2' : 'activity'}" class="w-3.5 h-3.5${busy ? ' rw-pe-spin' : ''}"></i></button>`;
    let badge = '';
    if (st && !busy) {
      const r = st.result || {};
      const text = st.state === 'ok'
        ? [`${r.latency_ms} мс`, r.loc, r.warp && r.warp !== 'off' ? 'WARP' : ''].filter(Boolean).join(' · ')
        : (st.error || 'Недоступен');
      badge = `<span class="rw-pe-chk ${st.state === 'ok' ? 'is-ok' : 'is-fail'}" title="${esc(outboundCheckTitle(st))}">
        <span class="rw-pe-chk-dot"></span><span class="rw-pe-chk-text">${esc(text)}</span></span>`;
    }
    return `<div class="rw-pe-chk-cell">${btn}${badge}</div>`;
  }
  function updateCheckAllBtn() {
    const btn = document.getElementById('rwPeOutboundCheckAll');
    if (btn) btn.disabled = outboundCheckBusy || !(config.outbounds || []).some(outboundCheckable);
    renderCheckVia();
    const piaBtn = document.getElementById('rwPeOutboundPiaRefresh');
    if (piaBtn) {
      const count = piaOutboundIndexes().length;
      piaBtn.style.display = count ? '' : 'none';
      piaBtn.disabled = piaRefreshBusy;
    }
  }

  async function runOutboundCheck(indexes) {
    if (outboundCheckBusy) return;
    const list = indexes.map(i => config.outbounds[i]).filter(outboundCheckable);
    if (!list.length) return;
    const snapshot = list.map(ob => ({ tag: ob.tag || '', fp: outboundFingerprint(ob) }));
    const via = list.some(isWireguardOutbound) ? checkViaOutbound() : null;
    const checkerId = checkWhereId();
    outboundCheckBusy = true;
    snapshot.forEach(s => outboundChecks.set(s.tag, { fp: s.fp, state: 'busy' }));
    renderOutbounds();
    try {
      const resp = await fetch(`${cleanPath}/api/remnawave/profiles/outbound-check`, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ outbounds: list, via, checker_id: checkerId || null }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      const source = data.source?.name || '';
      (data.results || []).forEach((r, k) => {
        const s = snapshot[k];
        if (!s) return;
        if (r.ok) outboundChecks.set(s.tag, { fp: s.fp, state: 'ok', result: r, source });
        else outboundChecks.set(s.tag, { fp: s.fp, state: 'fail', error: r.error || 'Недоступен', hint: r.hint, note: r.note, source });
      });
      if (list.length > 1) {
        const okCount = (data.results || []).filter(r => r.ok).length;
        showToast(`Проверка: доступно ${okCount} из ${list.length}`, okCount < list.length);
      }
    } catch (err) {
      snapshot.forEach(s => outboundChecks.delete(s.tag));
      showToast('Проверка не удалась: ' + (err.message || err), true);
    } finally {
      outboundCheckBusy = false;
      renderOutbounds();
    }
  }

  let piaServers = [];
  let piaSaved = { username: '', hasPassword: false, hasProxy: false };
  let piaAccount = null;
  function piaApplySaved(data) {
    if (!data) return;
    piaSaved = {
      username: data.username || '',
      hasPassword: !!data.hasPassword,
      hasProxy: !!data.hasProxy,
    };
  }
  function piaProxyField() {
    const note = piaSaved.hasProxy
      ? '<p class="text-[11px] text-muted2 mb-2">Прокси сохранён. Новое значение заменит его.</p>'
      : '';
    return `${note}<div class="rw-pe-field"><label for="rwPePiaProxy">Прокси для порта 1337</label>
      <input type="text" id="rwPePiaProxy" placeholder="socks5://user:pass@host:1080" autocomplete="off"></div>`;
  }
  function piaClearButton() {
    if (!piaSaved.username && !piaSaved.hasPassword && !piaSaved.hasProxy) return '';
    return '<button type="button" class="tw-btn tw-btn-ghost tw-btn-sm" id="rwPePiaClear">Очистить данные</button>';
  }
  function piaTypedProxy() {
    return (document.getElementById('rwPePiaProxy')?.value || '').trim();
  }
  function bindPiaClear() {
    document.getElementById('rwPePiaClear')?.addEventListener('click', async () => {
      if (!confirm('Стереть сохранённые логин, пароль и прокси PIA?')) return;
      try {
        const data = await piaPost('clear');
        piaApplySaved(data.saved);
        piaServers = [];
        piaAccount = null;
        paintPiaLogin();
      } catch (err) { alert(err.message || String(err)); }
    });
  }
  function countryLabel(code) {
    try {
      const name = new Intl.DisplayNames(['ru'], { type: 'region' }).of(code);
      return name && name !== code ? `${name} (${code})` : code;
    } catch (err) { return code; }
  }
  function closePiaModal() {
    document.getElementById('rwPePiaModal')?.classList.remove('is-open');
  }
  async function piaPost(path, body) {
    const resp = await fetch(`${cleanPath}/api/remnawave/profiles/pia/${path}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || 'Ошибка PIA');
    return data;
  }
  function paintPiaLogin() {
    const body = document.getElementById('rwPePiaBody');
    if (!body) return;
    const user = esc(piaSaved.username || '');
    const passPh = piaSaved.hasPassword ? 'Сохранён' : '';
    body.innerHTML = `
      <p class="text-[12px] text-muted2 mb-3">Логин, пароль и прокси сохраняются в настройках админки. Пароль в форму не подставляется.</p>
      ${piaProxyField()}
      <div class="rw-pe-field"><label for="rwPePiaUser">Логин PIA</label>
        <input type="text" id="rwPePiaUser" value="${user}" autocomplete="username"></div>
      <div class="rw-pe-field"><label for="rwPePiaPass">Пароль</label>
        <input type="password" id="rwPePiaPass" placeholder="${esc(passPh)}" autocomplete="current-password"></div>
      <div class="flex items-center gap-2">
        <button type="button" class="tw-btn tw-btn-primary tw-btn-sm" id="rwPePiaLogin">Войти</button>
        ${piaClearButton()}
      </div>`;
    document.getElementById('rwPePiaLogin')?.addEventListener('click', piaLogin);
    bindPiaClear();
  }
  function selectedPiaServer() {
    const hostname = document.getElementById('rwPePiaServer')?.value || '';
    return piaServers.find(item => item.hostname === hostname) || null;
  }
  function syncPiaAddLabel() {
    const btn = document.getElementById('rwPePiaAdd');
    const server = selectedPiaServer();
    if (!btn) return;
    btn.disabled = !server;
    const exists = server && (config.outbounds || []).some(ob => ob && ob.tag === server.tag);
    btn.textContent = exists ? 'Обновить ключ' : 'Добавить';
  }
  function paintPiaServers() {
    const regionId = document.getElementById('rwPePiaRegion')?.value || '';
    const select = document.getElementById('rwPePiaServer');
    if (!select) return;
    const items = piaServers.filter(item => !regionId || item.regionId === regionId);
    select.innerHTML = items.length
      ? items.map(item => `<option value="${esc(item.hostname)}">${esc(item.hostname)}</option>`).join('')
      : '<option value="">Нет серверов</option>';
    select.disabled = !items.length;
    syncPiaAddLabel();
  }
  async function piaLoadCountries() {
    const select = document.getElementById('rwPePiaCountry');
    if (!select) return;
    try {
      const data = await piaPost('countries');
      const countries = data.countries || [];
      select.innerHTML = '<option value="">Выберите страну</option>' + countries.map(item => {
        const code = item.code || '';
        return `<option value="${esc(code)}">${esc(countryLabel(code))}</option>`;
      }).join('');
    } catch (err) {
      select.innerHTML = '<option value="">Не удалось загрузить</option>';
      alert(err.message || String(err));
    }
  }
  async function piaLoadServers(countryCode) {
    piaServers = [];
    const region = document.getElementById('rwPePiaRegion');
    const server = document.getElementById('rwPePiaServer');
    if (region) { region.disabled = true; region.innerHTML = '<option value="">Загрузка…</option>'; }
    if (server) { server.disabled = true; server.innerHTML = '<option value="">Загрузка…</option>'; }
    syncPiaAddLabel();
    if (!countryCode) {
      if (region) region.innerHTML = '<option value="">Сначала страна</option>';
      if (server) server.innerHTML = '<option value="">Сначала страна</option>';
      return;
    }
    try {
      const data = await piaPost('servers', { countryCode });
      piaServers = data.servers || [];
      const regions = data.regions || [];
      if (region) {
        region.innerHTML = '<option value="">Все регионы</option>' + regions.map(item =>
          `<option value="${esc(item.id)}">${esc(item.name)}</option>`
        ).join('');
        region.disabled = !regions.length;
      }
      paintPiaServers();
      if (!piaServers.length) alert('В этой стране нет WireGuard-серверов PIA');
    } catch (err) {
      if (region) region.innerHTML = '<option value="">Ошибка</option>';
      if (server) server.innerHTML = '<option value="">Ошибка</option>';
      alert(err.message || String(err));
    }
  }
  function paintPiaCabinet(account) {
    const body = document.getElementById('rwPePiaBody');
    if (!body) return;
    const name = esc(account.accountHint || account.username || '');
    body.innerHTML = `
      <div class="flex items-center justify-between gap-2 mb-3">
        <span class="text-[13px]">${name}</span>
        <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" id="rwPePiaLogout">Выйти</button>
      </div>
      ${piaProxyField()}
      <div class="rw-pe-field"><label for="rwPePiaCountry">Страна</label>
        <select id="rwPePiaCountry"><option value="">Загрузка…</option></select></div>
      <div class="rw-pe-field"><label for="rwPePiaRegion">Регион</label>
        <select id="rwPePiaRegion" disabled><option value="">Сначала страна</option></select></div>
      <div class="rw-pe-field"><label for="rwPePiaServer">Сервер</label>
        <select id="rwPePiaServer" disabled><option value="">Сначала страна</option></select></div>
      <div class="flex items-center gap-2">
        <button type="button" class="tw-btn tw-btn-primary tw-btn-sm" id="rwPePiaAdd" disabled>Добавить</button>
        ${piaClearButton()}
      </div>`;
    document.getElementById('rwPePiaLogout')?.addEventListener('click', piaLogout);
    document.getElementById('rwPePiaCountry')?.addEventListener('change', (e) => piaLoadServers(e.target.value));
    document.getElementById('rwPePiaRegion')?.addEventListener('change', paintPiaServers);
    document.getElementById('rwPePiaServer')?.addEventListener('change', syncPiaAddLabel);
    document.getElementById('rwPePiaAdd')?.addEventListener('click', piaAddOutbound);
    bindPiaClear();
    piaLoadCountries();
  }
  async function openPiaModal() {
    document.getElementById('rwPePiaModal')?.classList.add('is-open');
    const body = document.getElementById('rwPePiaBody');
    if (body) body.innerHTML = '<p class="text-[12px] text-muted2">Загрузка…</p>';
    try {
      const data = await piaPost('account');
      piaApplySaved(data.saved);
      piaAccount = data.account || null;
      if (data.account) {
        paintPiaCabinet(data.account);
      } else if (piaSaved.username && piaSaved.hasPassword) {
        const logged = await piaPost('login', {});
        piaApplySaved(logged.saved);
        piaAccount = logged.account || { username: piaSaved.username };
        paintPiaCabinet(piaAccount);
      } else {
        paintPiaLogin();
      }
    } catch (err) {
      paintPiaLogin();
      alert(err.message || String(err));
    }
  }
  async function piaLogin() {
    const btn = document.getElementById('rwPePiaLogin');
    const username = (document.getElementById('rwPePiaUser')?.value || '').trim();
    const password = document.getElementById('rwPePiaPass')?.value || '';
    if (btn) btn.disabled = true;
    try {
      const data = await piaPost('login', { username, password, proxy: piaTypedProxy() });
      const pass = document.getElementById('rwPePiaPass');
      if (pass) pass.value = '';
      piaApplySaved(data.saved);
      piaAccount = data.account || { username: username || piaSaved.username };
      paintPiaCabinet(piaAccount);
    } catch (err) {
      alert(err.message || String(err));
      if (btn) btn.disabled = false;
    }
  }
  async function piaLogout() {
    const btn = document.getElementById('rwPePiaLogout');
    if (btn) btn.disabled = true;
    try {
      await piaPost('logout');
      piaServers = [];
      piaAccount = null;
      paintPiaLogin();
    } catch (err) {
      alert(err.message || String(err));
      if (btn) btn.disabled = false;
    }
  }
  let piaRefreshBusy = false;
  function isPiaOutbound(ob) {
    return isWireguardOutbound(ob) && (String(ob.tag || '').toLowerCase().startsWith('pia-') || !!ob.piaHostname);
  }
  function piaOutboundIndexes() {
    return (config.outbounds || []).map((ob, i) => (isPiaOutbound(ob) ? i : -1)).filter(i => i >= 0);
  }
  const PIA_REFRESH_STATUS = {
    updated: ['is-ok', 'Обновлён'],
    moved: ['is-warn', 'Другой регион'],
    skipped: ['is-skip', 'Пропущен'],
    error: ['is-fail', 'Ошибка'],
  };
  function paintPiaRefreshResults(results) {
    const body = document.getElementById('rwPePiaBody');
    if (!body) return;
    const changed = results.filter(r => r.outbound).length;
    body.innerHTML = `
      <p class="text-[12px] text-muted2 mb-3">${changed
        ? `Новые ключи у ${changed} из ${results.length}. Изменения в редакторе — <b>сохраните профиль</b>, чтобы они попали на ноды.`
        : 'Ни один аутбаунд не обновлён.'}</p>
      <div class="rw-pe-pia-res">${results.map(r => {
        const [cls, label] = PIA_REFRESH_STATUS[r.status] || ['is-skip', r.status];
        return `<div class="rw-pe-pia-res-row">
          <span class="rw-pe-pia-res-badge ${cls}">${esc(label)}</span>
          <code>${esc(r.tag)}</code>
          <span class="rw-pe-pia-res-msg">${esc(r.message || '')}${r.endpoint ? ` · <code>${esc(r.endpoint)}</code>` : ''}</span>
        </div>`;
      }).join('')}</div>
      <div class="flex justify-end mt-3">
        <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" id="rwPePiaResClose">Закрыть</button>
      </div>`;
    document.getElementById('rwPePiaResClose')?.addEventListener('click', closePiaModal);
  }
  async function piaRefreshAll() {
    if (piaRefreshBusy) return;
    const indexes = piaOutboundIndexes();
    if (!indexes.length) return;
    if (!confirm(`Перевыпустить ключи у PIA-аутбаундов (${indexes.length})?\n\n`
      + 'Регион прежний, если его нет или он не отвечает — другой регион той же страны. '
      + 'Если страны у PIA больше нет — аутбаунд пропускается. Теги не меняются.')) return;
    piaRefreshBusy = true;
    updateCheckAllBtn();
    document.getElementById('rwPePiaModal')?.classList.add('is-open');
    const body = document.getElementById('rwPePiaBody');
    if (body) body.innerHTML = `<p class="text-[12px] text-muted2"><i data-lucide="loader-2" class="w-3.5 h-3.5 rw-pe-spin inline"></i>
      Регистрирую ключи у ${indexes.length} аутбаундов… Это может занять до минуты.</p>`;
    refreshIcons();
    try {
      const list = indexes.map(i => config.outbounds[i]);
      const data = await piaPost('refresh', { outbounds: list });
      const results = data.results || [];
      results.forEach(r => {
        if (!r.outbound) return;
        const idx = (config.outbounds || []).findIndex(ob => ob && ob.tag === r.tag);
        if (idx >= 0) config.outbounds[idx] = r.outbound;
      });
      renderAll();
      paintPiaRefreshResults(results);
      const changed = results.filter(r => r.outbound).length;
      showToast(`PIA: обновлено ${changed} из ${results.length}`, changed < results.length);
    } catch (err) {
      if (body) body.innerHTML = `<p class="text-[12px] rw-pe-bal-warn">${esc(err.message || String(err))}</p>
        <p class="text-[12px] text-muted2 mt-2">Если не выполнен вход — нажмите «+ PIA» и войдите в аккаунт.</p>`;
    } finally {
      piaRefreshBusy = false;
      updateCheckAllBtn();
    }
  }

  async function piaAddOutbound() {
    const btn = document.getElementById('rwPePiaAdd');
    const server = selectedPiaServer();
    if (!server) return;
    const existing = (config.outbounds || []).findIndex(ob => ob && ob.tag === server.tag);
    if (existing >= 0 && !confirm('Аутбаунд уже есть. Заменить новой регистрацией ключа PIA?')) return;
    if (btn) btn.disabled = true;
    try {
      const typedProxy = piaTypedProxy();
      const data = await piaPost('add', {
        hostname: server.hostname,
        regionId: server.regionId,
        ...(typedProxy ? { proxy: typedProxy } : {}),
      });
      if (typedProxy) piaSaved = { ...piaSaved, hasProxy: true };
      if (!data.outbound) throw new Error('PIA не вернул аутбаунд');
      const idx = (config.outbounds || []).findIndex(ob => ob && ob.tag === (data.tag || server.tag));
      if (idx >= 0) config.outbounds[idx] = data.outbound;
      else config.outbounds.push(data.outbound);
      renderAll();
      syncPiaAddLabel();
      showToast(idx >= 0 ? 'PIA outbound обновлён' : 'PIA outbound добавлен');
    } catch (err) {
      alert(err.message || String(err));
    } finally {
      if (btn) btn.disabled = false;
      syncPiaAddLabel();
    }
  }

  /* ── inbound form ── */
  function inboundProtocolBlock(d) {
    const p = normalizeProtocol(d.protocol), s = d.settings || {};
    if (p === 'vless') {
      return `
        <p class="text-[12px] text-muted2 mb-2">Клиенты (UUID) выдаёт Remnawave. Обычный VLESS — оба поля <code>none</code>. Кнопка ниже собирает пару как <code>xray vlessenc</code>.</p>
        <div class="rw-pe-field"><label>decryption (сервер)</label>
          <textarea id="rwPeMDecryption" rows="2" class="font-mono text-[11px]" placeholder="none">${esc(s.decryption || 'none')}</textarea></div>
        <div class="rw-pe-field"><label>encryption (клиент)</label>
          <textarea id="rwPeMEncryption" rows="2" class="font-mono text-[11px]" placeholder="none">${esc(s.encryption || '')}</textarea></div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Аутентификация</label>
            <select id="rwPeMVlessAuth">
              <option value="x25519">X25519</option>
              <option value="mlkem768">ML-KEM-768 (PQ)</option>
            </select></div>
          <div class="rw-pe-field"><label>Вид трафика</label>
            <select id="rwPeMVlessEncMethod">
              <option value="native" selected>native</option>
              <option value="xorpub">xorpub</option>
              <option value="random">random</option>
            </select></div>
        </div>
        <div class="flex flex-wrap gap-2 mt-1">
          <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" id="rwPeMGenVlessEnc"><i data-lucide="key-round" class="w-3.5 h-3.5"></i> Сгенерировать Encryption</button>
          <button type="button" class="tw-btn tw-btn-ghost tw-btn-sm" id="rwPeMVlessNone">Сбросить в none</button>
        </div>`;
    }
    if (p === 'vmess') return `<p class="text-[12px] text-muted2">Клиенты VMess управляются Remnawave (settings.clients).</p>`;
    if (p === 'trojan') return `<p class="text-[12px] text-muted2">Клиенты Trojan управляются Remnawave (settings.clients).</p>`;
    if (p === 'shadowsocks') {
      const method = s.method || 'chacha20-ietf-poly1305';
      const nw = ssInboundNetwork(s.network);
      const ss2022 = isSs2022InboundMethod(method);
      return `
        <p class="text-[12px] text-muted2 mb-2">Клиенты Shadowsocks управляются Remnawave (<code>settings.clients</code>). Пароль пользователя — в карточке клиента панели, не здесь.</p>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>method</label>
            <select id="rwPeMSSMethod">${ssInboundMethodOptionsHtml(method)}</select></div>
          <div class="rw-pe-field"><label>network</label>
            <select id="rwPeMSSNetwork">${SS_INBOUND_NETWORKS.map(n => `<option value="${n.value}"${nw === n.value ? ' selected' : ''}>${n.label}</option>`).join('')}</select></div>
        </div>
        ${ss2022 ? `
        <p class="text-[12px] text-muted2 mt-2 mb-2">SS2022: <code>password</code> инбаунда — ключ сервера (base64). В ссылке клиенту будет <code>серверный:пользовательский</code>.</p>
        <div class="rw-pe-field"><label>password (ключ сервера) ${genBtn('rwPeMGenSsPass', 'Сгенерировать ключ SS2022')}</label>
          <input id="rwPeMSSPassword" class="font-mono text-[12px]" value="${esc(s.password || '')}" autocomplete="new-password"></div>` : `
        <p class="text-[11px] text-muted2 mb-0 mt-2">Классический метод — поле <code>password</code> в профиле не пишется.</p>`}`;
    }
    if (p === 'hysteria') {
      const hs = d.streamSettings?.hysteriaSettings || {};
      const udpObfs = d.streamSettings?.finalmask?.udp?.[0] || {};
      const obfsType = udpObfs.type || '';
      const obfsPass = udpObfs.settings?.password || '';
      const masq = hs.masquerade || {};
      const masqType = masq.type || '';
      const idle = hs.udpIdleTimeout != null ? hs.udpIdleTimeout : '';
      return `
        <p class="text-[12px] text-muted2 mb-2">Клиенты Hysteria управляются Remnawave (<code>settings.clients</code>). TLS обязателен.</p>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>UDP idle timeout (сек)</label>
            <input id="rwPeMHyIdle" type="number" min="0" value="${esc(idle)}" placeholder="пусто = по умолчанию Xray"></div>
          <div class="rw-pe-field"><label>UDP obfs (finalmask)</label>
            <select id="rwPeMHyObfsType">
              <option value=""${!obfsType ? ' selected' : ''}>— нет —</option>
              <option value="salamander"${obfsType === 'salamander' ? ' selected' : ''}>salamander</option>
            </select></div>
          <div class="rw-pe-field"><label>obfs password ${genBtn('rwPeMGenHyObfs', 'Сгенерировать пароль')}</label>
            <input id="rwPeMHyObfsPass" value="${esc(obfsPass)}" ${obfsType ? '' : 'disabled'}></div>
          <div class="rw-pe-field"><label>masquerade</label>
            <select id="rwPeMHyMasqType">
              <option value=""${!masqType ? ' selected' : ''}>— нет —</option>
              <option value="file"${masqType === 'file' ? ' selected' : ''}>file</option>
              <option value="proxy"${masqType === 'proxy' ? ' selected' : ''}>proxy</option>
              <option value="string"${masqType === 'string' ? ' selected' : ''}>string</option>
            </select></div>
        </div>
        ${masqType === 'file' ? `<div class="rw-pe-field"><label>directory</label><input id="rwPeMHyMasqDir" value="${esc(masq.dir || '')}" placeholder="/var/www/html"></div>` : ''}
        ${masqType === 'proxy' ? `<div class="rw-pe-field"><label>url</label><input id="rwPeMHyMasqUrl" value="${esc(masq.url || '')}" placeholder="https://example.com"></div>` : ''}
        ${masqType === 'string' ? `<div class="rw-pe-field"><label>content</label><textarea id="rwPeMHyMasqContent" rows="3">${esc(masq.content || '')}</textarea></div>` : ''}`;
    }
    return '';
  }

  function renderTransportFieldHtml(net, field, t) {
    const id = transportFieldId(net, field.key);
    const label = field.label || TRANSPORT_FIELD_LABELS[field.key] || field.key;
    const val = (() => {
      if (field.key === 'headerType') return (t.header?.type === 'http') ? 'http' : 'none';
      if (field.key === 'header') return stringifyTransportValue(t.header?.type === 'http' ? t.header : defaultTcpHttpHeader());
      if (net === 'xhttp' && field.level === 'extra') return stringifyTransportValue(t[field.key] ?? readTransportField(t.extra || {}, field.key));
      return stringifyTransportValue(t[field.key]);
    })();
    if (field.kind === 'bool') {
      return `<div class="rw-pe-field rw-pe-field-full">${twSwitchRow(id, val === '1' || val === 'true', esc(label))}</div>`;
    }
    if (field.kind === 'select') {
      const opts = (field.options || []).map(o => {
        const v = o || '';
        const sel = (val || (field.key === 'mode' ? 'auto' : '')) === v ? ' selected' : '';
        const text = v || '— по умолчанию —';
        return `<option value="${esc(v)}"${sel}>${esc(text)}</option>`;
      }).join('');
      return `<div class="rw-pe-field"><label>${esc(label)}</label><select id="${id}">${opts}</select></div>`;
    }
    if (field.kind === 'json') {
      return `<div class="rw-pe-field rw-pe-field-full"><label>${esc(label)}</label>
        <textarea id="${id}" rows="5" class="font-mono text-[11px]" placeholder="${esc(field.placeholder || '{}')}">${esc(val)}</textarea></div>`;
    }
    if (field.kind === 'number') {
      return `<div class="rw-pe-field"><label>${esc(label)}</label>
        <input id="${id}" type="number" value="${esc(val)}" placeholder="${esc(field.placeholder || '')}"></div>`;
    }
    return `<div class="rw-pe-field"><label>${esc(label)}</label>
      <input id="${id}" value="${esc(val)}" placeholder="${esc(field.placeholder || '')}"></div>`;
  }

  function inboundTransportBlock(net, t) {
    const schema = INBOUND_TRANSPORT_SCHEMA[net];
    if (!schema?.length) return '';
    let html = '';
    const xpaddingOn = net === 'xhttp' && (t.xPaddingObfsMode === true || t.xPaddingObfsMode === 'true' || t.xPaddingObfsMode === 1);
    for (const field of schema) {
      if (net === 'xhttp' && XHTTP_INBOUND_SKIP.has(field.key)) continue;
      if (field.showIf === 'httpHeader' && t.header?.type !== 'http') continue;
      if (field.section === 'xpaddingAdvanced' && !xpaddingOn) continue;
      if (field.section === 'xpadding' && field.key !== 'xPaddingObfsMode' && !xpaddingOn) continue;
      html += renderTransportFieldHtml(net, field, t);
    }
    if (net === 'xhttp') {
      html = `<p class="text-[11px] text-muted2 rw-pe-field-full mb-1">Расширенные поля XHTTP хранятся в <code>xhttpSettings.extra</code>.</p>` + html;
    }
    return `<div class="rw-pe-field-grid">${html}</div>`;
  }

  function collectInboundTransport(ss, net) {
    const schema = INBOUND_TRANSPORT_SCHEMA[net];
    if (!schema?.length) return;
    const tkey = networkKey(net);
    ss[tkey] = ss[tkey] || {};
    const tr = { ...ss[tkey] };
    const patch = {};

    if (net === 'tcp') {
      const hdrType = val(transportFieldId(net, 'headerType')) || 'none';
      if (hdrType === 'http') {
        const raw = val(transportFieldId(net, 'header'));
        let header = defaultTcpHttpHeader();
        if (raw) { try { header = JSON.parse(raw); header.type = 'http'; } catch (_) {} }
        tr.header = header;
      } else delete tr.header;
      if (Object.keys(tr).length) ss[tkey] = tr; else delete ss[tkey];
      return;
    }

    if (net === 'ws') {
      const path = val(transportFieldId(net, 'path'));
      const host = val(transportFieldId(net, 'host'));
      const headersRaw = val(transportFieldId(net, 'headers'));
      if (path !== undefined) tr.path = path.trim() || '/';
      if (host !== undefined) {
        const h = host.trim();
        if (h) { tr.host = h; tr.headers = { ...(tr.headers || {}), Host: h }; }
        else { delete tr.host; if (tr.headers) { delete tr.headers.Host; delete tr.headers.host; } }
      }
      if (headersRaw !== undefined) {
        const parsed = parseTransportFieldValue({ kind: 'json' }, headersRaw);
        if (parsed) tr.headers = parsed;
        else if (!headersRaw.trim()) delete tr.headers;
      }
      ss[tkey] = tr;
      return;
    }

    if (net === 'grpc') {
      for (const field of schema) {
        const id = transportFieldId(net, field.key);
        const el = document.getElementById(id);
        if (!el) continue;
        const raw = field.kind === 'bool' ? el.checked : el.value;
        writeTransportField(tr, field.key, parseTransportFieldValue(field, raw));
      }
      ss[tkey] = tr;
      return;
    }

    if (net === 'xhttp') {
      migrateXhttpRootToExtra(tr);
      const extra = { ...getXhttpExtraRecord(tr) };
      for (const field of schema) {
        if (XHTTP_INBOUND_SKIP.has(field.key)) continue;
        const id = transportFieldId(net, field.key);
        const el = document.getElementById(id);
        if (!el) continue;
        const raw = field.kind === 'bool' ? el.checked : el.value;
        let parsed = parseTransportFieldValue(field, raw);
        if (field.key === 'xPaddingObfsMode' && parsed && !readTransportField(extra, 'xPaddingBytes')) {
          writeTransportField(extra, 'xPaddingBytes', '100-1000');
        }
        if (field.level === 'extra') writeTransportField(extra, field.key, parsed);
        else writeTransportField(tr, field.key, parsed);
      }
      if (Object.keys(extra).length) tr.extra = extra; else delete tr.extra;
      for (const fk of XHTTP_EXTRA_FIELD_KEYS) writeTransportField(tr, fk, undefined);
      ss[tkey] = tr;
    }
  }

  /* ── option/select helpers ── */
  function opts(arr, cur, autoLabel) {
    let h = autoLabel ? `<option value=""${!cur ? ' selected' : ''}>${autoLabel}</option>` : '';
    h += arr.map(x => `<option value="${esc(x)}"${cur === x ? ' selected' : ''}>${esc(x)}</option>`).join('');
    return h;
  }
  /* Кандидаты в target (dest) для Reality: TLS 1.3 + HTTP/2, сайт не отдаёт
     редирект на другой домен и не лежит в РФ. serverNames всегда совпадает
     с выбранным доменом, иначе Reality не поднимется. */
  const REALITY_TARGETS = [
    // Microsoft
    'www.microsoft.com', 'www.bing.com', 'www.office.com', 'www.xbox.com', 'www.skype.com',
    // Apple
    'www.apple.com', 'swdist.apple.com', 'itunes.apple.com', 'gateway.icloud.com', 'www.icloud.com',
    // Google
    'dl.google.com', 'www.google.com',
    // Производители железа
    'www.nvidia.com', 'www.intel.com', 'www.amd.com', 'www.asus.com', 'www.msi.com',
    'www.dell.com', 'www.hp.com', 'www.lenovo.com', 'www.samsung.com', 'www.lg.com', 'www.sony.com',
    // Прочие крупные
    'www.amazon.com', 'www.cloudflare.com', 'www.tesla.com', 'www.ibm.com', 'www.oracle.com',
    'www.python.org', 'www.yahoo.co.jp', 'www.lovelive-anime.jp',
  ];
  function pickRealityTarget() {
    return REALITY_TARGETS[Math.floor(Math.random() * REALITY_TARGETS.length)];
  }
  /* Новый Reality-инбаунд: случайный dest (как список панели) и shortIds
     как в SSH-шаблоне — пустой + один hex8. Пустой нужен клиентам без shortId. */
  function seedRealityPreset(ib) {
    const rs = ib?.streamSettings?.realitySettings;
    if (!rs) return ib;
    const host = pickRealityTarget();
    rs.target = host + ':443';
    rs.serverNames = [host];
    rs.shortIds = ['', randomHex(8)];
    if (!rs.fingerprint) rs.fingerprint = 'firefox';
    return ib;
  }
  async function fetchRealityKeyPair() {
    const resp = await fetch(`${cleanPath}/api/remnawave/profiles/x25519`, { method: 'POST', credentials: 'same-origin' });
    const data = await resp.json();
    if (!data.ok) throw new Error(data.error || 'Не удалось сгенерировать x25519');
    return data;
  }
  async function ensureRealityKeys(ib) {
    const rs = ib?.streamSettings?.realitySettings;
    if (!rs || (rs.privateKey && String(rs.privateKey).trim())) return ib;
    try {
      const data = await fetchRealityKeyPair();
      rs.privateKey = data.privateKey;
      if (data.publicKey) { rs.password = data.publicKey; delete rs.publicKey; }
    } catch (_) {}
    return ib;
  }
  async function seedInboundFromPreset(ib) {
    const c = seedRealityPreset(deepClone(ib));
    c.port = pickInboundPort(c.port);
    const net = canonicalNetwork(c.streamSettings?.network, c.protocol);
    if (net === 'ws') {
      const ws = (c.streamSettings.wsSettings = c.streamSettings.wsSettings || {});
      if (!String(ws.path || '').trim() || ws.path === '/') ws.path = '/' + randomHex(8);
    }
    if (net === 'grpc') {
      const gs = (c.streamSettings.grpcSettings = c.streamSettings.grpcSettings || {});
      if (!String(gs.serviceName || '').trim()) gs.serviceName = randomHex(8);
    }
    if (normalizeProtocol(c.protocol) === 'shadowsocks') {
      c.settings = c.settings || {};
      c.settings.clients = c.settings.clients || [];
      if (isSs2022InboundMethod(c.settings.method)) {
        if (!String(c.settings.password || '').trim()) {
          c.settings.password = generateSsPassword(c.settings.method);
        }
      } else {
        delete c.settings.password;
      }
    }
    if (normalizeProtocol(c.protocol) === 'hysteria') {
      c.streamSettings = c.streamSettings || {};
      c.streamSettings.security = 'tls';
      c.streamSettings.network = 'hysteria';
      if (!c.streamSettings.finalmask) c.streamSettings.finalmask = { quicParams: { congestion: 'bbr' } };
    }
    await ensureRealityKeys(c);
    return c;
  }
  function applyQuicParamsFromForm(ss) {
    if (!document.getElementById('rwPeMHyCongestion')) return;
    ss.finalmask = ss.finalmask || {};
    const qp = { ...(ss.finalmask.quicParams || {}) };
    const cong = val('rwPeMHyCongestion');
    if (cong) qp.congestion = cong; else delete qp.congestion;
    if (checked('rwPeMHyDebug')) qp.debug = true; else delete qp.debug;
    const brutalUp = (val('rwPeMHyBrutalUp') || '').trim();
    const brutalDown = (val('rwPeMHyBrutalDown') || '').trim();
    if (brutalUp) qp.brutalUp = brutalUp; else delete qp.brutalUp;
    if (brutalDown) qp.brutalDown = brutalDown; else delete qp.brutalDown;
    if (Object.keys(qp).length) ss.finalmask.quicParams = qp; else delete ss.finalmask.quicParams;
  }
  function collectHysteriaMasquerade() {
    const type = val('rwPeMHyMasqType') || '';
    if (!type) return undefined;
    const m = { type };
    if (type === 'file') m.dir = (val('rwPeMHyMasqDir') || '').trim();
    else if (type === 'proxy') m.url = (val('rwPeMHyMasqUrl') || '').trim();
    else if (type === 'string') m.content = val('rwPeMHyMasqContent') || '';
    return m;
  }
  function hysteriaInboundQuicBlock(fm) {
    const qp = fm.quicParams || {};
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="gauge" class="w-3.5 h-3.5"></i> QUIC / BBR (finalmask)</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>congestion</label>
            <select id="rwPeMHyCongestion">
              <option value=""${!qp.congestion ? ' selected' : ''}>— не задавать —</option>
              <option value="bbr"${qp.congestion === 'bbr' ? ' selected' : ''}>bbr</option>
              <option value="cubic"${qp.congestion === 'cubic' ? ' selected' : ''}>cubic</option>
            </select></div>
          <div class="rw-pe-field"><label>debug</label>${twSwitch('rwPeMHyDebug', !!qp.debug)}</div>
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>brutalUp</label><input id="rwPeMHyBrutalUp" value="${esc(qp.brutalUp || '')}" placeholder="100 mbps"></div>
          <div class="rw-pe-field"><label>brutalDown</label><input id="rwPeMHyBrutalDown" value="${esc(qp.brutalDown || '')}" placeholder="100 mbps"></div>
        </div>
      </div>`;
  }

  /* ── TLS ── */
  function pemLines(raw) {
    if (Array.isArray(raw)) return raw.map(v => String(v).trim()).filter(Boolean);
    return String(raw || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  }
  function pemToText(raw) {
    return Array.isArray(raw) ? raw.join('\n') : String(raw || '');
  }
  function hasInlineCert(c) {
    if (!c) return false;
    if (Object.prototype.hasOwnProperty.call(c, 'certificate') || Object.prototype.hasOwnProperty.call(c, 'key')) return true;
    const cert = c.certificate;
    const key = c.key;
    const hasCert = Array.isArray(cert) ? cert.some(Boolean) : !!cert;
    const hasKey = Array.isArray(key) ? key.some(Boolean) : !!key;
    return !!(hasCert || hasKey);
  }
  function certSourceMode(c) {
    if (c?.mode === 'content' || c?.mode === 'path') return c.mode;
    return hasInlineCert(c) ? 'content' : 'path';
  }

  function wildcardExpiry(item) {
    if (!item?.not_after) return null;
    const end = new Date(item.not_after);
    if (Number.isNaN(end.getTime())) return null;
    return { date: end.toLocaleDateString('ru-RU'), days: Math.floor((end - Date.now()) / 86400000) };
  }
  function wildcardLabel(item) {
    const same = wildcardCerts.filter(c => c.domain === item.domain).length;
    const base = '*.' + item.domain;
    const exp = wildcardExpiry(item);
    const tail = exp ? (exp.days < 0 ? ` · истёк ${exp.date}` : ` · до ${exp.date}`) : '';
    return (same > 1 ? `${base} · ${String(item.id).slice(0, 8)}` : base) + tail;
  }
  // Вставленный содержимым сертификат, совпадающий с записью библиотеки
  function wildcardForCert(c) {
    const pem = pemLines(c?.certificate).join('\n');
    if (!pem) return null;
    return wildcardCerts.find(item => pemLines(item.certificate).join('\n') === pem) || null;
  }
  function wildcardExpiryHint(c) {
    const item = wildcardForCert(c);
    const exp = wildcardExpiry(item);
    if (!item) return '';
    const color = !exp ? '' : exp.days < 0 ? 'color:#e11d48;font-weight:600;' : exp.days < 14 ? 'color:#d97706;' : '';
    const when = !exp ? '' : exp.days < 0 ? `, истёк ${exp.date}` : `, действует до ${exp.date} (${exp.days} дн.)`;
    return `<div class="rw-pe-hint" style="${color}">Из библиотеки: *.${esc(item.domain)}${when}</div>`;
  }

  function certBlockHtml(c, i, total) {
    const mode = certSourceMode(c);
    const pathFields = `
        <div class="rw-pe-field"><label>Путь к сертификату (certificateFile)</label><input data-cert-certfile="${i}" value="${esc(c.certificateFile || '')}" placeholder="/etc/letsencrypt/live/example.com/fullchain.pem"></div>
        <div class="rw-pe-field"><label>Путь к ключу (keyFile)</label><input data-cert-keyfile="${i}" value="${esc(c.keyFile || '')}" placeholder="/etc/letsencrypt/live/example.com/privkey.pem"></div>`;
    const contentFields = `
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Содержимое сертификата</label><textarea data-cert-pem="${i}" rows="6" placeholder="-----BEGIN CERTIFICATE-----">${esc(pemToText(c.certificate))}</textarea></div>
          <div class="rw-pe-field"><label>Содержимое ключа</label><textarea data-cert-keypem="${i}" rows="6" placeholder="-----BEGIN PRIVATE KEY-----">${esc(pemToText(c.key))}</textarea></div>
        </div>`;
    return `
      <div class="rw-pe-subcard" data-cert="${i}" data-cert-mode="${mode}">
        <div class="flex items-center justify-between gap-2 mb-2">
          <span class="text-[11.5px] font-semibold text-muted2">Сертификат #${i + 1}</span>
          <div class="flex gap-1">
            <button type="button" class="rw-pe-icon-btn" data-cert-add title="Добавить"><i data-lucide="plus" class="w-3.5 h-3.5"></i></button>
            ${total > 1 ? `<button type="button" class="rw-pe-icon-btn is-danger" data-cert-del="${i}" title="Удалить"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>` : ''}
          </div>
        </div>
        <div class="rw-pe-field">
          <label>Wildcard-сертификат</label>
          <select data-cert-wildcard="${i}">
            <option value="">Подставить по домену</option>
            ${wildcardCerts.map(item => `<option value="${esc(item.id)}">${esc(wildcardLabel(item))}</option>`).join('')}
          </select>
          ${wildcardCerts.length ? '' : '<div class="rw-pe-hint">Список пуст. Добавьте сертификат на странице профилей.</div>'}
          ${mode === 'content' ? wildcardExpiryHint(c) : ''}
        </div>
        <div class="rw-pe-tabs rw-pe-cert-mode">
          <button type="button" class="rw-pe-tab${mode === 'path' ? ' is-active' : ''}" data-cert-mode-set="${i}" data-mode="path">Путь</button>
          <button type="button" class="rw-pe-tab${mode === 'content' ? ' is-active' : ''}" data-cert-mode-set="${i}" data-mode="content">Содержимое</button>
        </div>
        ${mode === 'content' ? contentFields : pathFields}
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Usage</label><select data-cert-usage="${i}">${opts(USAGE_OPTS, c.usage || 'encipherment')}</select></div>
          <div class="rw-pe-field"><label>OCSP Stapling (сек)</label><input type="number" data-cert-ocsp="${i}" value="${esc(c.ocspStapling != null ? c.ocspStapling : 3600)}"></div>
        </div>
        <div class="flex flex-wrap gap-4 mt-1">
          ${twSwitchRow(`rwPeMCertOtl${i}`, !!c.oneTimeLoading, 'Однократная загрузка').replace('id="rwPeMCertOtl' + i + '"', `data-cert-otl="${i}" id="rwPeMCertOtl${i}"`)}
          ${(c.usage || 'encipherment') === 'issue' ? twSwitchRow(`rwPeMCertBuild${i}`, !!c.buildChain, 'Build Chain').replace(`id="rwPeMCertBuild${i}"`, `data-cert-build="${i}" id="rwPeMCertBuild${i}"`) : ''}
        </div>
      </div>`;
  }

  const LETSENCRYPT_LIVE_DIR = '/etc/letsencrypt/live';
  const LE_CERT_PATH_RE = /^\/etc\/letsencrypt\/live\/[^/]+\/(fullchain|privkey)\.pem$/;

  function sniToDomain(raw) {
    let s = String(raw || '').trim().toLowerCase();
    if (!s) return '';
    s = s.replace(/^[a-z][a-z0-9+.-]*:\/\//, '');
    s = s.split('/')[0].split(':')[0].replace(/^\*\./, '');
    if (!s || /^\d{1,3}(\.\d{1,3}){3}$/.test(s)) return '';
    if (!/^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/.test(s)) return '';
    return s;
  }
  function letsencryptCertPaths(sni) {
    const domain = sniToDomain(sni);
    if (!domain) return null;
    const base = `${LETSENCRYPT_LIVE_DIR}/${domain}`;
    return { certificateFile: `${base}/fullchain.pem`, keyFile: `${base}/privkey.pem` };
  }
  function isLetsencryptCertPair(cert) {
    const cf = String(cert?.certificateFile || '').trim();
    const kf = String(cert?.keyFile || '').trim();
    if (!cf && !kf) return true;
    return LE_CERT_PATH_RE.test(cf) && LE_CERT_PATH_RE.test(kf);
  }
  function applyLetsencryptCerts(tls) {
    if (!tls || typeof tls !== 'object') return tls;
    const paths = letsencryptCertPaths(tls.serverName);
    if (!paths) return tls;
    const list = Array.isArray(tls.certificates) && tls.certificates.length
      ? tls.certificates.map(c => ({ ...c }))
      : [{ certificateFile: '', keyFile: '', usage: 'encipherment' }];
    if (certSourceMode(list[0]) === 'content') return tls;
    if (!isLetsencryptCertPair(list[0])) return tls;
    list[0].certificateFile = paths.certificateFile;
    list[0].keyFile = paths.keyFile;
    tls.certificates = list;
    return tls;
  }
  function fillLetsencryptCertInputsFromSni() {
    const paths = letsencryptCertPaths(val('rwPeMTlsSni'));
    const certInp = document.querySelector('#rwPeMCerts [data-cert-certfile="0"]');
    const keyInp = document.querySelector('#rwPeMCerts [data-cert-keyfile="0"]');
    if (!paths || !certInp || !keyInp) return;
    if (!isLetsencryptCertPair({ certificateFile: certInp.value, keyFile: keyInp.value })) return;
    certInp.value = paths.certificateFile;
    keyInp.value = paths.keyFile;
  }

  function tlsFormHtml(tls, formOpts = {}) {
    const s = tls.settings || {};
    const alpnDefault = formOpts.hysteria ? ['h3'] : ['h2', 'http/1.1'];
    const alpn = (tls.alpn && tls.alpn.length) ? tls.alpn : alpnDefault;
    const seeded = applyLetsencryptCerts({
      serverName: tls.serverName,
      certificates: (tls.certificates && tls.certificates.length)
        ? tls.certificates.map(c => ({ ...c }))
        : [{ certificateFile: '', keyFile: '', usage: 'encipherment' }],
    });
    const certs = seeded.certificates;
    const peer = tls.REDACTED_SECRET_VALUE || [];
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="lock" class="w-3.5 h-3.5"></i> TLS</div>
        <div class="rw-pe-field"><label>SNI (serverName)</label>
          <input id="rwPeMTlsSni" value="${esc(tls.serverName || '')}" placeholder="vpn.example.com" autocomplete="off">
          <p class="text-[11px] text-muted2 mb-0 mt-1">В режиме «Путь» по SNI подставляются Let's Encrypt: <code>/etc/letsencrypt/live/домен/fullchain.pem</code> и <code>privkey.pem</code>. Свои пути и режим «Содержимое» не перезаписываются.</p>
        </div>
        <div class="rw-pe-field"><label>Cipher Suites</label><select id="rwPeMTlsCipher">${opts(TLS_CIPHERS, tls.cipherSuites || '', 'Авто')}</select></div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Min версия</label><select id="rwPeMTlsMin">${opts(TLS_VERSIONS, tls.minVersion || '1.2')}</select></div>
          <div class="rw-pe-field"><label>Max версия</label><select id="rwPeMTlsMax">${opts(TLS_VERSIONS, tls.maxVersion || '1.3')}</select></div>
        </div>
        <div class="rw-pe-field"><label>uTLS (fingerprint)</label><select id="rwPeMTlsFp">${opts(UTLS_FP, s.fingerprint || 'firefox', 'None')}</select></div>
        <div class="rw-pe-field"><label>ALPN</label>
          ${chipRow(formOpts.hysteria ? ['h3'] : ALPN_OPTS, alpn, 'data-alpn', 'rwPeMTlsAlpn')}
        </div>
        <div class="rw-pe-switch-stack my-2">
          ${twSwitchRow('rwPeMTlsReject', !!tls.rejectUnknownSni, 'Reject Unknown SNI')}
          ${twSwitchRow('rwPeMTlsDisableRoot', !!tls.disableSystemRoot, 'Disable System Root')}
          ${twSwitchRow('rwPeMTlsResume', !!tls.enableSessionResumption, 'Session Resumption')}
        </div>
        <div id="rwPeMCerts">${certs.map((c, i) => certBlockHtml(c, i, certs.length)).join('')}</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>ECH key (echServerKeys)</label><input id="rwPeMTlsEchKeys" value="${esc(tls.echServerKeys || '')}"></div>
          <div class="rw-pe-field"><label>ECH config (echConfigList)</label><input id="rwPeMTlsEchConfig" value="${esc(s.echConfigList || '')}"></div>
        </div>
        <div class="rw-pe-field"><label>SHA-256 сертификата пира (через строку)</label><textarea id="rwPeMTlsPeerSha" rows="2">${esc(arrToLines(peer))}</textarea></div>
      </div>`;
  }

  function realityFormHtml(rs) {
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="shield" class="w-3.5 h-3.5"></i> Reality</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>uTLS (fingerprint)</label><select id="rwPeMRealityFp">${opts(UTLS_FP, rs.fingerprint || 'firefox')}</select></div>
          <div class="rw-pe-field"><label>Xver</label><input type="number" id="rwPeMReXver" value="${esc(rs.xver != null ? rs.xver : 0)}"></div>
        </div>
        <div class="rw-pe-field"><label>target (dest)
          <button type="button" class="rw-pe-mini-btn" id="rwPeMReRandTarget"><i data-lucide="dices" class="w-3 h-3"></i></button></label>
          <input id="rwPeMRealityTarget" list="rwPeRealityTargets" value="${esc(rs.target || '')}" placeholder="www.microsoft.com:443">
          <datalist id="rwPeRealityTargets">${REALITY_TARGETS.map(h => `<option value="${esc(h)}:443"></option>`).join('')}</datalist></div>
        <div class="rw-pe-field"><label>serverNames / SNI (по строке)</label><textarea id="rwPeMRealitySni" rows="2">${esc(arrToLines(rs.serverNames))}</textarea></div>
        <div class="rw-pe-field"><label>shortIds (по строке)
          <button type="button" class="rw-pe-mini-btn" id="rwPeMGenShortIds"><i data-lucide="dices" class="w-3 h-3"></i></button></label>
          <textarea id="rwPeMRealityShort" rows="3">${esc(arrToLines(rs.shortIds))}</textarea></div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>privateKey</label><textarea id="rwPeMRealityPrivate" rows="2">${esc(rs.privateKey || '')}</textarea></div>
          <div class="rw-pe-field"><label>password (публичный ключ, для клиента)</label><textarea id="rwPeMRealityPublic" rows="2">${esc(rs.password || rs.publicKey || '')}</textarea></div>
        </div>
        <div class="rw-pe-field" style="align-items:flex-start;"><label>&nbsp;</label>
          <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" id="rwPeMGenRealityKeys"><i data-lucide="key-round" class="w-3.5 h-3.5"></i> Сгенерировать пару ключей</button></div>
        <div class="rw-pe-field"><label>spiderX</label><input id="rwPeMReSpiderX" value="${esc(rs.spiderX || '/')}"></div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Max Time Diff (мс)</label><input type="number" id="rwPeMReMaxDiff" value="${esc(rs.maxTimediff != null ? rs.maxTimediff : 0)}"></div>
          <div class="rw-pe-field"><label>Show</label>${twSwitch('rwPeMReShow', !!rs.show)}</div>
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Min Client Ver</label><input id="rwPeMReMinVer" value="${esc(rs.minClientVer || '0.0.0')}" placeholder="0.0.0"></div>
          <div class="rw-pe-field"><label>Max Client Ver</label><input id="rwPeMReMaxVer" value="${esc(rs.maxClientVer || '')}"></div>
        </div>
        <div class="rw-pe-field"><label>mldsa65Seed (сервер, PQ)</label>
          <textarea id="rwPeMReMldsaSeed" rows="2" class="font-mono text-[11px]">${esc(rs.mldsa65Seed || '')}</textarea></div>
        <div class="rw-pe-field"><label>mldsa65Verify (клиент, PQ)</label>
          <textarea id="rwPeMReMldsa" rows="2" class="font-mono text-[11px]" placeholder="verify-ключ">${esc(rs.mldsa65Verify || '')}</textarea></div>
        <div class="rw-pe-field" style="align-items:flex-start;"><label>&nbsp;</label>
          <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" id="rwPeMGenMldsaBtn"><i data-lucide="shield" class="w-3.5 h-3.5"></i> Сгенерировать ML-DSA-65</button></div>
      </div>`;
  }

  function collectCerts(prevCerts = []) {
    const blocks = document.querySelectorAll('#rwPeMCerts [data-cert]');
    const out = [];
    blocks.forEach(b => {
      const i = b.getAttribute('data-cert');
      const prev = prevCerts[Number(i)] || {};
      const usage = document.querySelector(`[data-cert-usage="${i}"]`)?.value || 'encipherment';
      const mode = b.getAttribute('data-cert-mode') === 'content' ? 'content' : 'path';
      const cert = {
        ...prev,
        usage,
        ocspStapling: parseInt(document.querySelector(`[data-cert-ocsp="${i}"]`)?.value, 10) || 0,
        oneTimeLoading: !!document.querySelector(`[data-cert-otl="${i}"]`)?.checked,
        mode,
      };
      const certFileEl = document.querySelector(`[data-cert-certfile="${i}"]`);
      const keyFileEl = document.querySelector(`[data-cert-keyfile="${i}"]`);
      const certPemEl = document.querySelector(`[data-cert-pem="${i}"]`);
      const keyPemEl = document.querySelector(`[data-cert-keypem="${i}"]`);
      if (certFileEl) cert.certificateFile = certFileEl.value.trim();
      if (keyFileEl) cert.keyFile = keyFileEl.value.trim();
      if (certPemEl) cert.certificate = pemLines(certPemEl.value);
      if (keyPemEl) cert.key = pemLines(keyPemEl.value);
      if (usage === 'issue') cert.buildChain = !!document.querySelector(`[data-cert-build="${i}"]`)?.checked;
      else delete cert.buildChain;
      out.push(cert);
    });
    return out;
  }

  /* Ключ пишем только со значением: пустые строки и нули вида
     minClientVer: "" или xver: 0 замусоривают конфиг и в панели их нет.
     prev — прежний объект: поля, которых нет в форме, обязаны выжить. */

  function collectTls(prev = {}) {
    const alpn = [];
    document.querySelectorAll('#rwPeMTlsAlpn [data-alpn]').forEach(cb => { if (cb.checked) alpn.push(cb.getAttribute('data-alpn')); });
    const out = {
      ...prev,
      serverName: (val('rwPeMTlsSni') || '').trim(),
      minVersion: val('rwPeMTlsMin') || '1.2',
      maxVersion: val('rwPeMTlsMax') || '1.3',
      alpn,
      certificates: collectCerts(prev.certificates),
    };
    setOrDrop(out, 'cipherSuites', val('rwPeMTlsCipher') || '');
    setOrDrop(out, 'rejectUnknownSni', !!checked('rwPeMTlsReject'));
    setOrDrop(out, 'disableSystemRoot', !!checked('rwPeMTlsDisableRoot'));
    setOrDrop(out, 'enableSessionResumption', !!checked('rwPeMTlsResume'));
    setOrDrop(out, 'echServerKeys', (val('rwPeMTlsEchKeys') || '').trim());
    const peerSha = linesToArr(val('rwPeMTlsPeerSha'));
    if (peerSha.length) out.REDACTED_SECRET_VALUE = peerSha;
    else delete out.REDACTED_SECRET_VALUE;
    const settings = { ...(prev.settings || {}) };
    setOrDrop(settings, 'fingerprint', val('rwPeMTlsFp') || '');
    setOrDrop(settings, 'echConfigList', (val('rwPeMTlsEchConfig') || '').trim());
    if (Object.keys(settings).length) out.settings = settings; else delete out.settings;
    applyLetsencryptCerts(out);
    return out;
  }

  function collectReality(prev = {}) {
    const out = {
      ...prev,
      target: (val('rwPeMRealityTarget') || '').trim(),
      serverNames: linesToArr(val('rwPeMRealitySni')),
      privateKey: (val('rwPeMRealityPrivate') || '').trim(),
      shortIds: linesToArr(val('rwPeMRealityShort')),
      fingerprint: val('rwPeMRealityFp') || 'firefox',
    };
    delete out.publicKey;
    setOrDrop(out, 'password', (val('rwPeMRealityPublic') || '').trim());
    setOrDrop(out, 'show', !!checked('rwPeMReShow'));
    setOrDrop(out, 'xver', parseInt(val('rwPeMReXver'), 10) || 0);
    const spiderX = (val('rwPeMReSpiderX') || '').trim();
    setOrDrop(out, 'spiderX', spiderX === '/' ? '' : spiderX);
    setOrDrop(out, 'maxTimediff', parseInt(val('rwPeMReMaxDiff'), 10) || 0);
    setOrDrop(out, 'minClientVer', (val('rwPeMReMinVer') || '').trim());
    setOrDrop(out, 'maxClientVer', (val('rwPeMReMaxVer') || '').trim());
    setOrDrop(out, 'mldsa65Seed', (val('rwPeMReMldsaSeed') || '').trim());
    setOrDrop(out, 'mldsa65Verify', (val('rwPeMReMldsa') || '').trim());
    return out;
  }

  function cleanTls(tls, opts = {}) {
    const defaultAlpn = opts.hysteria ? ['h3'] : ['h2', 'http/1.1'];
    const out = {
      ...tls,
      serverName: tls.serverName || '',
      minVersion: tls.minVersion || '1.2',
      maxVersion: tls.maxVersion || '1.3',
      alpn: (tls.alpn && tls.alpn.length) ? tls.alpn : defaultAlpn,
      certificates: (tls.certificates || []).map(c => {
        const mode = certSourceMode(c);
        const base = { ...c, usage: c.usage || 'encipherment', ocspStapling: c.ocspStapling || 0, oneTimeLoading: !!c.oneTimeLoading };
        delete base.mode;
        if (c.usage === 'issue') base.buildChain = !!c.buildChain;
        if (mode === 'content') {
          delete base.certificateFile;
          delete base.keyFile;
          const cert = pemLines(c.certificate);
          const key = pemLines(c.key);
          if (cert.length) base.certificate = cert; else delete base.certificate;
          if (key.length) base.key = key; else delete base.key;
        } else {
          delete base.certificate;
          delete base.key;
          base.certificateFile = c.certificateFile || '';
          base.keyFile = c.keyFile || '';
        }
        return base;
      }).filter(c => c.certificateFile || c.keyFile || (c.certificate && c.certificate.length) || (c.key && c.key.length) || c.usage === 'issue'),
    };
    if (!out.certificates.length) delete out.certificates;
    if (tls.cipherSuites) out.cipherSuites = tls.cipherSuites;
    if (tls.rejectUnknownSni) out.rejectUnknownSni = true;
    if (tls.disableSystemRoot) out.disableSystemRoot = true;
    if (tls.enableSessionResumption) out.enableSessionResumption = true;
    if (tls.echServerKeys) out.echServerKeys = tls.echServerKeys;
    if (tls.REDACTED_SECRET_VALUE?.length) out.REDACTED_SECRET_VALUE = tls.REDACTED_SECRET_VALUE;
    const fp = tls.settings?.fingerprint, ech = tls.settings?.echConfigList;
    if (fp || ech) {
      out.settings = { ...(tls.settings || {}) };
      if (fp) out.settings.fingerprint = fp;
      if (ech) out.settings.echConfigList = ech;
    }
    return out;
  }

  function cleanReality(rs) {
    const out = {
      ...rs,
      target: rs.target || '',
      serverNames: rs.serverNames || [],
      shortIds: (rs.shortIds && rs.shortIds.length) ? rs.shortIds : [''],
      privateKey: rs.privateKey || '',
      fingerprint: rs.fingerprint || 'firefox',
    };
    const pass = rs.password || rs.publicKey;
    delete out.publicKey;
    if (pass) out.password = pass; else delete out.password;
    if (rs.show) out.show = true; else delete out.show;
    if (rs.xver) out.xver = rs.xver;
    if (rs.spiderX && rs.spiderX !== '/') out.spiderX = rs.spiderX;
    if (rs.maxTimediff) out.maxTimediff = rs.maxTimediff;
    if (rs.minClientVer) out.minClientVer = rs.minClientVer;
    if (rs.maxClientVer) out.maxClientVer = rs.maxClientVer;
    if (rs.mldsa65Seed) out.mldsa65Seed = rs.mldsa65Seed;
    if (rs.mldsa65Verify) out.mldsa65Verify = rs.mldsa65Verify;
    return out;
  }

  function inboundSupportsFallbacks(d) {
    const p = normalizeProtocol(d.protocol);
    if (p !== 'vless' && p !== 'trojan') return false;
    return canonicalNetwork(d.streamSettings?.network, p) === 'tcp';
  }
  function fallbackRowHtml(fb, i, total) {
    const dest = fb.dest == null ? '' : String(fb.dest);
    const xver = fb.xver === 1 || fb.xver === 2 ? String(fb.xver) : '0';
    return `
      <div class="rw-pe-subcard" data-fb="${i}">
        <div class="flex items-center justify-between gap-2 mb-2">
          <span class="text-[11.5px] font-semibold text-muted2">Fallback ${i + 1}</span>
          <div class="flex gap-1">
            <button type="button" class="rw-pe-icon-btn" data-fb-add title="Добавить"><i data-lucide="plus" class="w-3.5 h-3.5"></i></button>
            ${total > 1 ? `<button type="button" class="rw-pe-icon-btn is-danger" data-fb-del="${i}" title="Удалить"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>` : ''}
          </div>
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>SNI (name)</label><input data-fb-name="${i}" value="${esc(fb.name || '')}" placeholder="cdn.example.com"></div>
          <div class="rw-pe-field"><label>ALPN</label><input data-fb-alpn="${i}" value="${esc(fb.alpn || '')}" placeholder="http/1.1"></div>
          <div class="rw-pe-field rw-pe-field-full"><label>Path</label><input data-fb-path="${i}" value="${esc(fb.path || '')}" placeholder="/ws"></div>
          <div class="rw-pe-field rw-pe-field-full"><label>Dest *</label><input data-fb-dest="${i}" value="${esc(dest)}" placeholder="80, REDACTED_CONFIG_VALUE:8080, /path/to.sock"></div>
          <div class="rw-pe-field"><label>PROXY protocol (xver)</label>
            <select data-fb-xver="${i}">
              <option value="0"${xver === '0' ? ' selected' : ''}>Off (0)</option>
              <option value="1"${xver === '1' ? ' selected' : ''}>v1</option>
              <option value="2"${xver === '2' ? ' selected' : ''}>v2</option>
            </select></div>
        </div>
      </div>`;
  }
  function fallbacksBlockHtml(d) {
    if (!inboundSupportsFallbacks(d)) return '';
    const rows = Array.isArray(d.settings?.fallbacks) && d.settings.fallbacks.length ? d.settings.fallbacks : [{}];
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="split" class="w-3.5 h-3.5"></i> Fallbacks
          <button type="button" class="rw-pe-mini-btn" data-fb-add title="Добавить правило"><i data-lucide="plus" class="w-3 h-3"></i></button></div>
        <p class="text-[11px] text-muted2 mb-2">Только VLESS/Trojan + TCP. Строки без dest не сохраняются. SNI/ALPN имеют смысл при TLS.</p>
        <div id="rwPeMFallbacks">${rows.map((fb, i) => fallbackRowHtml(fb, i, rows.length)).join('')}</div>
      </div>`;
  }
  function collectFallbacks() {
    const blocks = document.querySelectorAll('#rwPeMFallbacks [data-fb]');
    if (!blocks.length) return undefined;
    const out = [];
    blocks.forEach(b => {
      const i = b.getAttribute('data-fb');
      const destRaw = (document.querySelector(`[data-fb-dest="${i}"]`)?.value || '').trim();
      if (!destRaw) return;
      const dest = /^\d+$/.test(destRaw) ? Number(destRaw) : destRaw;
      const row = { dest };
      const name = (document.querySelector(`[data-fb-name="${i}"]`)?.value || '').trim();
      const alpn = (document.querySelector(`[data-fb-alpn="${i}"]`)?.value || '').trim();
      const path = (document.querySelector(`[data-fb-path="${i}"]`)?.value || '').trim();
      const xver = parseInt(document.querySelector(`[data-fb-xver="${i}"]`)?.value, 10) || 0;
      if (name) row.name = name;
      if (alpn) row.alpn = alpn;
      if (path && path.startsWith('/')) row.path = path;
      if (xver === 1 || xver === 2) row.xver = xver;
      out.push(row);
    });
    return out.length ? out : undefined;
  }
  function trustedXffList(d) {
    const raw = d?.streamSettings?.sockopt?.trustedXForwardedFor;
    if (!Array.isArray(raw)) return [];
    return raw.map(x => String(x || '').trim()).filter(Boolean);
  }
  function collectTrustedXff() {
    const seen = new Set();
    const out = [];
    document.querySelectorAll('#rwPeMXffChips [data-xff-header]').forEach(cb => {
      if (!cb.checked) return;
      const h = (cb.getAttribute('data-xff-header') || '').trim();
      if (h && !seen.has(h)) { seen.add(h); out.push(h); }
    });
    for (const h of linesToArr(val('rwPeMXffExtra'))) {
      if (!seen.has(h)) { seen.add(h); out.push(h); }
    }
    return out;
  }
  /* ── JSON-поля внутри модалки ──
     Неразобранный текст держим в modalCtx.jsonStash: перерисовка формы
     (смена протокола, транспорта) не должна стирать набранное. */
  function modalJsonText(id, value) {
    const stash = modalCtx?.jsonStash?.[id];
    if (stash !== undefined) return stash;
    if (value === undefined || value === null) return '';
    if (Core.isObj(value) && !Object.keys(value).length) return '';
    if (Array.isArray(value) && !value.length) return '';
    return JSON.stringify(value, null, 2);
  }
  function jsonTextareaHtml(id, value, rows) {
    return `<textarea id="${id}" rows="${rows || 4}" class="rw-pe-json-field" spellcheck="false" placeholder="${esc(jsonPlaceholder(id))}">${esc(modalJsonText(id, value))}</textarea>`;
  }
  function jsonFieldHtml(id, label, value, hint, rows) {
    return `<div class="rw-pe-field">
      <label class="rw-pe-label-row"><span>${label}</span>${JSON_SAMPLES[id] !== undefined ? sampleBtnHtml(id) : ''}</label>
      ${jsonTextareaHtml(id, value, rows)}
      ${hint ? `<p class="text-[11px] text-muted2 mb-0 mt-1">${hint}</p>` : ''}
    </div>`;
  }
  // { present:false } — поля нет на форме; { invalid:true } — ошибка записана в modalCtx.jsonErrors
  function readModalJson(id, label, kind) {
    const el = document.getElementById(id);
    if (!el) return { present: false };
    const stash = modalCtx ? (modalCtx.jsonStash = modalCtx.jsonStash || {}) : {};
    const raw = el.value.trim();
    if (!raw) { delete stash[id]; return { present: true, value: undefined }; }
    try {
      const v = JSON.parse(raw);
      if (kind === 'object' && !Core.isObj(v)) throw new Error('нужен объект { … }');
      if (kind === 'array' && !Array.isArray(v)) throw new Error('нужен массив [ … ]');
      delete stash[id];
      return { present: true, value: v };
    } catch (e) {
      stash[id] = el.value;
      if (modalCtx) (modalCtx.jsonErrors = modalCtx.jsonErrors || []).push(`${label}: ${e.message}`);
      return { present: true, invalid: true };
    }
  }
  function omitKeys(obj, keys) {
    const o = { ...(obj || {}) };
    keys.forEach(k => delete o[k]);
    return o;
  }
  // Прочие ключи sockopt из JSON-поля; ключи с собственными контролами не трогаем.
  function applySockoptRest(ss, formKeys, id) {
    const r = readModalJson(id, 'sockopt', 'object');
    if (!r.present || r.invalid) return;
    const next = { ...(r.value || {}) };
    for (const k of formKeys) {
      delete next[k];
      if (ss.sockopt && k in ss.sockopt) next[k] = ss.sockopt[k];
    }
    if (Object.keys(next).length) ss.sockopt = next; else delete ss.sockopt;
  }
  function sockoptRestFieldHtml(id, sockopt, formKeys) {
    return `<div class="mt-3">${jsonFieldHtml(id, 'Прочие параметры sockopt (JSON)', omitKeys(sockopt, formKeys),
      'tcpFastOpen, tcpKeepAliveIdle / Interval, tcpCongestion, tcpMptcp, mark, interface, V6Only, happyEyeballs, customSockopt и др.')}</div>`;
  }
  const FINALMASK_HINT = 'Маскировка пакетов: <code>tcp</code> (fragment, sudoku, header-custom), <code>udp</code> (salamander, noise, header-dns, xdns…), <code>quicParams</code>. Пусто — поле не пишется.';
  // inCard=false — поле внутри уже существующей карточки (Stream аутбаунда)
  function finalmaskBlockHtml(ss, inCard = true) {
    const field = jsonFieldHtml('rwPeMFinalmask', inCard ? 'JSON' : 'finalmask (JSON)', ss.finalmask, FINALMASK_HINT, 5);
    if (!inCard) return `<div class="mt-3">${field}</div>`;
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="layers" class="w-3.5 h-3.5"></i> finalmask</div>
        ${field}
      </div>`;
  }
  function collectFinalmask(ss) {
    const r = readModalJson('rwPeMFinalmask', 'finalmask', 'object');
    if (!r.present || r.invalid) return;
    if (r.value && Object.keys(r.value).length) ss.finalmask = r.value; else delete ss.finalmask;
  }

  function sockoptBlockHtml(d) {
    const sockopt = d.streamSettings?.sockopt;
    if (normalizeProtocol(d.protocol) === 'hysteria') {
      return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="cable" class="w-3.5 h-3.5"></i> Сокет</div>
        ${sockoptRestFieldHtml('rwPeMSockoptRest', sockopt, [])}
      </div>`;
    }
    const on = !!sockopt?.acceptProxyProtocol;
    const xff = trustedXffList(d);
    const extras = xff.filter(h => !TRUSTED_XFF_PRESETS.includes(h));
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="cable" class="w-3.5 h-3.5"></i> Сокет</div>
        ${twSwitchRow('rwPeMProxyProto', on, 'Proxy Protocol (acceptProxyProtocol)')}
        <p class="text-[11px] text-muted2 mb-0 mt-1">Принимать PROXY protocol на входе (за HAProxy / Nginx stream).</p>
        <div class="rw-pe-field mt-3">
          <label>trustedXForwardedFor</label>
          ${chipRow(TRUSTED_XFF_PRESETS, xff, 'data-xff-header', 'rwPeMXffChips')}
          <textarea id="rwPeMXffExtra" class="mt-2" placeholder="Свой заголовок, по одному в строке">${esc(extras.join('\n'))}</textarea>
          <p class="text-[11px] text-muted2 mb-0 mt-1">Заголовки, из которых Xray берёт реальный IP за Cloudflare / Nginx: например, CF-Connecting-IP или X-Real-IP.</p>
        </div>
        ${sockoptRestFieldHtml('rwPeMSockoptRest', sockopt, INBOUND_SOCKOPT_FORM_KEYS)}
      </div>`;
  }

  function inboundFormHtml(d) {
    coerceInboundCombo(d);
    const ss = d.streamSettings || {};
    const isHy = normalizeProtocol(d.protocol) === 'hysteria';
    const net = isHy ? 'hysteria' : canonicalNetwork(ss.network, d.protocol);
    const secChoices = inboundSecurityChoices(d.protocol, net);
    const sec = secChoices.includes(ss.security) ? ss.security : (isHy ? 'tls' : 'none');
    const rs = ss.realitySettings || {};
    const tls = ss.tlsSettings || {};
    const t = readTransport(ss, net);
    const sniffOn = !!(d.sniffing && d.sniffing.enabled);

    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="settings-2" class="w-3.5 h-3.5"></i> Основное</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>tag</label><input id="rwPeMTag" value="${esc(d.tag)}"></div>
          <div class="rw-pe-field"><label>port ${genBtn('rwPeMRandPort', 'Случайный порт 10000–65535')}</label>
            <input id="rwPeMPort" type="number" value="${esc(d.port)}"></div>
          <div class="rw-pe-field"><label>listen</label><input id="rwPeMListen" value="${esc(d.listen || '0.0.0.0')}"></div>
          <div class="rw-pe-field"><label>protocol</label>
            <select id="rwPeMProtocol">${protocolOptionsHtml(d.protocol, INBOUND_PROTOCOLS)}</select></div>
        </div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="sliders-horizontal" class="w-3.5 h-3.5"></i> Протокол <span class="rw-pe-card-tag">${esc(normalizeProtocol(d.protocol))}</span></div>
        ${inboundProtocolBlock(d)}
      </div>
      ${isHy ? `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="radio" class="w-3.5 h-3.5"></i> Транспорт</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>network</label><input value="hysteria" disabled></div>
          <div class="rw-pe-field"><label>security</label>
            <select id="rwPeMSecurity"><option value="tls" selected>tls</option></select></div>
        </div>
      </div>
      ${hysteriaInboundQuicBlock(ss.finalmask || {})}
      ${tlsFormHtml(tls, { hysteria: true })}` : `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="radio" class="w-3.5 h-3.5"></i> Транспорт</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>network</label>
            <select id="rwPeMNetwork">${NETWORKS.map(n => `<option value="${n.value}"${net === n.value ? ' selected' : ''}>${n.label}</option>`).join('')}</select></div>
          <div class="rw-pe-field"><label>security</label>
            <select id="rwPeMSecurity">${secChoices.map(x => `<option value="${x}"${sec === x ? ' selected' : ''}>${x}</option>`).join('')}</select></div>
        </div>
        ${inboundTransportBlock(net, t)}
      </div>
      ${sec === 'tls' ? tlsFormHtml(tls) : ''}
      ${sec === 'reality' ? realityFormHtml(rs) : ''}
      ${finalmaskBlockHtml(ss)}`}
      ${sockoptBlockHtml(d)}
      ${fallbacksBlockHtml(d)}
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="search" class="w-3.5 h-3.5"></i> Sniffing</div>
        ${twSwitchRow('rwPeMSniffEnabled', sniffOn, 'enabled')}
        ${sniffOn ? `
        <div class="rw-pe-field mt-2"><label>destOverride</label>
          ${chipRow(SNIFF_DEST_OPTS, d.sniffing?.destOverride || DEFAULT_SNIFF_DEST, 'data-sniff-dest', 'rwPeMSniffDest')}</div>
        <div class="rw-pe-switch-stack mt-2">
          ${twSwitchRow('rwPeMSniffMeta', !!d.sniffing?.metadataOnly, 'metadataOnly — только метаданные, без чтения трафика')}
          ${twSwitchRow('rwPeMSniffRoute', !!d.sniffing?.routeOnly, 'routeOnly — домен только для маршрутизации, соединение по IP')}
        </div>
        <div class="rw-pe-field mt-2"><label>domainsExcluded (по строке)</label>
          <textarea id="rwPeMSniffExcl" rows="2" placeholder="courier.push.apple.com&#10;domain:example.com">${esc(arrToLines(d.sniffing?.domainsExcluded))}</textarea>
          <p class="text-[11px] text-muted2 mb-0 mt-1">Домены, для которых подмена назначения не делается.</p></div>` : '<p class="text-[11px] text-muted2 mb-0 mt-1">Выкл — поле <code>sniffing</code> не пишется в JSON.</p>'}
      </div>
    `;
  }

  function collectInbound(d) {
    modalCtx && (modalCtx.jsonErrors = []);
    if (val('rwPeMTag') !== undefined) d.tag = val('rwPeMTag').trim();
    if (val('rwPeMPort') !== undefined) d.port = parseInt(val('rwPeMPort'), 10) || d.port || 443;
    if (val('rwPeMListen') !== undefined) d.listen = val('rwPeMListen').trim() || '0.0.0.0';
    if (val('rwPeMProtocol') !== undefined) d.protocol = val('rwPeMProtocol');
    d.settings = d.settings || {};

    if (d.protocol === 'vless') {
      if (val('rwPeMDecryption') !== undefined) d.settings.decryption = val('rwPeMDecryption').trim() || 'none';
      if (val('rwPeMEncryption') !== undefined) {
        const enc = val('rwPeMEncryption').trim();
        if (enc && enc !== 'none') d.settings.encryption = enc; else delete d.settings.encryption;
      }
    } else if (d.protocol === 'shadowsocks') {
      if (val('rwPeMSSMethod') !== undefined) d.settings.method = val('rwPeMSSMethod');
      if (!d.settings.method) d.settings.method = 'chacha20-ietf-poly1305';
      d.settings.clients = Array.isArray(d.settings.clients) ? d.settings.clients : [];
      if (val('rwPeMSSNetwork') !== undefined) d.settings.network = ssInboundNetwork(val('rwPeMSSNetwork'));
      else d.settings.network = ssInboundNetwork(d.settings.network);
      if (isSs2022InboundMethod(d.settings.method)) {
        if (val('rwPeMSSPassword') !== undefined) d.settings.password = val('rwPeMSSPassword');
      } else {
        delete d.settings.password;
      }
    } else if (normalizeProtocol(d.protocol) === 'hysteria') {
      d.protocol = 'hysteria';
      d.settings.version = 2;
      const obfsType = val('rwPeMHyObfsType');
      const obfsPass = (val('rwPeMHyObfsPass') || '').trim();
      const ss = d.streamSettings = d.streamSettings || {};
      ss.network = 'hysteria';
      ss.security = 'tls';
      ss.hysteriaSettings = { ...(ss.hysteriaSettings || {}), version: 2 };
      const idleRaw = (val('rwPeMHyIdle') || '').trim();
      if (idleRaw !== '' && Number.isFinite(Number(idleRaw))) ss.hysteriaSettings.udpIdleTimeout = Number(idleRaw);
      else delete ss.hysteriaSettings.udpIdleTimeout;
      const masq = collectHysteriaMasquerade();
      if (masq) ss.hysteriaSettings.masquerade = masq; else delete ss.hysteriaSettings.masquerade;
      if (document.getElementById('rwPeMTlsSni')) {
        ss.tlsSettings = collectTls(ss.tlsSettings || {});
        ss.tlsSettings.alpn = ['h3'];
      }
      ss.finalmask = ss.finalmask || {};
      applyQuicParamsFromForm(ss);
      if (obfsType) ss.finalmask.udp = [{ type: obfsType, settings: { password: obfsPass } }];
      else delete ss.finalmask.udp;
      if (!ss.finalmask.quicParams && !ss.finalmask.udp?.length && !ss.finalmask.tcp?.length) delete ss.finalmask;
      applySockoptRest(ss, [], 'rwPeMSockoptRest');
    }

    if (normalizeProtocol(d.protocol) !== 'hysteria') {
      const ss = d.streamSettings = d.streamSettings || {};
      if (val('rwPeMNetwork') !== undefined) ss.network = val('rwPeMNetwork');
      if (val('rwPeMSecurity') !== undefined) ss.security = val('rwPeMSecurity');
      coerceInboundCombo(d);
      const net = canonicalNetwork(ss.network, d.protocol);
      ss.network = net;
      for (const [n, key] of Object.entries(TRANSPORT_KEYS)) {
        if (n !== net) delete ss[key];
      }
      delete ss.rawSettings;
      delete ss.hysteriaSettings;
      collectFinalmask(ss);
      collectInboundTransport(ss, net);
      if (ss.security === 'reality' && document.getElementById('rwPeMRealityTarget')) {
        ss.realitySettings = collectReality(ss.realitySettings || {});
      } else if (ss.security === 'tls' && document.getElementById('rwPeMTlsSni')) {
        ss.tlsSettings = collectTls(ss.tlsSettings || {});
      }
      applySockoptRest(ss, INBOUND_SOCKOPT_FORM_KEYS, 'rwPeMSockoptRest');
      if (document.getElementById('rwPeMProxyProto') || document.getElementById('rwPeMXffChips')) {
        ss.sockopt = { ...(ss.sockopt || {}) };
        if (document.getElementById('rwPeMProxyProto')) {
          if (checked('rwPeMProxyProto')) ss.sockopt.acceptProxyProtocol = true;
          else delete ss.sockopt.acceptProxyProtocol;
        }
        const xff = collectTrustedXff();
        if (xff.length) ss.sockopt.trustedXForwardedFor = xff;
        else delete ss.sockopt.trustedXForwardedFor;
        if (!Object.keys(ss.sockopt).length) delete ss.sockopt;
      }
      if (inboundSupportsFallbacks(d)) {
        const fb = collectFallbacks();
        if (fb) d.settings.fallbacks = fb; else delete d.settings.fallbacks;
      } else {
        delete d.settings.fallbacks;
      }
      delete d.fallbacks;
    }

    if (document.getElementById('rwPeMSniffEnabled')) {
      if (checked('rwPeMSniffEnabled')) {
        const dest = [];
        document.querySelectorAll('#rwPeMSniffDest [data-sniff-dest]').forEach(cb => { if (cb.checked) dest.push(cb.getAttribute('data-sniff-dest')); });
        d.sniffing = {
          ...(d.sniffing || {}),
          enabled: true,
          destOverride: dest.length ? dest : DEFAULT_SNIFF_DEST.slice(),
        };
        if (checked('rwPeMSniffMeta')) d.sniffing.metadataOnly = true; else delete d.sniffing.metadataOnly;
        if (checked('rwPeMSniffRoute')) d.sniffing.routeOnly = true; else delete d.sniffing.routeOnly;
        if (val('rwPeMSniffExcl') !== undefined) {
          const excl = linesToArr(val('rwPeMSniffExcl'));
          if (excl.length) d.sniffing.domainsExcluded = excl; else delete d.sniffing.domainsExcluded;
        }
      } else {
        delete d.sniffing;
      }
    }
    return d;
  }

  /* ── outbound form ── */
  function outboundProtocolBlock(d) {
    const p = normalizeProtocol(d.protocol), s = d.settings || {};
    const ep = readOutboundEndpoint(d);
    const cred = readOutboundCredentials(d);
    if (p === 'freedom') return freedomSettingsHtml(s);
    if (p === 'blackhole') {
      const rt = s.response?.type === 'http' ? 'http' : 'none';
      return `<div class="rw-pe-field"><label>Ответ (response.type)</label>
        <select id="rwPeMBhResponse">
          <option value="none"${rt === 'none' ? ' selected' : ''}>none — молча закрыть</option>
          <option value="http"${rt === 'http' ? ' selected' : ''}>http — ответить 403</option>
        </select></div>`;
    }
    if (p === 'vless' || p === 'vmess') {
      return `<div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>address</label><input id="rwPeMAddr" value="${esc(ep.address)}"></div>
        <div class="rw-pe-field"><label>port</label><input id="rwPeMPort" type="number" value="${esc(ep.port || 443)}"></div>
        <div class="rw-pe-field"><label>uuid ${genBtn('rwPeMGenUuid', 'Сгенерировать UUID')}</label>
          <input id="rwPeMUser" value="${esc(cred.id)}" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"></div>
        ${p === 'vless' ? `<div class="rw-pe-field"><label>flow</label><input id="rwPeMFlow" value="${esc(cred.flow || '')}" placeholder="xtls-rprx-vision"></div>
        <div class="rw-pe-field rw-pe-field-full"><label>encryption</label>
          <input id="rwPeMOutEnc" class="font-mono text-[11px]" value="${esc(cred.encryption || 'none')}" placeholder="none"></div>` : ''}
      </div>`;
    }
    if (p === 'trojan' || p === 'hysteria') {
      return `<div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>address</label><input id="rwPeMAddr" value="${esc(ep.address)}"></div>
        <div class="rw-pe-field"><label>port</label><input id="rwPeMPort" type="number" value="${esc(ep.port || 443)}"></div>
        <div class="rw-pe-field"><label>${p === 'hysteria' ? 'auth (password)' : 'password'} ${genBtn('rwPeMGenPass', 'Сгенерировать пароль')}</label>
          <input id="rwPeMUser" value="${esc(cred.password)}"></div></div>`;
    }
    if (p === 'shadowsocks') {
      return `<div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>address</label><input id="rwPeMAddr" value="${esc(ep.address)}"></div>
        <div class="rw-pe-field"><label>port</label><input id="rwPeMPort" type="number" value="${esc(ep.port || 443)}"></div>
        <div class="rw-pe-field"><label>method</label><select id="rwPeMSSMethod">${SS_METHODS.map(m => `<option value="${m}"${cred.method === m ? ' selected' : ''}>${m}</option>`).join('')}</select></div>
        <div class="rw-pe-field"><label>password ${genBtn('rwPeMGenPass', 'Сгенерировать пароль')}</label>
          <input id="rwPeMUser" value="${esc(cred.password)}"></div></div>`;
    }
    if (p === 'socks' || p === 'http') {
      return `<div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>address</label><input id="rwPeMAddr" value="${esc(ep.address)}"></div>
        <div class="rw-pe-field"><label>port</label><input id="rwPeMPort" type="number" value="${esc(ep.port || (p === 'http' ? 8080 : 1080))}"></div>
        <div class="rw-pe-field"><label>user</label><input id="rwPeMUser" value="${esc(s.user || '')}"></div>
        <div class="rw-pe-field"><label>pass</label><input id="rwPeMPass" value="${esc(s.pass || '')}"></div></div>`;
    }
    if (p === 'wireguard') return wireguardOutboundBlock(s);
    return '';
  }
  function freedomSettingsHtml(s) {
    const ds = String(s.domainStrategy || '');
    const dsOpts = ['', ...FREEDOM_DOMAIN_STRATEGY];
    if (ds && !dsOpts.includes(ds)) dsOpts.push(ds);
    const pp = s.proxyProtocol === 1 || s.proxyProtocol === 2 ? String(s.proxyProtocol) : '0';
    const fr = s.fragment && typeof s.fragment === 'object' ? s.fragment : {};
    const frVal = k => (fr[k] == null ? '' : String(fr[k]));
    return `
      <div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>domainStrategy</label>
          <select id="rwPeMFrStrategy">${dsOpts.map(x => `<option value="${esc(x)}"${ds === x ? ' selected' : ''}>${esc(x || 'не задана (AsIs)')}</option>`).join('')}</select></div>
        <div class="rw-pe-field"><label>PROXY protocol</label>
          <select id="rwPeMFrProxyProto">
            <option value="0"${pp === '0' ? ' selected' : ''}>Выкл (0)</option>
            <option value="1"${pp === '1' ? ' selected' : ''}>v1</option>
            <option value="2"${pp === '2' ? ' selected' : ''}>v2</option>
          </select></div>
        <div class="rw-pe-field rw-pe-field-full"><label>redirect</label>
          <input id="rwPeMFrRedirect" value="${esc(s.redirect || '')}" placeholder="REDACTED_CONFIG_VALUE:3366"></div>
      </div>
      <div class="rw-pe-subcard mt-2">
        <div class="text-[11.5px] font-semibold text-muted2 mb-2">fragment (TCP)</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>packets</label><input id="rwPeMFrPackets" value="${esc(frVal('packets'))}" placeholder="tlshello или 1-3"></div>
          <div class="rw-pe-field"><label>length</label><input id="rwPeMFrLength" value="${esc(frVal('length'))}" placeholder="100-200"></div>
          <div class="rw-pe-field"><label>interval (мс)</label><input id="rwPeMFrInterval" value="${esc(frVal('interval'))}" placeholder="10-20"></div>
          <div class="rw-pe-field"><label>maxSplit</label><input id="rwPeMFrMaxSplit" value="${esc(frVal('maxSplit'))}" placeholder="—"></div>
        </div>
      </div>
      <div class="mt-2">${jsonFieldHtml('rwPeMFrNoises', 'noises (UDP, JSON-массив)', s.noises,
        'Шум перед UDP-пакетами. <code>type</code>: rand, str, base64, hex; <code>packet</code> — длина или содержимое; <code>delay</code> — пауза, мс.')}</div>
      <div class="mt-2">${jsonFieldHtml('rwPeMFrFinalRules', 'finalRules (JSON-массив)', s.finalRules,
        'Проверяются по порядку. Поля правила: <code>action</code> (allow / block), <code>network</code>, <code>port</code>, <code>ip</code>, <code>blockDelay</code>. Пример блокирует IPv6 и частные сети.', 6)}</div>`;
  }
  function collectFreedomSettings(d) {
    const s = { ...(d.settings || {}) };
    if (normalizeProtocol(d.protocol) === 'blackhole') {
      if (val('rwPeMBhResponse') !== undefined) {
        if (val('rwPeMBhResponse') === 'http') s.response = { ...(s.response || {}), type: 'http' };
        else delete s.response;
      }
      d.settings = s;
      return;
    }
    if (val('rwPeMFrStrategy') === undefined) return;
    setOrDrop(s, 'domainStrategy', val('rwPeMFrStrategy') || '');
    setOrDrop(s, 'redirect', (val('rwPeMFrRedirect') || '').trim());
    const pp = parseInt(val('rwPeMFrProxyProto'), 10);
    if (pp === 1 || pp === 2) s.proxyProtocol = pp; else delete s.proxyProtocol;
    const fr = { ...(s.fragment && typeof s.fragment === 'object' ? s.fragment : {}) };
    for (const [id, key] of [['rwPeMFrPackets', 'packets'], ['rwPeMFrLength', 'length'], ['rwPeMFrInterval', 'interval'], ['rwPeMFrMaxSplit', 'maxSplit']]) {
      const raw = (val(id) || '').trim();
      if (!raw) delete fr[key];
      else fr[key] = /^\d+$/.test(raw) && key !== 'packets' ? Number(raw) : raw;
    }
    if (Object.keys(fr).length) s.fragment = fr; else delete s.fragment;
    for (const [id, key] of [['rwPeMFrNoises', 'noises'], ['rwPeMFrFinalRules', 'finalRules']]) {
      const r = readModalJson(id, key, 'array');
      if (!r.present || r.invalid) continue;
      if (r.value && r.value.length) s[key] = r.value; else delete s[key];
    }
    d.settings = s;
  }
  function outboundSockoptBlockHtml(d) {
    const p = normalizeProtocol(d.protocol);
    if (p === 'blackhole') return '';
    const sockopt = d.streamSettings?.sockopt || {};
    const cur = String(sockopt.domainStrategy || '');
    const dsOpts = ['', ...SOCKOPT_DOMAIN_STRATEGY];
    if (cur && !dsOpts.includes(cur)) dsOpts.push(cur);
    const dialer = String(sockopt.dialerProxy || '');
    const tags = (config.outbounds || []).map(o => o?.tag).filter(t => t && t !== d.tag);
    if (dialer && !tags.includes(dialer)) tags.push(dialer);
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="cable" class="w-3.5 h-3.5"></i> Сокет (sockopt)</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>domainStrategy</label>
            <select id="rwPeMOutSockDomain">${dsOpts.map(x => `<option value="${esc(x)}"${cur === x ? ' selected' : ''}>${esc(x || 'не задана')}</option>`).join('')}</select></div>
          <div class="rw-pe-field"><label>dialerProxy (цепочка)</label>
            <select id="rwPeMOutSockDialer"><option value="">— напрямую —</option>${tags.map(t => `<option value="${esc(t)}"${dialer === t ? ' selected' : ''}>${esc(t)}</option>`).join('')}</select></div>
        </div>
        <p class="text-[11px] text-muted2 mt-1 mb-0">domainStrategy — как резолвить адрес этого аутбаунда (ForceIPv4 — только IPv4), не путать со стратегией маршрутизации. dialerProxy — выйти через другой аутбаунд.</p>
        ${sockoptRestFieldHtml('rwPeMOutSockoptRest', sockopt, OUTBOUND_SOCKOPT_FORM_KEYS)}
      </div>`;
  }
  function collectOutboundSockopt(d) {
    if (!document.getElementById('rwPeMOutSockDomain')) return;
    const ss = d.streamSettings = { ...(d.streamSettings || {}) };
    applySockoptRest(ss, OUTBOUND_SOCKOPT_FORM_KEYS, 'rwPeMOutSockoptRest');
    const sockopt = { ...(ss.sockopt || {}) };
    setOrDrop(sockopt, 'domainStrategy', (val('rwPeMOutSockDomain') || '').trim());
    setOrDrop(sockopt, 'dialerProxy', (val('rwPeMOutSockDialer') || '').trim());
    if (Object.keys(sockopt).length) ss.sockopt = sockopt; else delete ss.sockopt;
    if (!Object.keys(ss).length) delete d.streamSettings;
  }
  function wireguardPeerHtml(peer, i, total) {
    const p = peer || {};
    const allowed = Array.isArray(p.allowedIPs) ? p.allowedIPs.join('\n') : (p.allowedIPs || '0.0.0.0/0\n::/0');
    return `
      <div class="rw-pe-subcard" data-wg-peer="${i}">
        <div class="flex items-center justify-between gap-2 mb-2">
          <span class="text-[11.5px] font-semibold text-muted2">Peer ${i + 1}</span>
          ${total > 1 ? `<button type="button" class="rw-pe-icon-btn is-danger" data-wg-peer-del="${i}" title="Удалить"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>` : ''}
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field rw-pe-field-full"><label>publicKey</label><input data-wg-pk="${i}" class="font-mono text-[11px]" value="${esc(p.publicKey || '')}"></div>
          <div class="rw-pe-field"><label>endpoint</label><input data-wg-ep="${i}" value="${esc(p.endpoint || '')}" placeholder="engage.cloudflareclient.com:2408"></div>
          <div class="rw-pe-field"><label>keepAlive</label><input type="number" data-wg-ka="${i}" value="${esc(p.keepAlive || 0)}"></div>
          <div class="rw-pe-field rw-pe-field-full"><label>allowedIPs (по строке)</label>
            <textarea data-wg-aip="${i}" rows="2">${esc(allowed)}</textarea></div>
          <div class="rw-pe-field rw-pe-field-full"><label>preSharedKey</label>
            <input data-wg-psk="${i}" class="font-mono text-[11px]" value="${esc(p.preSharedKey || p.psk || '')}"></div>
        </div>
      </div>`;
  }
  function wireguardOutboundBlock(s) {
    const peers = Array.isArray(s.peers) && s.peers.length ? s.peers : [{ allowedIPs: ['0.0.0.0/0', '::/0'] }];
    const reserved = Array.isArray(s.reserved) ? s.reserved.join(', ') : (s.reserved || '');
    const address = Array.isArray(s.address) ? s.address.join('\n') : (s.address || '');
    return `
      <p class="text-[12px] text-muted2 mb-2">WireGuard / Cloudflare WARP. Кнопка <code>+ WARP</code> регистрирует устройство в Cloudflare и заполняет поля.</p>
      <div class="rw-pe-field"><label>secretKey</label>
        <textarea id="rwPeMWgSecret" rows="2" class="font-mono text-[11px]">${esc(s.secretKey || '')}</textarea></div>
      <div class="rw-pe-field"><label>address (локальные, по строке)</label>
        <textarea id="rwPeMWgAddress" rows="2" placeholder="172.16.0.2/32">${esc(address)}</textarea></div>
      <div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>MTU</label><input type="number" id="rwPeMWgMtu" value="${esc(s.mtu != null ? s.mtu : 1420)}"></div>
        <div class="rw-pe-field"><label>workers</label><input type="number" id="rwPeMWgWorkers" value="${esc(s.workers != null ? s.workers : 2)}"></div>
        <div class="rw-pe-field"><label>domainStrategy</label>
          <select id="rwPeMWgStrategy">${WG_DOMAIN_STRATEGY.map(x => `<option value="${x}"${(s.domainStrategy || 'ForceIP') === x ? ' selected' : ''}>${x}</option>`).join('')}</select></div>
        <div class="rw-pe-field"><label>reserved</label><input id="rwPeMWgReserved" value="${esc(reserved)}" placeholder="0, 0, 0"></div>
      </div>
      ${twSwitchRow('rwPeMWgNoTun', !!s.noKernelTun, 'noKernelTun')}
      <div class="mt-3" id="rwPeMWgPeers">${peers.map((p, i) => wireguardPeerHtml(p, i, peers.length)).join('')}</div>
      <button type="button" class="tw-btn tw-btn-secondary tw-btn-sm mt-2" id="rwPeMWgPeerAdd"><i data-lucide="plus" class="w-3.5 h-3.5"></i> Peer</button>`;
  }
  function collectWireguardSettings() {
    const peers = [];
    document.querySelectorAll('#rwPeMWgPeers [data-wg-peer]').forEach(b => {
      const i = b.getAttribute('data-wg-peer');
      const publicKey = (document.querySelector(`[data-wg-pk="${i}"]`)?.value || '').trim();
      const endpoint = (document.querySelector(`[data-wg-ep="${i}"]`)?.value || '').trim();
      if (!publicKey && !endpoint) return;
      const peer = { publicKey, endpoint };
      const allowed = linesToArr(document.querySelector(`[data-wg-aip="${i}"]`)?.value || '');
      if (allowed.length) peer.allowedIPs = allowed;
      const psk = (document.querySelector(`[data-wg-psk="${i}"]`)?.value || '').trim();
      if (psk) peer.preSharedKey = psk;
      const ka = parseInt(document.querySelector(`[data-wg-ka="${i}"]`)?.value, 10) || 0;
      if (ka > 0) peer.keepAlive = ka;
      peers.push(peer);
    });
    return {
      secretKey: (val('rwPeMWgSecret') || '').trim(),
      address: linesToArr(val('rwPeMWgAddress')),
      mtu: parseInt(val('rwPeMWgMtu'), 10) || 1420,
      workers: parseInt(val('rwPeMWgWorkers'), 10) || 2,
      domainStrategy: val('rwPeMWgStrategy') || 'ForceIP',
      reserved: parseReserved(val('rwPeMWgReserved')),
      noKernelTun: !!checked('rwPeMWgNoTun'),
      peers,
    };
  }
  function outboundTransportBlock(net, t) {
    if (net === 'ws') return `<div class="rw-pe-field-grid">
      <div class="rw-pe-field"><label>host</label><input id="rwPeMOutTrHost" value="${esc(t.host || '')}"></div>
      <div class="rw-pe-field"><label>path</label><input id="rwPeMOutTrPath" value="${esc(t.path || '/')}"></div></div>`;
    if (net === 'xhttp') return `<div class="rw-pe-field-grid">
      <div class="rw-pe-field"><label>host</label><input id="rwPeMOutTrHost" value="${esc(t.host || '')}"></div>
      <div class="rw-pe-field"><label>path</label><input id="rwPeMOutTrPath" value="${esc(t.path || '/')}"></div>
      <div class="rw-pe-field"><label>mode</label><select id="rwPeMOutTrMode">${['auto', 'packet-up', 'stream-up', 'stream-one'].map(m => `<option value="${m}"${(t.mode || 'auto') === m ? ' selected' : ''}>${m}</option>`).join('')}</select></div></div>`;
    if (net === 'grpc') return `<div class="rw-pe-field-grid">
      <div class="rw-pe-field"><label>serviceName</label><input id="rwPeMOutTrSvc" value="${esc(t.serviceName || '')}"></div>
      <div class="rw-pe-field"><label>authority</label><input id="rwPeMOutTrAuth" value="${esc(t.authority || '')}"></div>
      <div class="rw-pe-field"><label>multiMode</label>${twSwitch('rwPeMOutTrMulti', !!t.multiMode)}</div></div>`;
    if (net === 'tcp') return `<div class="rw-pe-field"><label>header type</label><select id="rwPeMOutTrHdr">${['none', 'http'].map(h => `<option value="${h}"${(t.header?.type || 'none') === h ? ' selected' : ''}>${h}</option>`).join('')}</select></div>`;
    return '';
  }
  function hysteriaFinalmaskBlock(fm) {
    const qp = fm?.quicParams || {};
    const udpObfs = fm?.udp?.[0] || {};
    return `
      <div class="rw-pe-subcard">
        <div class="text-[11.5px] font-semibold text-muted2 mb-2">finalmask · quicParams</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>congestion</label>
            <select id="rwPeMHyCongestion">${HYSTERIA_CONGESTION.map(c => `<option value="${c}"${(qp.congestion || '') === c ? ' selected' : ''}>${c}</option>`).join('')}</select></div>
          <div class="rw-pe-field"><label>debug</label>${twSwitch('rwPeMHyDebug', !!qp.debug)}</div>
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>brutalUp</label><input id="rwPeMHyBrutalUp" value="${esc(qp.brutalUp || '')}" placeholder="100 mbps"></div>
          <div class="rw-pe-field"><label>brutalDown</label><input id="rwPeMHyBrutalDown" value="${esc(qp.brutalDown || '')}" placeholder="100 mbps"></div>
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>UDP obfs type</label>
            <select id="rwPeMOutHyObfsType">
              <option value=""${!udpObfs.type ? ' selected' : ''}>— нет —</option>
              <option value="salamander"${udpObfs.type === 'salamander' ? ' selected' : ''}>salamander</option>
            </select></div>
          <div class="rw-pe-field"><label>UDP obfs password ${genBtn('rwPeMGenOutHyObfs', 'Сгенерировать пароль')}</label>
            <input id="rwPeMOutHyObfsPass" value="${esc(udpObfs.settings?.password || '')}"></div>
        </div>
      </div>`;
  }

  function outboundStreamBlock(d) {
    const ss = d.streamSettings || {};
    const p = normalizeProtocol(d.protocol);
    const isHy = p === 'hysteria';
    const net = isHy ? 'hysteria' : canonicalNetwork(ss.network, p);
    const sec = isHy ? (ss.security || (ss.tlsSettings?.serverName ? 'tls' : 'none')) : (ss.security || 'none');
    const rs = ss.realitySettings || {};
    const tls = ss.tlsSettings || {};
    const t = readTransport(ss, net);
    const nets = isHy ? [{ value: 'hysteria', label: 'Hysteria' }] : NETWORKS;
    const secs = isHy ? ['tls'] : inboundSecurityChoices(p, net);
    const secResolved = secs.includes(sec) ? sec : (isHy ? 'tls' : 'none');
    return `
      <div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>network</label><select id="rwPeMOutNetwork">${nets.map(n => `<option value="${n.value}"${net === n.value ? ' selected' : ''}>${n.label}</option>`).join('')}</select></div>
        <div class="rw-pe-field"><label>security</label><select id="rwPeMOutSecurity">${secs.map(x => `<option value="${x}"${secResolved === x ? ' selected' : ''}>${x}</option>`).join('')}</select></div>
      </div>
      ${!isHy ? outboundTransportBlock(net, t) : hysteriaFinalmaskBlock(ss.finalmask || {})}
      ${secResolved === 'tls' ? `<div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>serverName (SNI)</label><input id="rwPeMOutTlsSni" value="${esc(tls.serverName || '')}"></div>
        <div class="rw-pe-field"><label>fingerprint</label><select id="rwPeMOutTlsFp">${opts(UTLS_FP, tls.fingerprint || tls.settings?.fingerprint || '', 'None')}</select></div>
        <div class="rw-pe-field"><label>ALPN</label><input id="rwPeMOutTlsAlpn" value="${esc((tls.alpn || (isHy ? ['h3'] : [])).join(','))}" placeholder="${isHy ? 'h3' : 'h2,http/1.1'}"></div>
        <div class="rw-pe-field"><label>allowInsecure</label>${twSwitch('rwPeMOutTlsInsecure', !!tls.allowInsecure)}</div>
      </div>` : ''}
      ${secResolved === 'reality' ? `<div class="rw-pe-field-grid">
        <div class="rw-pe-field"><label>serverName</label><input id="rwPeMOutReSni" value="${esc(rs.serverName || '')}"></div>
        <div class="rw-pe-field"><label>password (публичный ключ)</label><input id="rwPeMOutRePbk" class="font-mono text-[11px]" value="${esc(rs.password || rs.publicKey || '')}"></div>
        <div class="rw-pe-field"><label>shortId ${genBtn('rwPeMGenOutSid', 'Сгенерировать shortId')}</label>
          <input id="rwPeMOutReSid" value="${esc(rs.shortId || '')}"></div>
        <div class="rw-pe-field"><label>fingerprint</label><select id="rwPeMOutReFp">${UTLS_FP.map(f => `<option value="${f}"${(rs.fingerprint || 'firefox') === f ? ' selected' : ''}>${f}</option>`).join('')}</select></div>
        <div class="rw-pe-field"><label>spiderX</label><input id="rwPeMOutReSpx" value="${esc(rs.spiderX || '')}" placeholder="/"></div>
        <div class="rw-pe-field rw-pe-field-full"><label>mldsa65Verify (PQ, необязательно)</label>
          <textarea id="rwPeMOutReMldsa" rows="2" class="font-mono text-[11px]">${esc(rs.mldsa65Verify || '')}</textarea></div>
      </div>` : ''}
      ${!isHy ? finalmaskBlockHtml(ss, false) : ''}`;
  }
  function outboundFormHtml(d) {
    const p = normalizeProtocol(d.protocol);
    const isProxy = !['freedom', 'blackhole', 'wireguard'].includes(p);
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="settings-2" class="w-3.5 h-3.5"></i> Основное</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>tag</label><input id="rwPeMTag" value="${esc(d.tag)}"></div>
          <div class="rw-pe-field"><label>protocol</label><select id="rwPeMProtocol">${protocolOptionsHtml(d.protocol, OUTBOUND_PROTOCOLS)}</select></div>
        </div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="sliders-horizontal" class="w-3.5 h-3.5"></i> Настройки <span class="rw-pe-card-tag">${esc(normalizeProtocol(d.protocol))}</span></div>
        ${outboundProtocolBlock(d)}
      </div>
      ${isProxy ? `<div class="rw-pe-card"><div class="rw-pe-card-title"><i data-lucide="radio" class="w-3.5 h-3.5"></i> Stream</div>${outboundStreamBlock(d)}</div>` : ''}
      ${outboundSockoptBlockHtml(d)}`;
  }
  /* Форма ещё показывает поля прежнего протокола: сначала собираем их,
     потом, если протокол сменили, оставляем только то, что переносимо. */
  function collectOutbound(d) {
    modalCtx && (modalCtx.jsonErrors = []);
    if (val('rwPeMTag') !== undefined) d.tag = val('rwPeMTag').trim();
    d.protocol = normalizeProtocol(d.protocol);
    collectOutboundFields(d);
    collectOutboundSockopt(d);
    const next = val('rwPeMProtocol') !== undefined ? normalizeProtocol(val('rwPeMProtocol')) : d.protocol;
    if (next !== d.protocol) switchOutboundProtocol(d, next);
    return d;
  }
  const NON_PROXY_OUTBOUNDS = new Set(['freedom', 'blackhole', 'wireguard']);
  function switchOutboundProtocol(d, next) {
    const ep = readOutboundEndpoint(d);
    const sockopt = d.streamSettings?.sockopt;
    d.protocol = next;
    if (NON_PROXY_OUTBOUNDS.has(next)) {
      d.settings = {};
      if (next === 'wireguard') d.settings = { mtu: 1420, workers: 2, domainStrategy: 'ForceIP', address: [], peers: [{ allowedIPs: ['0.0.0.0/0', '::/0'] }] };
      d.streamSettings = sockopt ? { sockopt } : undefined;
      if (!d.streamSettings) delete d.streamSettings;
      return;
    }
    d.settings = ep.address ? { address: ep.address, port: ep.port } : {};
    if (next === 'vless') { d.settings.id = randomUuid(); d.settings.encryption = 'none'; }
    if (next === 'vmess') { d.settings.id = randomUuid(); d.settings.encryption = 'auto'; }
    if (!d.streamSettings || next === 'hysteria' || d.streamSettings.network === 'hysteria') {
      d.streamSettings = { network: next === 'hysteria' ? 'hysteria' : 'tcp', security: next === 'hysteria' ? 'tls' : 'none', ...(sockopt ? { sockopt } : {}) };
    }
  }
  function collectOutboundFields(d) {
    if (d.protocol === 'freedom' || d.protocol === 'blackhole') { collectFreedomSettings(d); return; }
    if (d.protocol === 'wireguard') {
      if (document.getElementById('rwPeMWgSecret')) d.settings = { ...(d.settings || {}), ...collectWireguardSettings() };
      return;
    }
    d.settings = d.settings || {};
    if (val('rwPeMAddr') !== undefined) {
      const addr = val('rwPeMAddr').trim(), port = parseInt(val('rwPeMPort'), 10) || 443;
      const userVal = (val('rwPeMUser') || '').trim();
      const s = { ...d.settings, address: addr, port };
      if (d.protocol === 'vless') {
        s.id = userVal;
        s.encryption = (val('rwPeMOutEnc') || 'none').trim() || 'none';
        setOrDrop(s, 'flow', (val('rwPeMFlow') || '').trim());
      } else if (d.protocol === 'vmess') {
        s.id = userVal;
        if (!s.encryption && !s.security) s.encryption = 'auto';
      } else if (d.protocol === 'trojan' || d.protocol === 'hysteria') {
        s.password = userVal;
      } else if (d.protocol === 'shadowsocks') {
        s.password = userVal;
        s.method = val('rwPeMSSMethod') || 'chacha20-ietf-poly1305';
      } else if (d.protocol === 'socks' || d.protocol === 'http') {
        setOrDrop(s, 'user', userVal);
        setOrDrop(s, 'pass', (val('rwPeMPass') || '').trim());
      }
      d.settings = s;
    }
    if (val('rwPeMOutNetwork') !== undefined) {
      const ss = d.streamSettings = d.streamSettings || {};
      ss.network = val('rwPeMOutNetwork') || (d.protocol === 'hysteria' ? 'hysteria' : 'tcp');
      ss.security = val('rwPeMOutSecurity') || 'none';
      if (d.protocol === 'hysteria') { ss.network = 'hysteria'; ss.security = 'tls'; }
      let net = canonicalNetwork(ss.network, d.protocol);
      ss.network = net;
      if (ss.security === 'reality' && !REALITY_NETWORKS.has(net)) {
        ss.network = 'tcp';
        net = 'tcp';
      }
      const key = networkKey(net);
      if (net === 'ws' || net === 'xhttp') {
        ss[key] = ss[key] || {};
        if (val('rwPeMOutTrHost') !== undefined) ss[key].host = val('rwPeMOutTrHost').trim();
        if (val('rwPeMOutTrPath') !== undefined) ss[key].path = val('rwPeMOutTrPath').trim();
        if (net === 'xhttp' && val('rwPeMOutTrMode') !== undefined) ss[key].mode = val('rwPeMOutTrMode');
      } else if (net === 'grpc') {
        ss[key] = ss[key] || {};
        if (val('rwPeMOutTrSvc') !== undefined) ss[key].serviceName = val('rwPeMOutTrSvc').trim();
        if (val('rwPeMOutTrAuth') !== undefined) ss[key].authority = val('rwPeMOutTrAuth').trim();
        if (checked('rwPeMOutTrMulti') !== undefined) ss[key].multiMode = checked('rwPeMOutTrMulti');
      } else if (net === 'tcp' && val('rwPeMOutTrHdr') !== undefined) {
        const tcp = { ...(ss.tcpSettings || ss.rawSettings || {}) };
        if (val('rwPeMOutTrHdr') === 'http') tcp.header = tcp.header?.type === 'http' ? tcp.header : { type: 'http' };
        else delete tcp.header;
        if (Object.keys(tcp).length) ss.tcpSettings = tcp; else delete ss.tcpSettings;
        delete ss.rawSettings;
      }
      if (d.protocol !== 'hysteria') collectFinalmask(ss);
      if (d.protocol === 'hysteria') {
        ss.hysteriaSettings = { ...(ss.hysteriaSettings || {}), version: 2, auth: (d.settings?.password || '').trim() };
        ss.finalmask = ss.finalmask || {};
        const qp = { ...(ss.finalmask.quicParams || {}) };
        const cong = val('rwPeMHyCongestion');
        if (cong) qp.congestion = cong; else delete qp.congestion;
        if (checked('rwPeMHyDebug')) qp.debug = true; else delete qp.debug;
        const brutalUp = (val('rwPeMHyBrutalUp') || '').trim();
        const brutalDown = (val('rwPeMHyBrutalDown') || '').trim();
        if (brutalUp) qp.brutalUp = brutalUp; else delete qp.brutalUp;
        if (brutalDown) qp.brutalDown = brutalDown; else delete qp.brutalDown;
        if (Object.keys(qp).length) ss.finalmask.quicParams = qp; else delete ss.finalmask.quicParams;
        const obfsType = val('rwPeMOutHyObfsType');
        const obfsPass = (val('rwPeMOutHyObfsPass') || '').trim();
        if (obfsType) ss.finalmask.udp = [{ type: obfsType, settings: { password: obfsPass } }];
        else delete ss.finalmask.udp;
        if (!ss.finalmask.quicParams && !ss.finalmask.udp?.length && !ss.finalmask.tcp?.length) delete ss.finalmask;
      }
      if (ss.security === 'tls' && val('rwPeMOutTlsSni') !== undefined) {
        const alpnRaw = (val('rwPeMOutTlsAlpn') || '').split(',').map(s => s.trim()).filter(Boolean);
        const tls = { ...(ss.tlsSettings || {}), serverName: val('rwPeMOutTlsSni').trim() };
        setOrDrop(tls, 'allowInsecure', !!checked('rwPeMOutTlsInsecure'));
        setOrDrop(tls, 'fingerprint', val('rwPeMOutTlsFp') || '');
        if (tls.settings && typeof tls.settings === 'object') delete tls.settings.fingerprint;
        if (alpnRaw.length) tls.alpn = alpnRaw;
        else if (d.protocol === 'hysteria') tls.alpn = ['h3'];
        else delete tls.alpn;
        ss.tlsSettings = tls;
      } else if (ss.security === 'reality' && val('rwPeMOutReSni') !== undefined) {
        const rs = { ...(ss.realitySettings || {}) };
        delete rs.publicKey;
        rs.serverName = val('rwPeMOutReSni').trim();
        setOrDrop(rs, 'password', (val('rwPeMOutRePbk') || '').trim());
        rs.fingerprint = val('rwPeMOutReFp') || 'firefox';
        setOrDrop(rs, 'shortId', (val('rwPeMOutReSid') || '').trim());
        setOrDrop(rs, 'spiderX', (val('rwPeMOutReSpx') || '').trim());
        setOrDrop(rs, 'mldsa65Verify', (val('rwPeMOutReMldsa') || '').trim());
        ss.realitySettings = rs;
      }
    }
  }

  /* ── geosite / geoip catalog (v2fly dlc.dat + geoip.dat) ── */
  const GEO_COPY_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>';
  const GEO_CATALOG = {
    site: {
      title: 'Справочник geosite',
      hint: 'Коды из базы v2fly domain-list-community. Клик вставляет строку в правило. Отдельных geosite:ru и geosite:geolocation-ru в этой базе нет — для России берите category-ru и tld-ru.',
      target: 'rwPeMRuleGeosite',
      prefix: 'geosite:',
      groups: [
        { title: 'Страны и зоны', items: [
          ['cn', 'Китайские домены'],
          ['geolocation-cn', 'Китайские сайты по геолокации'],
          ['geolocation-!cn', 'Сайты за пределами Китая'],
          ['tld-ru', 'Домены зоны .ru'],
          ['tld-cn', 'Китайские доменные зоны'],
          ['tld-!cn', 'Доменные зоны вне Китая'],
          ['category-ru', 'Российские сервисы'],
        ]},
        { title: 'Поиск и ИИ', items: [
          ['google', 'Google и связанные сервисы'],
          ['youtube', 'YouTube'],
          ['bing', 'Поисковик Bing'],
          ['openai', 'ChatGPT и сервисы OpenAI'],
          ['anthropic', 'Claude'],
          ['google-gemini', 'Google Gemini'],
          ['perplexity', 'Perplexity'],
          ['deepseek', 'DeepSeek'],
          ['cursor', 'Cursor'],
          ['github', 'GitHub'],
          ['gitlab', 'GitLab'],
        ]},
        { title: 'Мессенджеры', items: [
          ['telegram', 'Telegram'],
          ['whatsapp', 'WhatsApp'],
          ['discord', 'Discord'],
          ['signal', 'Signal'],
          ['line', 'LINE'],
          ['viber', 'Viber'],
        ]},
        { title: 'Социальные сети', items: [
          ['facebook', 'Facebook'],
          ['instagram', 'Instagram'],
          ['twitter', 'X / Twitter'],
          ['tiktok', 'TikTok'],
          ['reddit', 'Reddit'],
          ['linkedin', 'LinkedIn'],
          ['pinterest', 'Pinterest'],
          ['vk', 'ВКонтакте'],
          ['ok', 'Одноклассники'],
        ]},
        { title: 'Видео и стриминг', items: [
          ['netflix', 'Netflix'],
          ['twitch', 'Twitch'],
          ['spotify', 'Spotify'],
          ['disney', 'Disney+'],
          ['hulu', 'Hulu'],
          ['primevideo', 'Amazon Prime Video'],
          ['hbo', 'HBO'],
          ['dailymotion', 'Dailymotion'],
          ['apple-tvplus', 'Apple TV+'],
        ]},
        { title: 'Компании и облако', items: [
          ['apple', 'Apple'],
          ['icloud', 'iCloud'],
          ['microsoft', 'Microsoft'],
          ['onedrive', 'OneDrive'],
          ['amazon', 'Amazon'],
          ['aws', 'Amazon Web Services'],
          ['cloudflare', 'Cloudflare'],
          ['dropbox', 'Dropbox'],
          ['adobe', 'Adobe'],
          ['oracle', 'Oracle'],
        ]},
        { title: 'Игры', items: [
          ['steam', 'Steam'],
          ['epicgames', 'Epic Games'],
          ['ea', 'Electronic Arts'],
          ['ubisoft', 'Ubisoft'],
          ['riot', 'Riot Games'],
          ['roblox', 'Roblox'],
          ['mojang', 'Minecraft / Mojang'],
          ['playstation', 'PlayStation'],
          ['xbox', 'Xbox'],
          ['nintendo', 'Nintendo'],
          ['blizzard', 'Blizzard'],
        ]},
        { title: 'Российские сервисы', items: [
          ['yandex', 'Яндекс'],
          ['mailru', 'Mail.ru'],
          ['ozon', 'Ozon'],
          ['wildberries', 'Wildberries'],
          ['rutube', 'RuTube'],
          ['avito', 'Авито'],
          ['sberbank', 'Сбербанк'],
          ['tbank-ru', 'Т-Банк'],
          ['2gis', '2ГИС'],
          ['dzen', 'Дзен'],
          ['habr', 'Хабр'],
          ['4pda', '4PDA'],
          ['kinopoisk', 'Кинопоиск'],
          ['kinopub', 'Кинопаб'],
          ['hdrezka', 'HDRezka'],
          ['flibusta', 'Флибуста'],
          ['headhunter', 'HeadHunter'],
          ['autoru', 'Авто.ру'],
          ['cian', 'Циан'],
          ['magnit', 'Магнит'],
          ['mvideo', 'М.Видео'],
          ['megafon', 'МегаФон'],
          ['mts-ru', 'МТС'],
          ['mosmetro', 'Московский метрополитен'],
          ['nic-ru', 'RU-CENTER'],
          ['kaspersky', 'Лаборатория Касперского'],
          ['drweb', 'Dr.Web'],
          ['category-gov-ru', 'Госсайты России'],
          ['category-bank-ru', 'Банки России'],
          ['category-ai-ru', 'Российские ИИ-сервисы'],
          ['category-media-ru', 'Российские медиа'],
          ['category-ecommerce-ru', 'Российские магазины'],
          ['category-education-ru', 'Образование, Россия'],
          ['category-entertainment-ru', 'Развлечения, Россия'],
          ['category-forums-ru', 'Форумы, Россия'],
          ['category-retail-ru', 'Ритейл, Россия'],
          ['category-travel-ru', 'Путешествия, Россия'],
          ['category-tech-media-ru', 'Технические медиа, Россия'],
        ]},
        { title: 'Общие категории', items: [
          ['private', 'Локальные и частные домены'],
          ['category-ads', 'Рекламные домены'],
          ['category-ads-all', 'Расширенный список рекламы'],
          ['category-porn', 'Сайты для взрослых'],
          ['category-media', 'Медиа и стриминг'],
          ['category-dev', 'Ресурсы разработчиков'],
          ['category-games', 'Игровые сервисы'],
          ['category-games-!cn', 'Игры вне Китая'],
          ['category-vpnservices', 'VPN-сервисы'],
          ['category-anticensorship', 'Инструменты обхода цензуры'],
          ['category-social-media-!cn', 'Соцсети вне Китая'],
          ['category-scholar-!cn', 'Научные ресурсы вне Китая'],
          ['category-ai-!cn', 'ИИ-сервисы вне Китая'],
          ['category-ai-chat-!cn', 'Чат-боты вне Китая'],
          ['category-speedtest', 'Проверки скорости'],
          ['category-cryptocurrency', 'Криптовалюты'],
          ['category-doh', 'DNS over HTTPS'],
          ['category-proxy-tunnels', 'Прокси и туннели'],
          ['category-remote-control', 'Удалённый доступ'],
          ['category-emby', 'Emby и похожие медиасерверы'],
          ['category-pt', 'Приватные трекеры'],
          ['category-public-tracker', 'Публичные трекеры'],
          ['category-netdisk-!cn', 'Облачные диски вне Китая'],
          ['category-communication', 'Связь и мессенджеры'],
          ['category-entertainment', 'Развлечения'],
          ['category-finance', 'Финансы'],
          ['category-forums', 'Форумы'],
          ['category-novel', 'Книги и новеллы'],
        ]},
      ],
    },
    ip: {
      title: 'Справочник geoip',
      hint: 'Страны и private есть в geoip.dat v2fly. Именные списки внизу есть в расширенных базах вроде Loyalsoldier, в стандартном geoip.dat их нет.',
      target: 'rwPeMRuleGeoip',
      prefix: 'geoip:',
      groups: [
        { title: 'Основные', items: [
          ['private', 'Частные и локальные адреса'],
          ['ru', 'Россия'],
          ['ua', 'Украина'],
          ['by', 'Беларусь'],
          ['kz', 'Казахстан'],
          ['us', 'США'],
          ['de', 'Германия'],
          ['nl', 'Нидерланды'],
          ['fr', 'Франция'],
          ['gb', 'Великобритания'],
          ['fi', 'Финляндия'],
          ['se', 'Швеция'],
          ['pl', 'Польша'],
          ['tr', 'Турция'],
          ['cn', 'Китай'],
          ['hk', 'Гонконг'],
          ['tw', 'Тайвань'],
          ['jp', 'Япония'],
          ['kr', 'Южная Корея'],
          ['sg', 'Сингапур'],
          ['in', 'Индия'],
          ['ir', 'Иран'],
          ['ae', 'ОАЭ'],
          ['ca', 'Канада'],
          ['br', 'Бразилия'],
          ['au', 'Австралия'],
          ['th', 'Таиланд'],
          ['vn', 'Вьетнам'],
          ['id', 'Индонезия'],
          ['il', 'Израиль'],
          ['it', 'Италия'],
          ['es', 'Испания'],
          ['cz', 'Чехия'],
          ['ch', 'Швейцария'],
          ['ge', 'Грузия'],
          ['am', 'Армения'],
          ['az', 'Азербайджан'],
          ['uz', 'Узбекистан'],
        ]},
        { title: 'Именные списки расширенных баз', items: [
          ['telegram', 'Подсети Telegram'],
          ['google', 'Подсети Google'],
          ['cloudflare', 'Подсети Cloudflare'],
          ['facebook', 'Подсети Meta'],
          ['netflix', 'Подсети Netflix'],
          ['twitter', 'Подсети X / Twitter'],
        ]},
      ],
    },
  };
  let geoTab = 'site';

  function geoToken(kind, code) {
    return GEO_CATALOG[kind].prefix + code;
  }

  function insertGeoToken(kind, code) {
    const token = geoToken(kind, code);
    const field = document.getElementById(GEO_CATALOG[kind].target);
    if (!field) return;
    const lines = field.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    if (lines.includes(token)) {
      if (window.adminToast) window.adminToast('Уже есть в списке', 'warning');
      return;
    }
    field.value = (field.value.trim() ? field.value.replace(/\s+$/, '') + '\n' : '') + token;
    field.focus();
  }

  function copyGeoToken(token) {
    const done = () => { if (window.adminToast) window.adminToast('Скопировано', 'success'); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(token).then(done).catch(() => {});
      return;
    }
    done();
  }

  function paintGeoCatalog() {
    const cat = GEO_CATALOG[geoTab];
    const q = (document.getElementById('rwPeGeoSearch')?.value || '').trim().toLowerCase();
    const title = document.getElementById('rwPeGeoTitle');
    if (title) title.textContent = cat.title;
    const groups = cat.groups.map(group => {
      const rows = group.items.filter(([code, text]) => {
        if (!q) return true;
        const token = geoToken(geoTab, code);
        return token.toLowerCase().includes(q) || text.toLowerCase().includes(q);
      });
      if (!rows.length) return '';
      const body = rows.map(([code, text]) => {
        const token = geoToken(geoTab, code);
        return `<div class="rw-pe-geo-row">
          <button type="button" class="rw-pe-geo-code" data-geo-insert="${esc(code)}">${esc(token)}</button>
          <span class="rw-pe-geo-desc">${esc(text)}</span>
          <button type="button" class="rw-pe-geo-copy" data-geo-copy="${esc(token)}" title="Копировать" aria-label="Копировать ${esc(token)}">${GEO_COPY_SVG}</button>
        </div>`;
      }).join('');
      return `<section class="rw-pe-geo-block"><h4 class="rw-pe-geo-title">${esc(group.title)}</h4>${body}</section>`;
    }).join('');
    const body = document.getElementById('rwPeGeoBody');
    if (!body) return;
    body.innerHTML = `<p class="rw-pe-geo-hint">${esc(cat.hint)}</p>${groups || '<p class="rw-pe-geo-hint">Ничего не найдено</p>'}`;
  }

  function openGeoCatalog(kind) {
    geoTab = kind === 'ip' ? 'ip' : 'site';
    document.querySelectorAll('[data-geo-tab]').forEach(btn => {
      btn.classList.toggle('is-active', btn.dataset.geoTab === geoTab);
    });
    const search = document.getElementById('rwPeGeoSearch');
    if (search) search.value = '';
    paintGeoCatalog();
    document.getElementById('rwPeGeoModal')?.classList.add('is-open');
    refreshIcons();
  }

  function closeGeoCatalog() {
    document.getElementById('rwPeGeoModal')?.classList.remove('is-open');
  }

  /* ── rule form ── */
  function ruleFormHtml(d) {
    const dom = splitDomainField(d.domain), ip = splitIpField(d.ip);
    const netVal = normalizeRuleNetwork(d.network);
    const inVal = ruleInboundFormValue(d);
    const inboundOpts = (config.inbounds || []).map(ib => {
      const tag = ib.tag || '';
      return `<option value="${esc(tag)}"${inVal === tag ? ' selected' : ''}>${esc(tag)}</option>`;
    }).join('');
    const balList = (config.routing?.balancers || []).filter(b => b?.tag);
    const target = d.__target || ((!d.outboundTag && d.balancerTag) ? 'balancer' : 'outbound');
    const outSel = (config.outbounds || []).map(ob => `<option value="${esc(ob.tag)}"${d.outboundTag === ob.tag ? ' selected' : ''}>${esc(ob.tag)}</option>`).join('');
    const balKnown = balList.some(b => b.tag === d.balancerTag);
    const balSel = [
      ...(!balKnown && d.balancerTag ? [`<option value="${esc(d.balancerTag)}" selected>${esc(d.balancerTag)} (нет в списке)</option>`] : []),
      ...balList.map(b => `<option value="${esc(b.tag)}"${d.balancerTag === b.tag ? ' selected' : ''}>${esc(b.tag)}</option>`),
    ].join('');
    const targetField = target === 'balancer'
      ? `<div class="rw-pe-field"><label>Балансировщик (balancerTag)</label>
          ${balSel ? `<select id="rwPeMRuleBal">${balSel}</select>`
            : '<p class="text-[12px] text-muted2 m-0">Балансировщиков пока нет — добавьте во вкладке «Маршрутизация», блок «Балансировщики».</p>'}
        </div>`
      : `<div class="rw-pe-field"><label>Аутбаунд (outboundTag)</label>
          <select id="rwPeMRuleOut">${outSel}</select></div>`;
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="git-fork" class="w-3.5 h-3.5"></i> Маршрут → ${target === 'balancer' ? 'балансировщик' : 'аутбаунд'}</div>
        <div class="rw-pe-field"><label>Куда отправлять</label>
          <select id="rwPeMRuleTarget">
            <option value="outbound"${target === 'outbound' ? ' selected' : ''}>Аутбаунд — один исходящий</option>
            <option value="balancer"${target === 'balancer' ? ' selected' : ''}>Балансировщик — группа аутбаундов</option>
          </select>
        </div>
        <div class="rw-pe-field"><label>Инбаунд (inboundTag)</label>
          <select id="rwPeMRuleIn">
            <option value=""${!inVal ? ' selected' : ''}>— все инбаунды —</option>
            ${inboundOpts}
          </select>
          <p class="text-[11px] text-muted2 mt-1 mb-0">Пусто — правило для любого входящего подключения.</p>
        </div>
        ${targetField}
        <div class="rw-pe-field"><label>VLESS Route ID (vlessRoute)</label>
          <input id="rwPeMRuleVlessRoute" value="${esc(ruleVlessRouteText(d))}" placeholder="1 или 1,2,5-8">
          <p class="text-[11px] text-muted2 mt-1 mb-0">Номер, который присылает клиент VLESS. Совпадение уходит на выбранную цель. Пусто — правило не смотрит на маршрут.</p>
        </div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="globe" class="w-3.5 h-3.5"></i> Домены</div>
        <div class="rw-pe-field">
          <div class="rw-pe-label-row">
            <label>geosite / regexp / full (по строке)</label>
            <button type="button" class="rw-pe-icon-btn" data-geo-help="site" title="Справочник geosite" aria-label="Справочник geosite">
              <i data-lucide="info" class="w-3.5 h-3.5"></i>
            </button>
          </div>
          <textarea id="rwPeMRuleGeosite" rows="3" placeholder="geosite:youtube&#10;geosite:google&#10;regexp:.*\\\\.ru$">${esc(arrToLines((dom.matchers || []).map(escapeRegexpLine)))}</textarea>
          <p class="text-[11px] text-muted2 mt-1 mb-0">Для точки пишите как в JSON: regexp:\\\\.ru$. В конфиг второй раз слеш не добавляется.</p></div>
        <div class="rw-pe-field"><label>Точные домены (по строке)</label>
          <textarea id="rwPeMRuleDomain" rows="2" placeholder="google.com">${esc(arrToLines(dom.plain))}</textarea></div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="network" class="w-3.5 h-3.5"></i> IP</div>
        <div class="rw-pe-field">
          <div class="rw-pe-label-row">
            <label>geoip (по строке)</label>
            <button type="button" class="rw-pe-icon-btn" data-geo-help="ip" title="Справочник geoip" aria-label="Справочник geoip">
              <i data-lucide="info" class="w-3.5 h-3.5"></i>
            </button>
          </div>
          <textarea id="rwPeMRuleGeoip" rows="2" placeholder="geoip:private&#10;geoip:ru">${esc(arrToLines(ip.geoip))}</textarea></div>
        <div class="rw-pe-field"><label>IP / CIDR (по строке)</label>
          <textarea id="rwPeMRuleIp" rows="2" placeholder="10.0.0.0/8">${esc(arrToLines(ip.plain))}</textarea></div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="filter" class="w-3.5 h-3.5"></i> Прочее</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>protocol</label><textarea id="rwPeMRuleProto" rows="2" placeholder="bittorrent">${esc(arrToLines(d.protocol))}</textarea></div>
          <div class="rw-pe-field"><label>network (L4)</label>
            <select id="rwPeMRuleNet">${RULE_NETWORKS.map(([v, lbl]) => `<option value="${v}"${netVal === v ? ' selected' : ''}>${lbl}</option>`).join('')}</select></div>
        </div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>port</label><input id="rwPeMRulePort" value="${esc(d.port || '')}" placeholder="53,443,1000-2000"></div>
          <div class="rw-pe-field"><label>sourcePort</label><input id="rwPeMRuleSrcPort" value="${esc(d.sourcePort || '')}" placeholder="1024-65535"></div>
        </div>
        <div class="rw-pe-field"><label>source IP / CIDR (по строке)</label>
          <textarea id="rwPeMRuleSource" rows="2" placeholder="10.0.0.0/8">${esc(arrToLines(d.source))}</textarea></div>
      </div>`;
  }
  function collectRule(d) {
    d.type = 'field';
    const target = val('rwPeMRuleTarget') || 'outbound';
    if (target === 'balancer') {
      const bal = (val('rwPeMRuleBal') || '').trim();
      if (bal) d.balancerTag = bal;
      delete d.outboundTag;
    } else {
      const out = val('rwPeMRuleOut');
      if (out !== undefined) d.outboundTag = out;
      delete d.balancerTag;
    }
    const route = normalizeVlessRoute(val('rwPeMRuleVlessRoute'));
    if (route) d.vlessRoute = route; else delete d.vlessRoute;
    const inTag = (val('rwPeMRuleIn') || '').trim();
    if (inTag) d.inboundTag = inTag; else delete d.inboundTag;
    const domain = [...linesToArr(val('rwPeMRuleGeosite')).map(unescapeRegexpLine), ...linesToArr(val('rwPeMRuleDomain'))];
    if (domain.length) d.domain = domain; else delete d.domain;
    const ips = [...linesToArr(val('rwPeMRuleGeoip')), ...linesToArr(val('rwPeMRuleIp'))];
    if (ips.length) d.ip = ips; else delete d.ip;
    const proto = linesToArr(val('rwPeMRuleProto'));
    if (proto.length) d.protocol = proto; else delete d.protocol;
    const net = normalizeRuleNetwork(val('rwPeMRuleNet'));
    if (net) d.network = net; else delete d.network;
    const port = (val('rwPeMRulePort') || '').trim();
    if (port) d.port = port; else delete d.port;
    const srcPort = (val('rwPeMRuleSrcPort') || '').trim();
    if (srcPort) d.sourcePort = srcPort; else delete d.sourcePort;
    const source = linesToArr(val('rwPeMRuleSource'));
    if (source.length) d.source = source; else delete d.source;
    return d;
  }

  /* ── balancer form ── */
  function splitSelectorByTags(selector, tags) {
    const set = new Set(tags);
    const exact = [], prefixes = [];
    for (const s of (selector || [])) (set.has(s) ? exact : prefixes).push(s);
    return { exact, prefixes };
  }
  function selectorPickerHtml(selector, wrapId, extraId, hint) {
    const tags = (config.outbounds || []).map(o => o.tag).filter(Boolean);
    const { exact, prefixes } = splitSelectorByTags(selector, tags);
    return `
      ${tags.length ? chipRow(tags, exact, 'data-sel-tag', wrapId) : '<p class="text-[12px] text-muted2 m-0">Нет аутбаундов.</p>'}
      <div class="rw-pe-field mt-2"><label>Префиксы тегов вручную (по строке)</label>
        <textarea id="${extraId}" rows="2" placeholder="se-&#10;nl-">${esc(arrToLines(prefixes))}</textarea>
        <p class="text-[11px] text-muted2 mt-1 mb-0">${hint}</p>
      </div>`;
  }
  function collectSelectorPicker(wrapId, extraId) {
    const out = [];
    document.querySelectorAll(`#${wrapId} [data-sel-tag]`).forEach(cb => { if (cb.checked) out.push(cb.getAttribute('data-sel-tag')); });
    for (const s of linesToArr(val(extraId))) if (!out.includes(s)) out.push(s);
    return out;
  }
  function bindSelectorChips(wrapId, onChange) {
    document.querySelectorAll(`#${wrapId} [data-sel-tag]`).forEach(cb => {
      cb.addEventListener('change', () => {
        cb.closest('.rw-pe-chip')?.classList.toggle('is-active', cb.checked);
        if (onChange) onChange();
      });
    });
  }

  function balancerFormHtml(d) {
    const outTags = (config.outbounds || []).map(o => o.tag).filter(Boolean);
    const strat = d.strategy?.type || '';
    const knownStrat = BALANCER_STRATEGIES.some(([v]) => v === strat);
    const stratOpts = [
      ...BALANCER_STRATEGIES.map(([v, lbl]) => `<option value="${v}"${strat === v ? ' selected' : ''}>${esc(lbl)}</option>`),
      ...(!knownStrat ? [`<option value="${esc(strat)}" selected>${esc(strat)} (из конфига)</option>`] : []),
    ].join('');
    const settingsJson = d.strategy?.settings !== undefined ? JSON.stringify(d.strategy.settings, null, 2) : '';
    const matches = balancerSelectorMatches(config, d.selector);
    const fb = d.fallbackTag || '';
    const fbOpts = [
      `<option value=""${!fb ? ' selected' : ''}>— нет —</option>`,
      ...(fb && !outTags.includes(fb) ? [`<option value="${esc(fb)}" selected>${esc(fb)} (нет в аутбаундах)</option>`] : []),
      ...outTags.map(t => `<option value="${esc(t)}"${fb === t ? ' selected' : ''}>${esc(t)}</option>`),
    ].join('');
    const needsObs = balancerNeedsObservation(d);
    const hasObs = !!(config.observatory || config.burstObservatory);
    const fbInPool = fb && matches.includes(fb);
    return `
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="scale" class="w-3.5 h-3.5"></i> Балансировщик</div>
        <div class="rw-pe-field"><label>Тег (tag)</label>
          <input id="rwPeMBalTag" value="${esc(d.tag || '')}" placeholder="se-balancer">
          <p class="text-[11px] text-muted2 mt-1 mb-0">На этот тег ссылаются правила маршрутизации через balancerTag.</p>
        </div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="list-checks" class="w-3.5 h-3.5"></i> Из каких аутбаундов выбирать (selector)</div>
        ${selectorPickerHtml(d.selector, 'rwPeMBalSel', 'rwPeMBalSelExtra', 'Xray сравнивает selector с началом тега: «se» выберет и «se», и «se-backup».')}
        <div class="rw-pe-bal-match" id="rwPeMBalMatch">
          ${matches.length
            ? `Сейчас в пуле: ${matches.map(t => `<code>${esc(t)}</code>`).join(' ')}`
            : '<span class="is-warn">Ни один аутбаунд не подходит под selector.</span>'}
        </div>
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-card-title"><i data-lucide="sliders-horizontal" class="w-3.5 h-3.5"></i> Стратегия и запасной</div>
        <div class="rw-pe-field-grid">
          <div class="rw-pe-field"><label>Стратегия (strategy.type)</label>
            <select id="rwPeMBalStrategy">${stratOpts}</select></div>
          <div class="rw-pe-field"><label>Запасной (fallbackTag)</label>
            <select id="rwPeMBalFallback">${fbOpts}</select></div>
        </div>
        ${fbInPool ? `<p class="text-[11px] text-muted2 mt-0 mb-2">«${esc(fb)}» уже входит в пул по selector — он будет выбираться наравне с остальными, а не только при отказе.</p>` : ''}
        ${needsObs ? `<p class="text-[12px] mt-0 mb-2 ${hasObs ? 'text-muted2' : 'rw-pe-bal-warn'}">${hasObs
          ? 'Задержки берутся из источника во вкладке «Маршрутизация» → «Наблюдение».'
          : 'Стратегии нужен источник задержек. При применении добавится burstObservatory с проверкой аутбаундов из selector.'}</p>` : ''}
        <div class="rw-pe-field"><label>strategy.settings (JSON, необязательно)</label>
          <textarea id="rwPeMBalStratSettings" rows="3" class="font-mono text-[12px]" placeholder='{"expected": 2, "maxRTT": "1s"}'>${esc(settingsJson)}</textarea>
          <p class="text-[11px] text-muted2 mt-1 mb-0">Для leastLoad: expected, maxRTT, tolerance, baselines, costs. Пусто — значения Xray по умолчанию.</p>
        </div>
      </div>`;
  }
  function collectBalancer(d) {
    d.tag = (val('rwPeMBalTag') || '').trim();
    d.selector = collectSelectorPicker('rwPeMBalSel', 'rwPeMBalSelExtra');
    const fb = (val('rwPeMBalFallback') || '').trim();
    if (fb) d.fallbackTag = fb; else delete d.fallbackTag;
    const type = (val('rwPeMBalStrategy') || '').trim();
    const rawSettings = (val('rwPeMBalStratSettings') || '').trim();
    let settings;
    if (rawSettings) {
      try { settings = JSON.parse(rawSettings); }
      catch (e) { throw new Error('strategy.settings: неверный JSON — ' + e.message); }
    }
    if (type || settings !== undefined) {
      d.strategy = { ...(d.strategy || {}), type: type || undefined };
      if (!type) delete d.strategy.type;
      if (settings !== undefined) d.strategy.settings = settings; else delete d.strategy.settings;
    } else delete d.strategy;
    return d;
  }
  function bindBalancerForm() {
    const refresh = () => {
      try { collectBalancer(modalCtx.draft); } catch (_) { return; }
      renderModalBody();
    };
    bindSelectorChips('rwPeMBalSel', refresh);
    document.getElementById('rwPeMBalSelExtra')?.addEventListener('change', refresh);
    document.getElementById('rwPeMBalStrategy')?.addEventListener('change', refresh);
    document.getElementById('rwPeMBalFallback')?.addEventListener('change', refresh);
  }
  function applyBalancerModal(index, draft) {
    const d = collectBalancer(draft);
    const list = config.routing.balancers = Array.isArray(config.routing.balancers) ? config.routing.balancers : [];
    const prevTag = modalCtx.prevTag || '';
    if (!d.tag) { alert('Укажите тег балансировщика'); return false; }
    if (list.some((b, i) => i !== index && b?.tag === d.tag)) { alert(`Балансировщик с тегом «${d.tag}» уже есть`); return false; }
    if ((config.outbounds || []).some(o => o.tag === d.tag)) { alert(`Тег «${d.tag}» уже занят аутбаундом`); return false; }
    if (!d.selector.length) { alert('Выберите хотя бы один аутбаунд в selector'); return false; }
    const clean = { ...d };
    if (!clean.fallbackTag) delete clean.fallbackTag;
    if (index >= list.length) list.push(clean); else list[index] = clean;
    if (prevTag && prevTag !== d.tag) {
      for (const r of (config.routing.rules || [])) if (r.balancerTag === prevTag) r.balancerTag = d.tag;
    }
    if (ensureObservation(config)) showToast('Добавлен burstObservatory — источник задержек для балансировщика');
    return true;
  }

  /* ── observation form (observatory / burstObservatory) ── */
  function observationFormHtml(d) {
    const ob = d.observatory, bo = d.burstObservatory;
    const ping = bo?.pingConfig || {};
    const methods = ['', 'HEAD', 'GET'];
    const curMethod = ping.httpMethod || '';
    const methodOpts = [
      ...methods.map(m => `<option value="${m}"${curMethod === m ? ' selected' : ''}>${m || 'по умолчанию'}</option>`),
      ...(curMethod && !methods.includes(curMethod) ? [`<option value="${esc(curMethod)}" selected>${esc(curMethod)}</option>`] : []),
    ].join('');
    const needs = (config.routing?.balancers || []).some(balancerNeedsObservation);
    return `
      <p class="text-[12px] text-muted2 mt-0 mb-3">Источник задержек для балансировщиков leastPing и leastLoad. Xray пингует аутбаунды из subjectSelector и выбирает лучший.${needs ? ' Сейчас в профиле есть такие балансировщики — хотя бы один источник должен быть включён.' : ''}</p>
      <div class="rw-pe-card">
        <div class="rw-pe-switch-row"><span><b>burstObservatory</b> — случайные пробы по pingConfig (рекомендуется)</span>${twSwitch('rwPeMObsBurstOn', !!bo)}</div>
        ${bo ? `
          <div class="rw-pe-field mt-2"><label>subjectSelector — что проверять</label>
            ${selectorPickerHtml(bo.subjectSelector, 'rwPeMObsBurstSel', 'rwPeMObsBurstSelExtra', 'Тоже по началу тега.')}</div>
          <div class="rw-pe-field"><label>destination — адрес проверки</label>
            <input id="rwPeMObsDest" value="${esc(ping.destination || '')}" placeholder="${PROBE_URL_DEFAULT}"></div>
          <div class="rw-pe-field"><label>connectivity — проверка связи сервера (пусто — выключена)</label>
            <input id="rwPeMObsConn" value="${esc(ping.connectivity || '')}" placeholder="${PROBE_URL_DEFAULT}"></div>
          <div class="rw-pe-field-grid">
            <div class="rw-pe-field"><label>interval</label><input id="rwPeMObsInterval" value="${esc(ping.interval || '')}" placeholder="1m"></div>
            <div class="rw-pe-field"><label>timeout</label><input id="rwPeMObsTimeout" value="${esc(ping.timeout || '')}" placeholder="5s"></div>
          </div>
          <div class="rw-pe-field-grid">
            <div class="rw-pe-field"><label>sampling</label><input id="rwPeMObsSampling" inputmode="numeric" value="${esc(ping.sampling ?? '')}" placeholder="3"></div>
            <div class="rw-pe-field"><label>httpMethod</label><select id="rwPeMObsMethod">${methodOpts}</select></div>
          </div>` : ''}
      </div>
      <div class="rw-pe-card">
        <div class="rw-pe-switch-row"><span><b>observatory</b> — пробы с постоянным интервалом</span>${twSwitch('rwPeMObsOn', !!ob)}</div>
        ${ob ? `
          <div class="rw-pe-field mt-2"><label>subjectSelector — что проверять</label>
            ${selectorPickerHtml(ob.subjectSelector, 'rwPeMObsSel', 'rwPeMObsSelExtra', 'Тоже по началу тега.')}</div>
          <div class="rw-pe-field-grid">
            <div class="rw-pe-field"><label>probeURL</label><input id="rwPeMObsProbeUrl" value="${esc(ob.probeURL || ob.probeUrl || '')}" placeholder="${PROBE_URL_DEFAULT}"></div>
            <div class="rw-pe-field"><label>probeInterval</label><input id="rwPeMObsProbeInt" value="${esc(ob.probeInterval || '')}" placeholder="10m"></div>
          </div>
          ${twSwitchRow('rwPeMObsConc', ob.enableConcurrency === true, 'enableConcurrency — проверять параллельно')}` : ''}
      </div>`;
  }
  function setOrDelete(obj, key, value) {
    if (value === undefined || value === '') delete obj[key]; else obj[key] = value;
  }
  function collectObservation(d) {
    if (d.burstObservatory && document.getElementById('rwPeMObsDest')) {
      const bo = d.burstObservatory;
      bo.subjectSelector = collectSelectorPicker('rwPeMObsBurstSel', 'rwPeMObsBurstSelExtra');
      const ping = bo.pingConfig = { ...(bo.pingConfig || {}) };
      setOrDelete(ping, 'destination', (val('rwPeMObsDest') || '').trim());
      // connectivity: пустая строка — осознанное «не проверять», поле оставляем.
      ping.connectivity = (val('rwPeMObsConn') || '').trim();
      setOrDelete(ping, 'interval', (val('rwPeMObsInterval') || '').trim());
      setOrDelete(ping, 'timeout', (val('rwPeMObsTimeout') || '').trim());
      const sm = (val('rwPeMObsSampling') || '').trim();
      setOrDelete(ping, 'sampling', sm && Number.isFinite(+sm) ? +sm : undefined);
      setOrDelete(ping, 'httpMethod', val('rwPeMObsMethod') || '');
    }
    if (d.observatory && document.getElementById('rwPeMObsProbeUrl')) {
      const ob = d.observatory;
      ob.subjectSelector = collectSelectorPicker('rwPeMObsSel', 'rwPeMObsSelExtra');
      delete ob.probeUrl;
      setOrDelete(ob, 'probeURL', (val('rwPeMObsProbeUrl') || '').trim());
      setOrDelete(ob, 'probeInterval', (val('rwPeMObsProbeInt') || '').trim());
      ob.enableConcurrency = !!checked('rwPeMObsConc');
    }
    return d;
  }
  function bindObservationForm() {
    const subjects = () => balancerSubjectSelectors(config);
    document.getElementById('rwPeMObsBurstOn')?.addEventListener('change', e => {
      collectObservation(modalCtx.draft);
      modalCtx.draft.burstObservatory = e.target.checked
        ? (modalCtx.savedBurst || defaultBurstObservatory(subjects()))
        : (modalCtx.savedBurst = modalCtx.draft.burstObservatory, null);
      renderModalBody();
    });
    document.getElementById('rwPeMObsOn')?.addEventListener('change', e => {
      collectObservation(modalCtx.draft);
      modalCtx.draft.observatory = e.target.checked
        ? (modalCtx.savedObs || defaultObservatory(subjects()))
        : (modalCtx.savedObs = modalCtx.draft.observatory, null);
      renderModalBody();
    });
    bindSelectorChips('rwPeMObsBurstSel');
    bindSelectorChips('rwPeMObsSel');
  }
  function applyObservationModal(draft) {
    const d = collectObservation(draft);
    const needs = (config.routing?.balancers || []).some(balancerNeedsObservation);
    if (needs && !d.observatory && !d.burstObservatory) {
      alert('В профиле есть балансировщик leastPing/leastLoad — оставьте включённым хотя бы один источник.');
      return false;
    }
    if (d.burstObservatory) config.burstObservatory = d.burstObservatory; else delete config.burstObservatory;
    if (d.observatory) config.observatory = d.observatory; else delete config.observatory;
    return true;
  }

  function renderBalancers() {
    const tbody = document.getElementById('rwPeBalancerTbody');
    if (!tbody) return;
    const list = config.routing?.balancers || [];
    document.getElementById('rwPeBalancerEmpty').style.display = list.length ? 'none' : '';
    const rules = config.routing?.rules || [];
    tbody.innerHTML = list.map((b, i) => {
      const matches = balancerSelectorMatches(config, b.selector);
      const used = rules.filter(r => !r.outboundTag && r.balancerTag === b.tag).length;
      return `
      <tr>
        <td><code>${esc(b.tag)}</code></td>
        <td>${(b.selector || []).map(s => `<code>${esc(s)}</code>`).join(' ') || '—'}
          <div class="text-[11px] text-muted2">${matches.length ? 'пул: ' + esc(matches.join(', ')) : '<span class="rw-pe-bal-warn">нет совпадений</span>'}</div></td>
        <td>${b.fallbackTag ? `<code>${esc(b.fallbackTag)}</code>` : '<span class="text-muted2">—</span>'}</td>
        <td>${esc(b.strategy?.type || 'random')}</td>
        <td>${used ? used : '<span class="rw-pe-bal-warn" title="Ни одно правило не ссылается на балансировщик">0</span>'}</td>
        <td><div class="rw-pe-row-actions">
          <button type="button" class="rw-pe-icon-btn" data-bal-edit="${i}"><i data-lucide="pencil" class="w-3.5 h-3.5"></i></button>
          <button type="button" class="rw-pe-icon-btn is-danger" data-bal-del="${i}"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
        </div></td>
      </tr>`;
    }).join('');
    const obsEl = document.getElementById('rwPeObservationState');
    if (obsEl) {
      const src = [config.burstObservatory && 'burstObservatory', config.observatory && 'observatory'].filter(Boolean);
      const needs = list.some(balancerNeedsObservation);
      obsEl.className = 'rw-pe-obs-dot' + (src.length ? ' is-on' : (needs ? ' is-warn' : ''));
      obsEl.title = src.length ? 'Включено: ' + src.join(', ') : (needs ? 'Нужен источник задержек' : 'Выключено');
    }
    refreshIcons();
  }
  function editBalancer(i) {
    const list = config.routing?.balancers || [];
    const src = list[i];
    openItemModal(src ? 'Балансировщик: ' + (src.tag || '') : 'Новый балансировщик', 'balancer', i,
      src ? deepClone(src) : { tag: uniqueTag('balancer', list), selector: [] });
    if (modalCtx) modalCtx.prevTag = src?.tag || '';
  }
  function editObservation() {
    openItemModal('Источник задержек (наблюдение)', 'observation', -1, {
      observatory: config.observatory ? deepClone(config.observatory) : null,
      burstObservatory: config.burstObservatory ? deepClone(config.burstObservatory) : null,
    });
  }

  /* ── edit launchers ── */
  function editInbound(i) { openItemModal('Инбаунд: ' + (config.inbounds[i].tag || ''), 'inbound', i, expandInboundForEdit(deepClone(config.inbounds[i]))); }
  function cloneInbound(i) {
    const src = config.inbounds?.[i];
    if (!src) return;
    if (!Array.isArray(config.inbounds)) config.inbounds = [];
    const c = Core.canonicalInbound(deepClone(src));
    delete c.uuid;
    delete c.id;
    c.tag = uniqueTag(c.tag || src.tag || src.protocol || 'IN', config.inbounds);
    c.port = randomInboundPort();
    config.inbounds.splice(i + 1, 0, c);
    renderAll();
    editInbound(i + 1);
  }
  function editOutbound(i) { openItemModal('Аутбаунд: ' + (config.outbounds[i].tag || ''), 'outbound', i, expandOutboundForEdit(deepClone(config.outbounds[i]))); }
  function editRule(i) { openItemModal('Правило #' + (i + 1), 'rule', i, deepClone(config.routing.rules[i])); }

  function applyModal() {
    if (!modalCtx) return;
    try {
      const { kind, index, draft } = modalCtx;
      if (modalCtx.view === 'json' && MODAL_JSON_KINDS.has(kind)) {
        const item = parseItemJson();
        if (!item) return;
        if (kind === 'inbound') {
          if (!Array.isArray(config.inbounds)) config.inbounds = [];
          config.inbounds[index] = Core.canonicalInbound(item);
        } else if (kind === 'outbound') {
          if (!Array.isArray(config.outbounds)) config.outbounds = [];
          config.outbounds[index] = Core.canonicalOutbound(item);
        } else {
          if (!config.routing) config.routing = { rules: [] };
          if (!Array.isArray(config.routing.rules)) config.routing.rules = [];
          delete item.__target;
          config.routing.rules[index] = item;
        }
      } else if (kind === 'inbound' || kind === 'outbound') {
        const item = buildItemFromForm();
        if (!item) return;
        const list = kind === 'inbound' ? 'inbounds' : 'outbounds';
        if (!Array.isArray(config[list])) config[list] = [];
        config[list][index] = item;
      } else if (kind === 'balancer') {
        if (!applyBalancerModal(index, draft)) return;
      } else if (kind === 'observation') {
        if (!applyObservationModal(draft)) return;
      } else {
        if (!config.routing) config.routing = { rules: [] };
        if (!Array.isArray(config.routing.rules)) config.routing.rules = [];
        config.routing.rules[index] = cleanRule(collectRule(draft));
      }
      discardPendingJsonEdits();
      closeModal();
      renderAll();
    } catch (e) {
      console.error(e);
      alert('Не удалось применить: ' + (e && e.message ? e.message : e));
    }
  }

  /* ── link import ── */
  function applyLinkTransport(stream, params) {
    const net = canonicalNetwork(stream.network || params.get('type'), 'vless');
    stream.network = net;
    const host = params.get('host') || '';
    const path = params.get('path') || '/';
    if (net === 'ws') stream.wsSettings = { host, path };
    else if (net === 'xhttp') stream.xhttpSettings = { host, path, mode: params.get('mode') || 'auto' };
    else if (net === 'grpc') {
      stream.grpcSettings = {
        serviceName: params.get('serviceName') || params.get('path') || '',
        authority: params.get('authority') || '',
        multiMode: params.get('mode') === 'multi',
      };
    } else if (net === 'tcp' && (params.get('headerType') === 'http' || params.get('type') === 'http')) {
      stream.tcpSettings = { header: { type: 'http' } };
    }
  }
  function applyLinkTls(stream, params) {
    if (stream.security === 'reality') {
      stream.realitySettings = {
        serverName: params.get('sni') || '',
        password: params.get('pbk') || '',
        shortId: params.get('sid') || '',
        fingerprint: params.get('fp') || 'firefox',
      };
      const spx = params.get('spx');
      if (spx) stream.realitySettings.spiderX = spx;
      const pqv = params.get('pqv');
      if (pqv) stream.realitySettings.mldsa65Verify = pqv;
    } else if (stream.security === 'tls') {
      stream.tlsSettings = { serverName: params.get('sni') || '' };
      const fp = params.get('fp');
      if (fp) stream.tlsSettings.fingerprint = fp;
      const alpn = params.get('alpn');
      if (alpn) stream.tlsSettings.alpn = alpn.split(',').map(s => s.trim()).filter(Boolean);
      if (params.get('insecure') === '1') stream.tlsSettings.allowInsecure = true;
    }
  }
  function decodeMaybe(s) {
    try { return decodeURIComponent(s); } catch (_) { return String(s || ''); }
  }
  // base64 и base64url, с любым количеством '=' или без них: клиенты
  // экспортируют ss-ссылки и так, и так.
  function b64Decode(s) {
    let t = String(s || '').trim().replace(/-/g, '+').replace(/_/g, '/').replace(/=+$/, '');
    t += '='.repeat((4 - (t.length % 4)) % 4);
    return atob(t);
  }
  /* Разбор `userinfo@host:port?query#fragment`.
     lastIndexOf('@') — пароль trojan/ss/hy2 может содержать '@'.
     Хост в квадратных скобках — IPv6, обычный split по ':' его ломает. */
  function splitLinkBody(body) {
    let raw = String(body || '');
    let fragment = '';
    const hashIdx = raw.indexOf('#');
    if (hashIdx >= 0) {
      fragment = decodeMaybe(raw.slice(hashIdx + 1)).trim();
      raw = raw.slice(0, hashIdx);
    }
    let query = '';
    const qIdx = raw.indexOf('?');
    if (qIdx >= 0) {
      query = raw.slice(qIdx + 1);
      raw = raw.slice(0, qIdx);
    }
    raw = raw.replace(/\/+$/, '');

    const atIdx = raw.lastIndexOf('@');
    if (atIdx < 0) return null;
    const userinfo = raw.slice(0, atIdx);
    const hostPart = raw.slice(atIdx + 1);
    let address, port;
    if (hostPart.startsWith('[')) {
      const m = hostPart.match(/^\[([^\]]+)\]:(\d+)$/);
      if (!m) return null;
      address = m[1];
      port = parseInt(m[2], 10);
    } else {
      const colonIdx = hostPart.lastIndexOf(':');
      if (colonIdx < 0) return null;
      address = hostPart.slice(0, colonIdx);
      port = parseInt(hostPart.slice(colonIdx + 1), 10);
    }
    if (!userinfo || !address || !Number.isFinite(port) || port <= 0 || port > 65535) return null;
    return { userinfo, address, port, params: new URLSearchParams(query), fragment };
  }
  function linkTag(fragment, fallback) {
    const manual = (val('rwPeLinkTag') || '').trim();
    if (manual) return manual;
    if (fragment) return fragment.replace(/\s+/g, ' ').trim().slice(0, 40);
    return fallback;
  }
  function parseHysteriaOutboundLink(link) {
    let raw = (link || '').trim();
    const lower = raw.toLowerCase();
    if (lower.startsWith('hy2://')) raw = raw.slice(6);
    else if (lower.startsWith('hysteria2://')) raw = raw.slice('hysteria2://'.length);
    else if (lower.startsWith('hysteria://')) raw = raw.slice('hysteria://'.length);
    else return null;

    const parts = splitLinkBody(raw);
    if (!parts) return null;
    const { address, port, params, fragment } = parts;
    const password = decodeMaybe(parts.userinfo);
    const tag = linkTag(fragment, `HY-${port}`);
    const sni = (params.get('sni') || '').trim();
    const stream = {
      network: 'hysteria',
      hysteriaSettings: { version: 2, auth: password },
      security: sni ? 'tls' : 'none',
    };
    if (sni) {
      stream.tlsSettings = {
        serverName: sni,
        alpn: (params.get('alpn') || 'h3').split(',').map(s => s.trim()).filter(Boolean),
      };
      const fp = params.get('fp') || params.get('fingerprint');
      if (fp) stream.tlsSettings.fingerprint = fp;
      if (params.get('insecure') === '1' || params.get('allowInsecure') === '1') stream.tlsSettings.allowInsecure = true;
    }
    const fm = parseFinalmaskParam(params.get('fm'));
    if (fm) stream.finalmask = fm;
    const obfsType = params.get('obfs');
    const obfsPass = params.get('obfs-password') || params.get('obfsPassword');
    if (obfsType) {
      stream.finalmask = stream.finalmask || {};
      stream.finalmask.udp = [{ type: obfsType, settings: { password: obfsPass || '' } }];
    }

    return cleanOutbound({
      tag,
      protocol: 'hysteria',
      settings: { address, port, password },
      streamSettings: stream,
    });
  }
  /* ss бывает в двух видах:
     SIP002  — REDACTED_SUBSCRIPTION_URI
     legacy  — REDACTED_SUBSCRIPTION_URI  (закодировано целиком)
     Плюс встречается вариант вообще без base64. Разбираем все три. */
  function parseShadowsocksOutboundLink(body) {
    let fragment = '';
    let raw = body;
    const hashIdx = raw.indexOf('#');
    if (hashIdx >= 0) {
      fragment = decodeMaybe(raw.slice(hashIdx + 1)).trim();
      raw = raw.slice(0, hashIdx);
    }
    // legacy: '@' появляется только после декодирования
    if (raw.indexOf('@') < 0) {
      const qIdx = raw.indexOf('?');
      const encoded = qIdx >= 0 ? raw.slice(0, qIdx) : raw;
      let decoded = '';
      try { decoded = b64Decode(encoded); } catch (_) { return null; }
      raw = decoded + (qIdx >= 0 ? raw.slice(qIdx) : '');
    }
    const parts = splitLinkBody(raw);
    if (!parts) return null;
    const { address, port } = parts;

    let method = 'chacha20-ietf-poly1305';
    let password = '';
    const userinfo = parts.userinfo;
    // userinfo уже в виде method:password либо закодирован base64url
    let plain = userinfo.includes(':') ? decodeMaybe(userinfo) : '';
    if (!plain) {
      try { plain = b64Decode(userinfo); } catch (_) { plain = ''; }
    }
    if (plain.includes(':')) {
      const sep = plain.indexOf(':');
      method = plain.slice(0, sep) || method;
      password = plain.slice(sep + 1);
    } else {
      password = decodeMaybe(userinfo);
    }
    if (!password) return null;

    return cleanOutbound({
      tag: linkTag(fragment, `SS-${port}`),
      protocol: 'shadowsocks',
      settings: { address, port, method, password },
    });
  }
  function parseOutboundLink(link) {
    link = (link || '').trim();
    if (!link) return null;
    const sepIdx = link.indexOf('://');
    if (sepIdx < 0) return null;
    // Схему сравниваем в нижнем регистре: клиенты отдают и VLESS://, и vless://
    const scheme = link.slice(0, sepIdx).toLowerCase();
    const body = link.slice(sepIdx + 3);
    if (scheme === 'hysteria2' || scheme === 'hy2' || scheme === 'hysteria') return parseHysteriaOutboundLink(link);
    if (scheme === 'ss') return parseShadowsocksOutboundLink(body);
    if (scheme !== 'vless' && scheme !== 'trojan') return null;

    const parts = splitLinkBody(body);
    if (!parts) return null;
    const { address, port, params, fragment } = parts;
    const tag = linkTag(fragment, `${scheme.toUpperCase()}-${port}`);

    if (scheme === 'vless') {
      const stream = { network: canonicalNetwork(params.get('type'), scheme), security: params.get('security') || 'none' };
      applyLinkTransport(stream, params);
      applyLinkTls(stream, params);
      const settings = {
        address,
        port,
        id: decodeMaybe(parts.userinfo),
        encryption: params.get('encryption') || 'none',
      };
      const flow = params.get('flow');
      if (flow) settings.flow = flow;
      return cleanOutbound({ tag, protocol: 'vless', settings, streamSettings: stream });
    }
    const stream = { network: canonicalNetwork(params.get('type') || 'tcp', 'trojan'), security: params.get('security') || 'tls' };
    applyLinkTransport(stream, params);
    applyLinkTls(stream, params);
    return cleanOutbound({
      tag,
      protocol: 'trojan',
      settings: { address, port, password: decodeMaybe(parts.userinfo) },
      streamSettings: stream,
    });
  }
  function importLink() {
    const ob = parseOutboundLink(val('rwPeLinkInput').trim());
    if (!ob) { alert('Не удалось разобрать ссылку'); return; }
    ob.tag = uniqueTag(ob.tag, config.outbounds);
    config.outbounds.push(ob);
    document.getElementById('rwPeLinkModal').classList.remove('is-open');
    document.getElementById('rwPeLinkInput').value = '';
    document.getElementById('rwPeLinkTag').value = '';
    renderAll();
  }

  function closeRoutadminModal() {
    document.getElementById('rwPeRoutadminModal')?.classList.remove('is-open');
  }

  function importRoutadminOutbound(uri, tag) {
    const ob = parseOutboundLink(uri);
    if (!ob) { alert('Не удалось собрать исходящий ROUTADMIN'); return; }
    ob.tag = uniqueTag(tag || ob.tag, config.outbounds);
    config.outbounds.push(ob);
    closeRoutadminModal();
    renderAll();
  }

  async function openRoutadminModal() {
    const modal = document.getElementById('rwPeRoutadminModal');
    const hint = document.getElementById('rwPeRoutadminHint');
    const list = document.getElementById('rwPeRoutadminList');
    if (!modal) return;
    modal.classList.add('is-open');
    if (hint) hint.textContent = 'Загрузка…';
    if (list) list.innerHTML = '';
    try {
      const resp = await fetch(`${cleanPath}/api/remnawave/routadmin`, { credentials: 'same-origin' });
      const data = await resp.json();
      if (!data || data.ok === false) throw new Error(data && data.error ? data.error : 'ошибка');
      const nodes = Array.isArray(data.nodes) ? data.nodes : [];
      if (!data.client || !data.client.ok) {
        if (hint) hint.textContent = 'ROUTADMIN не настроен: укажите ID клиента в Remnawave → Настройки → ROUTADMIN.';
        return;
      }
      if (!nodes.length) {
        if (hint) hint.textContent = 'Нет нод с профилем ROUTADMIN и обоими инбаундами.';
        return;
      }
      if (hint) hint.textContent = 'Выберите ноду и инбаунд. Тег исходящего — внутреннее имя ноды.';
      if (!list) return;
      list.innerHTML = nodes.map((n, i) => {
        const name = String(n.name || 'NODE').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
        const addr = String(n.address || '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
        return `<div class="tw-surface rounded-xl p-3 flex items-center justify-between gap-3 flex-wrap" data-rta-i="${i}">`
          + `<div class="min-w-0"><div class="text-[13px] font-semibold">${name}</div>`
          + `<div class="text-[11px] tw-text-subtle2 font-mono">${addr}</div></div>`
          + `<div class="flex gap-2">`
          + `<button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-rta-kind="vless" ${n.has_vless ? '' : 'disabled'}>VLESS</button>`
          + `<button type="button" class="tw-btn tw-btn-secondary tw-btn-sm" data-rta-kind="ss" ${n.has_ss ? '' : 'disabled'}>SS</button>`
          + `</div></div>`;
      }).join('');
      list.querySelectorAll('[data-rta-kind]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const wrap = btn.closest('[data-rta-i]');
          const i = wrap ? Number(wrap.getAttribute('data-rta-i')) : -1;
          const node = nodes[i];
          if (!node) return;
          const kind = btn.getAttribute('data-rta-kind');
          const uri = kind === 'ss' ? node.ss_uri : node.vless_uri;
          importRoutadminOutbound(uri, node.name);
        });
      });
    } catch (e) {
      if (hint) hint.textContent = 'Не удалось загрузить ROUTADMIN: ' + (e && e.message ? e.message : e);
    }
  }

  function applyJsonToGui(opts = {}) {
    const errEl = document.getElementById('rwPeJsonError');
    try {
      // JSON применяем как написано: пользователь правил его вручную и ждёт
      // ровно того, что ввёл.
      config = stripUnmodeledTopLevel(ensureConfigStructure(JSON.parse(jsonEditorValue())));
      errEl.style.display = 'none';
      jsonDirty = false;
      renderAll();
      setJsonStatus('синхронизировано с формой');
      return true;
    } catch (e) {
      errEl.textContent = 'JSON: ' + e.message;
      // Пока пользователь ещё печатает, незакрытая скобка — норма: пишем
      // статус, но не мигаем красным блоком под редактором.
      errEl.style.display = opts.silent ? 'none' : '';
      setJsonStatus('JSON не разобран — форма не обновлена', true);
      return false;
    }
  }

  function showToast(msg, isError) {
    if (isError) { alert(msg); return; }
    const el = document.createElement('div');
    el.className = 'fixed bottom-4 right-4 z-[300] px-4 py-2 rounded-lg text-[13px] shadow-lg';
    el.style.cssText = 'background:#10b981;color:#fff';
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 2800);
  }

  async function saveProfile() {
    const btn = document.getElementById('rwPeSaveBtn');
    const name = document.getElementById('rwPeName').value.trim();
    const localSaveUrl = root.dataset.saveUrl || '';
    if (!localSaveUrl && (!name || name.length < 2 || name.length > 30 || !/^[A-Za-z0-9_\s-]+$/.test(name))) {
      alert('Имя: 2–30 символов, латиница, цифры, пробел, _ и -'); return;
    }
    // Набранный вручную JSON мог ещё не примениться (debounce): сохраняем
    // именно то, что человек видит на экране, а не прежний конфиг.
    if (!flushJsonToConfig()) {
      alert('JSON во вкладке «JSON» не разобран. Исправьте его или отмените правки — иначе сохранится прежний конфиг.');
      return;
    }
    const cleaned = buildConfigJson();
    const issues = validateConfig(cleaned);
    if (issues.length) {
      alert('Перед сохранением исправьте:\n\n' + issues.slice(0, 12).join('\n') + (issues.length > 12 ? `\n…и ещё ${issues.length - 12}` : ''));
      return;
    }
    if (isDirty() && localStorage.getItem(DIFF_SKIP_KEY) !== '1') {
      if (!(await openDiffModal('save', cleaned))) return;
    }
    const body = { name, config: cleaned };
    btn.disabled = true;
    if (localSaveUrl) {
      try {
        const resp = await fetch(localSaveUrl, { method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ config: cleaned }) });
        const data = await resp.json();
        if (!data.ok) throw new Error(data.error || 'Ошибка сохранения');
        config = cleaned;
        renderAll();
        captureBaseline();
        const warnings = data.links?.warnings || [];
        if (data.applied === false) {
          alert(`Профиль сохранён, но на ноде не применён:\n${data.apply_message || ''}`);
        } else if (warnings.length) {
          alert(`Профиль сохранён${data.applied ? ' и применён' : ''}. Ссылки:\n\n${warnings.join('\n')}`);
        } else {
          showToast(data.applied ? 'Профиль сохранён и применён на ноде' : 'Профиль сохранён');
        }
      } catch (e) { alert(e.message || String(e)); }
      finally { btn.disabled = false; }
      return;
    }
    try {
      const url = MODE === 'new' ? `${cleanPath}/api/remnawave/profiles` : `${cleanPath}/api/remnawave/profiles/${PROFILE_UUID}`;
      const resp = await fetch(url, { method: MODE === 'new' ? 'POST' : 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      const data = await resp.json();
      if (!data.ok) throw new Error(data.error || 'Ошибка сохранения');
      config = cleaned;
      renderAll();
      // Сохранённое становится новой точкой отсчёта — иначе страница
      // продолжала бы утверждать, что есть несохранённые изменения
      captureBaseline();
      showToast('Профиль сохранён');
      if (MODE === 'new' && data.profile?.uuid) window.location.href = `${cleanPath}/remnawave/profiles/${data.profile.uuid}/edit`;
    } catch (e) { alert(e.message || String(e)); }
    finally { btn.disabled = false; }
  }

  function bindTabs() {
    document.querySelectorAll('#rwPeTabs .rw-pe-tab').forEach(tab => {
      tab.addEventListener('click', () => {
        const id = tab.dataset.tab;
        // Уходим с вкладки JSON — сразу применяем набранное, иначе форма
        // покажет прежний конфиг и перетрёт правки
        if (jsonDirty && id !== 'json') flushJsonToConfig();
        document.querySelectorAll('#rwPeTabs .rw-pe-tab').forEach(t => t.classList.toggle('is-active', t === tab));
        document.querySelectorAll('.rw-pe-pane').forEach(p => p.classList.toggle('is-active', p.dataset.pane === id));
        if (id === 'json') {
          updateJsonEditor();
          jsonEd?.upgrade();
        }
        if (jsonEd) setTimeout(() => jsonEd.refresh(), 50);
      });
    });
  }

  function bindEvents() {
    document.addEventListener('click', e => {
      const btn = e.target.closest('[data-json-sample]');
      if (!btn) return;
      e.preventDefault();
      insertJsonSample(btn.dataset.jsonSample);
    });
    document.querySelectorAll('[data-dns-view]').forEach(btn => btn.addEventListener('click', () => setDnsView(btn.dataset.dnsView)));
    document.getElementById('rwPeDnsJson')?.addEventListener('input', onDnsJsonInput);
    document.getElementById('rwPeSaveBtn').addEventListener('click', saveProfile);
    document.getElementById('rwPeDiscardBtn')?.addEventListener('click', discardChanges);
    document.getElementById('rwPeName')?.addEventListener('input', updateDirtyState);
    window.addEventListener('beforeunload', e => {
      if (!isDirty()) return;
      e.preventDefault();
      e.returnValue = '';
    });
    ['rwPeLogLevel', 'rwPeDomainStrategy'].forEach(id => document.getElementById(id)?.addEventListener('change', () => { syncGeneralToConfig(); updateJsonEditor(); }));
    ['rwPeLogError', 'rwPeLogAccess'].forEach(id => document.getElementById(id)?.addEventListener('input', () => { syncGeneralToConfig(); updateJsonEditor(); updateDirtyState(); }));
    document.getElementById('rwPeDnsEnabled')?.addEventListener('change', e => {
      document.getElementById('rwPeDnsBody').style.display = e.target.checked ? '' : 'none';
      document.getElementById('rwPeDnsOffHint').style.display = e.target.checked ? 'none' : '';
      syncGeneralToConfig(); updateJsonEditor();
      if (e.target.checked && dnsView === 'json') document.getElementById('rwPeDnsJson').value = dnsJsonText();
    });
    DNS_FORM_IDS.forEach(id => {
      const el = document.getElementById(id);
      if (!el) return;
      const onDns = () => { syncGeneralToConfig(); updateJsonEditor(); updateDirtyState(); };
      el.addEventListener('input', onDns);
      if (el.tagName === 'SELECT' || el.type === 'checkbox') el.addEventListener('change', onDns);
    });
    document.getElementById('rwPeDnsAddServer')?.addEventListener('click', () => {
      const ta = document.getElementById('rwPeDnsServers');
      if (!ta) return;
      const sample = JSON.stringify({ address: '8.8.8.8', port: 53, domains: ['geosite:google'], skipFallback: true });
      ta.value = (ta.value.trim() ? ta.value.replace(/\s+$/, '') + '\n' : '') + sample;
      ta.dispatchEvent(new Event('input'));
    });

    document.querySelectorAll('[data-preset]').forEach(btn => btn.addEventListener('click', async () => {
      const ib = INBOUND_PRESETS[btn.dataset.preset]; if (!ib) return;
      btn.disabled = true;
      try {
        const c = await seedInboundFromPreset(ib);
        c.tag = uniqueTag(c.tag, config.inbounds);
        config.inbounds.push(c); renderAll();
      } finally { btn.disabled = false; }
    }));
    document.getElementById('rwPeInboundAdd')?.addEventListener('click', async () => {
      const btn = document.getElementById('rwPeInboundAdd');
      if (btn) btn.disabled = true;
      try {
        const c = await seedInboundFromPreset(INBOUND_PRESETS.vless_reality);
        c.tag = uniqueTag('VLESS', config.inbounds);
        config.inbounds.push(c); renderAll(); editInbound(config.inbounds.length - 1);
      } finally { if (btn) btn.disabled = false; }
    });
    document.getElementById('rwPeInboundTbody')?.addEventListener('click', e => {
      const edit = e.target.closest('[data-in-edit]');
      const clone = e.target.closest('[data-in-clone]');
      const del = e.target.closest('[data-in-del]');
      if (edit) editInbound(+edit.dataset.inEdit);
      if (clone) cloneInbound(+clone.dataset.inClone);
      if (del && confirm('Удалить инбаунд?')) { config.inbounds.splice(+del.dataset.inDel, 1); renderAll(); }
      const up = e.target.closest('[data-in-up]'), down = e.target.closest('[data-in-down]');
      if (up) moveListItem(config.inbounds, +up.dataset.inUp, +up.dataset.inUp - 1);
      if (down) moveListItem(config.inbounds, +down.dataset.inDown, +down.dataset.inDown + 1);
    });

    document.querySelectorAll('[data-out-preset]').forEach(btn => btn.addEventListener('click', () => {
      const ob = OUTBOUND_PRESETS[btn.dataset.outPreset]; if (!ob) return;
      const c = deepClone(ob); c.tag = uniqueTag(c.tag, config.outbounds);
      config.outbounds.push(c); renderAll();
    }));
    document.getElementById('rwPeOutboundAdd')?.addEventListener('click', () => {
      const c = Core.canonicalOutbound({
        tag: uniqueTag('OUT', config.outbounds),
        protocol: 'vless',
        settings: { address: '', port: 443, id: randomUuid(), encryption: 'none' },
        streamSettings: { network: 'raw', security: 'none' },
      });
      config.outbounds.push(c); renderAll(); editOutbound(config.outbounds.length - 1);
    });
    document.getElementById('rwPeModalBody')?.addEventListener('click', (e) => {
      const help = e.target.closest('[data-geo-help]');
      if (!help) return;
      e.preventDefault();
      openGeoCatalog(help.dataset.geoHelp);
    });
    document.getElementById('rwPeGeoClose')?.addEventListener('click', closeGeoCatalog);
    document.getElementById('rwPeGeoModal')?.addEventListener('click', (e) => {
      if (e.target.id === 'rwPeGeoModal') closeGeoCatalog();
      const tab = e.target.closest('[data-geo-tab]');
      if (tab) {
        geoTab = tab.dataset.geoTab;
        document.querySelectorAll('[data-geo-tab]').forEach(btn => {
          btn.classList.toggle('is-active', btn.dataset.geoTab === geoTab);
        });
        paintGeoCatalog();
        return;
      }
      const insert = e.target.closest('[data-geo-insert]');
      if (insert) insertGeoToken(geoTab, insert.dataset.geoInsert);
      const copy = e.target.closest('[data-geo-copy]');
      if (copy) copyGeoToken(copy.dataset.geoCopy);
    });
    document.getElementById('rwPeGeoSearch')?.addEventListener('input', paintGeoCatalog);
    document.getElementById('rwPeOutboundImport')?.addEventListener('click', () => document.getElementById('rwPeLinkModal').classList.add('is-open'));
    document.getElementById('rwPeOutboundRoutadmin')?.addEventListener('click', openRoutadminModal);
    document.getElementById('rwPeRoutadminModalClose')?.addEventListener('click', closeRoutadminModal);
    document.getElementById('rwPeRoutadminCancel')?.addEventListener('click', closeRoutadminModal);
    document.getElementById('rwPeOutboundWarp')?.addEventListener('click', addWarpOutbound);
    document.getElementById('rwPeOutboundCheckAll')?.addEventListener('click', () => {
      runOutboundCheck((config.outbounds || []).map((_, i) => i));
    });
    document.getElementById('rwPeCheckVia')?.addEventListener('change', e => {
      localStorage.setItem(CHECK_VIA_STORAGE, e.target.value || '');
      renderOutbounds();
    });
    document.getElementById('rwPeCheckWhere')?.addEventListener('change', e => {
      localStorage.setItem(CHECK_WHERE_STORAGE, e.target.value || '0');
      renderOutbounds();
    });
    loadOutboundCheckers();
    document.getElementById('rwPeOutboundPia')?.addEventListener('click', openPiaModal);
    document.getElementById('rwPeOutboundPiaRefresh')?.addEventListener('click', piaRefreshAll);
    document.getElementById('rwPePiaClose')?.addEventListener('click', closePiaModal);
    document.getElementById('rwPePiaModal')?.addEventListener('click', (e) => {
      if (e.target.id === 'rwPePiaModal') closePiaModal();
    });
    document.getElementById('rwPeOutboundTbody')?.addEventListener('click', e => {
      const edit = e.target.closest('[data-out-edit]'), del = e.target.closest('[data-out-del]');
      const check = e.target.closest('[data-out-check]');
      if (check) runOutboundCheck([+check.dataset.outCheck]);
      if (edit) editOutbound(+edit.dataset.outEdit);
      if (del && confirm('Удалить аутбаунд?')) { config.outbounds.splice(+del.dataset.outDel, 1); renderAll(); }
      const up = e.target.closest('[data-out-up]'), down = e.target.closest('[data-out-down]');
      if (up) moveListItem(config.outbounds, +up.dataset.outUp, +up.dataset.outUp - 1);
      if (down) moveListItem(config.outbounds, +down.dataset.outDown, +down.dataset.outDown + 1);
    });

    document.querySelectorAll('[data-rule-preset]').forEach(btn => btn.addEventListener('click', () => {
      const p = RULE_PRESETS[btn.dataset.rulePreset];
      if (p) {
        const items = Array.isArray(p) ? p : [p];
        items.forEach(r => config.routing.rules.push(deepClone(r)));
        renderAll();
      }
    }));
    document.getElementById('rwPeRuleAdd')?.addEventListener('click', () => {
      config.routing.rules.push({ type: 'field', outboundTag: config.outbounds[0]?.tag || 'DIRECT' });
      renderAll(); editRule(config.routing.rules.length - 1);
    });
    document.getElementById('rwPeRuleTbody')?.addEventListener('click', e => {
      const up = e.target.closest('[data-rule-up]'), down = e.target.closest('[data-rule-down]');
      const edit = e.target.closest('[data-rule-edit]'), del = e.target.closest('[data-rule-del]');
      if (up) moveRule(+up.dataset.ruleUp, +up.dataset.ruleUp - 1);
      if (down) moveRule(+down.dataset.ruleDown, +down.dataset.ruleDown + 1);
      if (edit) editRule(+edit.dataset.ruleEdit);
      if (del && confirm('Удалить правило?')) { config.routing.rules.splice(+del.dataset.ruleDel, 1); renderAll(); }
    });

    document.getElementById('rwPeBalancerAdd')?.addEventListener('click', () => {
      editBalancer((config.routing.balancers || []).length);
    });
    document.getElementById('rwPeObservationEdit')?.addEventListener('click', editObservation);
    document.getElementById('rwPeBalancerTbody')?.addEventListener('click', e => {
      const edit = e.target.closest('[data-bal-edit]'), del = e.target.closest('[data-bal-del]');
      if (edit) editBalancer(+edit.dataset.balEdit);
      if (del) {
        const i = +del.dataset.balDel;
        const tag = config.routing.balancers?.[i]?.tag;
        const used = (config.routing.rules || []).filter(r => r.balancerTag === tag).length;
        const msg = used
          ? `Балансировщик «${tag}» используется в правилах: ${used}. Они останутся без цели — их нужно будет поправить. Удалить?`
          : 'Удалить балансировщик?';
        if (confirm(msg)) {
          config.routing.balancers.splice(i, 1);
          if (!config.routing.balancers.length) delete config.routing.balancers;
          renderAll();
        }
      }
    });

    document.getElementById('rwPeJsonFormat')?.addEventListener('click', () => {
      try {
        const f = JSON.stringify(JSON.parse(jsonEditorValue()), null, 2);
        if (jsonEd) jsonEd.setValue(f); else document.getElementById('rwPeJsonTextarea').value = f;
        applyJsonToGui();
      } catch (e) { document.getElementById('rwPeJsonError').textContent = e.message; document.getElementById('rwPeJsonError').style.display = ''; }
    });
    // textarea-фолбэк, когда CodeMirror не поднялся
    document.getElementById('rwPeJsonTextarea')?.addEventListener('input', onJsonInput);

    document.getElementById('rwPeModalClose')?.addEventListener('click', closeModal);
    document.getElementById('rwPeModalCancel')?.addEventListener('click', closeModal);
    document.getElementById('rwPeModalSave')?.addEventListener('click', applyModal);
    document.getElementById('rwPeLinkModalClose')?.addEventListener('click', () => document.getElementById('rwPeLinkModal').classList.remove('is-open'));
    document.getElementById('rwPeLinkCancel')?.addEventListener('click', () => document.getElementById('rwPeLinkModal').classList.remove('is-open'));
    document.getElementById('rwPeLinkImport')?.addEventListener('click', importLink);
  }

  const ENGINE_LABELS = { monaco: 'Monaco', codemirror: 'CodeMirror', textarea: 'Текст' };
  function initJsonEditor() {
    const ta = document.getElementById('rwPeJsonTextarea');
    const host = document.getElementById('rwPeJsonHost');
    if (!ta || !host || !window.RwJsonCodeEditor) return;
    const engine = document.getElementById('rwPeJsonEngine');
    const fsBtn = host.querySelector('[data-json-tool="fullscreen"]');
    writingJson = true;
    try {
      jsonEd = window.RwJsonCodeEditor.create({
        textarea: ta,
        host,
        onChange: () => {
          document.getElementById('rwPeJsonError').style.display = 'none';
          onJsonInput();
        },
        onUpgrade: kind => { if (engine) engine.textContent = ENGINE_LABELS[kind] || kind; },
        onFullscreen: on => {
          if (!fsBtn) return;
          fsBtn.title = on ? 'Выйти из полного экрана (Esc)' : 'Полный экран (Esc — выйти)';
          fsBtn.innerHTML = `<i data-lucide="${on ? 'minimize-2' : 'maximize-2'}" class="w-3.5 h-3.5"></i>`;
          refreshIcons();
        },
      });
    } finally {
      writingJson = false;
    }
    if (engine) engine.textContent = ENGINE_LABELS[jsonEd.kind] || jsonEd.kind;
    host.querySelector('.rw-json-tools')?.addEventListener('click', e => {
      const tool = e.target.closest('[data-json-tool]')?.dataset.jsonTool;
      if (tool === 'find') jsonEd.find();
      else if (tool === 'fold') jsonEd.foldAll(true);
      else if (tool === 'unfold') jsonEd.foldAll(false);
      else if (tool === 'fullscreen') jsonEd.toggleFullscreen();
    });
    document.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || !host.classList.contains('is-fullscreen')) return;
      // Esc сначала закрывает поиск внутри редактора
      if (host.querySelector('.find-widget.visible, .CodeMirror-dialog')) return;
      jsonEd.toggleFullscreen(false);
    });
  }

  /* ── «Что изменилось»: сравнение с сохранённой версией ── */
  const DIFF_SKIP_KEY = 'rwPeDiffSkip';
  let diffHandle = null;
  let diffResolve = null;
  function closeDiffModal(result) {
    document.getElementById('rwPeDiffModal').classList.remove('is-open');
    diffHandle?.dispose();
    diffHandle = null;
    const done = diffResolve;
    diffResolve = null;
    if (done) done(!!result);
  }
  // mode 'save' — с кнопкой «Сохранить», resolve(true) при подтверждении
  async function openDiffModal(mode, modifiedConfig) {
    const modal = document.getElementById('rwPeDiffModal');
    const body = document.getElementById('rwPeDiffBody');
    const summary = document.getElementById('rwPeDiffSummary');
    const isSave = mode === 'save';
    document.getElementById('rwPeDiffConfirm').style.display = isSave ? '' : 'none';
    document.getElementById('rwPeDiffSkipWrap').style.display = isSave ? '' : 'none';
    document.getElementById('rwPeDiffCancel').textContent = isSave ? 'Отмена' : 'Закрыть';
    document.getElementById('rwPeDiffSkip').checked = localStorage.getItem(DIFF_SKIP_KEY) === '1';
    const original = baselineJson === null ? '' : JSON.stringify(JSON.parse(baselineJson), null, 2);
    const modified = JSON.stringify(modifiedConfig, null, 2);
    summary.textContent = 'Сравниваю…';
    modal.classList.add('is-open');
    refreshIcons();
    const result = new Promise(resolve => { diffResolve = resolve; });
    diffHandle?.dispose();
    const handle = await window.RwJsonCodeEditor.openDiff({ container: body, original, modified });
    if (!modal.classList.contains('is-open')) { handle.dispose(); return result; }
    diffHandle = handle;
    const { added, removed } = handle.stats;
    const nameChanged = (document.getElementById('rwPeName')?.value || '').trim() !== baselineName;
    summary.textContent = added || removed
      ? `+${added} / −${removed} строк${nameChanged ? ' · изменено имя профиля' : ''}`
      : (nameChanged ? 'Конфиг не изменился, изменено только имя профиля' : 'Конфиг не изменился');
    if (!added && !removed) body.innerHTML = '<div class="rw-diff-empty">Отличий от сохранённой версии нет.</div>';
    return result;
  }
  function bindDiffModal() {
    document.getElementById('rwPeDiffClose')?.addEventListener('click', () => closeDiffModal(false));
    document.getElementById('rwPeDiffCancel')?.addEventListener('click', () => closeDiffModal(false));
    document.getElementById('rwPeDiffConfirm')?.addEventListener('click', () => {
      if (document.getElementById('rwPeDiffSkip').checked) localStorage.setItem(DIFF_SKIP_KEY, '1');
      else localStorage.removeItem(DIFF_SKIP_KEY);
      closeDiffModal(true);
    });
    document.getElementById('rwPeDiffModal')?.addEventListener('click', e => {
      if (e.target.id === 'rwPeDiffModal') closeDiffModal(false);
    });
    document.addEventListener('keydown', e => {
      if (e.key === 'Escape' && document.getElementById('rwPeDiffModal')?.classList.contains('is-open')) closeDiffModal(false);
    });
    document.getElementById('rwPeJsonDiff')?.addEventListener('click', () => {
      if (!flushJsonToConfig()) {
        alert('JSON не разобран — исправьте ошибку, чтобы сравнить.');
        return;
      }
      openDiffModal('view', buildConfigJson());
    });
  }

  async function loadWildcardCerts() {
    const url = root.dataset.wildcardUrl;
    if (!url) return;
    try {
      const resp = await fetch(url, { credentials: 'same-origin' });
      const data = await resp.json().catch(() => ({}));
      if (resp.ok && data.ok && Array.isArray(data.certs)) wildcardCerts = data.certs;
    } catch (_) {}
  }

  async function init() {
    await loadWildcardCerts();
    loadInitialConfig(); bindTabs(); bindEvents(); bindRuleDragDrop(); initJsonEditor(); bindDiffModal();
    bindTableDragDrop('rwPeInboundTbody', () => config.inbounds);
    bindTableDragDrop('rwPeOutboundTbody', () => config.outbounds);
    renderAll(); captureBaseline(); refreshIcons();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
