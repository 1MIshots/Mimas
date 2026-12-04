/* Remnawave config profile editor — приведение Xray JSON к актуальному виду без потерь.
   Чистые функции без DOM: их же гоняют тесты в Node. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.RwProfileCore = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const VNEXT_USER_KEYS = ['id', 'flow', 'encryption', 'level', 'email', 'security', 'alterId'];
  const SERVER_PROTOCOLS = new Set(['trojan', 'shadowsocks']);
  const VNEXT_PROTOCOLS = new Set(['vless', 'vmess']);

  function isObj(v) { return !!v && typeof v === 'object' && !Array.isArray(v); }
  function clone(v) { return v === undefined ? undefined : JSON.parse(JSON.stringify(v)); }
  function normalizeProtocol(p) {
    const x = String(p || '').toLowerCase();
    if (x === 'hysteria2' || x === 'hy2') return 'hysteria';
    return x;
  }
  function isNoneHeader(h) {
    if (!isObj(h)) return false;
    const keys = Object.keys(h);
    return keys.every(k => k === 'type') && (!h.type || h.type === 'none');
  }

  /* streamSettings: tcp → raw, tcpSettings → rawSettings, header none не пишем;
     REALITY publicKey → password, show: false не пишем. Остальное не трогаем. */
  function canonicalStream(ss, protocol) {
    if (!isObj(ss)) return ss;
    const out = { ...ss };
    const net = String(out.network || '').toLowerCase();
    if (normalizeProtocol(protocol) === 'hysteria' || net === 'hysteria2') out.network = 'hysteria';
    else if (net === 'tcp' || net === 'raw') out.network = 'raw';
    if ('tcpSettings' in out) {
      if (isObj(out.tcpSettings)) out.rawSettings = { ...out.tcpSettings, ...(isObj(out.rawSettings) ? out.rawSettings : {}) };
      delete out.tcpSettings;
    }
    if (isObj(out.rawSettings)) {
      const raw = { ...out.rawSettings };
      if (isNoneHeader(raw.header)) delete raw.header;
      if (Object.keys(raw).length) out.rawSettings = raw; else delete out.rawSettings;
    }
    if (isObj(out.realitySettings)) {
      const r = { ...out.realitySettings };
      if ('publicKey' in r) {
        if (!r.password) r.password = r.publicKey;
        delete r.publicKey;
      }
      if (r.show === false) delete r.show;
      out.realitySettings = r;
    }
    return out;
  }

  function canonicalInbound(ib) {
    if (!isObj(ib)) return ib;
    const out = { ...ib };
    if (out.protocol) out.protocol = normalizeProtocol(out.protocol);
    if (isObj(out.streamSettings)) out.streamSettings = canonicalStream(out.streamSettings, out.protocol);
    if ('fallbacks' in out) {
      const own = isObj(out.settings) && Array.isArray(out.settings.fallbacks) && out.settings.fallbacks.length;
      if (!own && Array.isArray(out.fallbacks) && out.fallbacks.length) {
        out.settings = { ...(isObj(out.settings) ? out.settings : {}), fallbacks: out.fallbacks };
      }
      delete out.fallbacks;
    }
    return out;
  }

  /* Плоский settings (address/port/id) → стандартный vnext / servers, как пишет Remnawave.
     level/email и прочие поля пользователя переезжают в users[0], а не теряются. */
  function canonicalOutboundSettings(protocol, s) {
    if (!isObj(s)) return s;
    const p = normalizeProtocol(protocol);
    if (VNEXT_PROTOCOLS.has(p)) {
      if (Array.isArray(s.vnext) || !('address' in s || 'id' in s)) return s;
      const rest = { ...s };
      const user = {};
      for (const k of VNEXT_USER_KEYS) {
        if (k in rest) { user[k] = rest[k]; delete rest[k]; }
      }
      if (p === 'vless') {
        if (!('flow' in user)) user.flow = '';
        if (!('level' in user)) user.level = 0;
        if (!user.encryption) user.encryption = 'none';
      }
      const server = { address: rest.address, port: rest.port, users: [user] };
      delete rest.address;
      delete rest.port;
      return { ...rest, vnext: [server] };
    }
    if (SERVER_PROTOCOLS.has(p)) {
      if (Array.isArray(s.servers) || !('address' in s)) return s;
      return { servers: [{ ...s }] };
    }
    return s;
  }

  function canonicalOutbound(ob) {
    if (!isObj(ob)) return ob;
    const out = { ...ob };
    if (out.protocol) out.protocol = normalizeProtocol(out.protocol);
    if (isObj(out.settings)) out.settings = canonicalOutboundSettings(out.protocol, out.settings);
    if (isObj(out.streamSettings)) out.streamSettings = canonicalStream(out.streamSettings, out.protocol);
    return out;
  }

  function canonicalConfig(c) {
    if (!isObj(c)) return c;
    const out = { ...c };
    if (Array.isArray(out.inbounds)) out.inbounds = out.inbounds.map(canonicalInbound);
    if (Array.isArray(out.outbounds)) out.outbounds = out.outbounds.map(canonicalOutbound);
    return out;
  }

  /* DNS-серверы в текстовом поле: строка — как есть, объект — JSON в одну строку. */
  function dnsServersToText(servers) {
    if (!Array.isArray(servers)) return '';
    return servers.map(s => (typeof s === 'string' ? s : JSON.stringify(s))).join('\n');
  }
  function parseDnsServers(text) {
    const servers = [];
    const errors = [];
    String(text || '').split('\n').forEach((line, i) => {
      const s = line.trim();
      if (!s) return;
      if (s.startsWith('{')) {
        try {
          const v = JSON.parse(s);
          if (isObj(v)) { servers.push(v); return; }
        } catch (_) { /* ниже */ }
        errors.push(`строка ${i + 1}: не JSON-объект`);
        return;
      }
      servers.push(s);
    });
    return { servers, errors };
  }

  return {
    isObj,
    clone,
    normalizeProtocol,
    isNoneHeader,
    canonicalStream,
    canonicalInbound,
    canonicalOutbound,
    canonicalOutboundSettings,
    canonicalConfig,
    dnsServersToText,
    parseDnsServers,
  };
});
