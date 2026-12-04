/**
 * Справка: вкладка «Установка Нод для Новичков» (SSH full_stack).
 */
(function (R) {
  R.rw_node_noob_install = {
    title: 'Установка для новичков',
    body:
      '<p>Профиль, Host и добавление inbound во <strong>внутренний squad</strong> ' +
      'выполняются автоматически.</p>' +
      '<p><strong>Шаблоны с TLS</strong> (VLESS TCP TLS, Hysteria UDP TLS, VLESS WS TLS Cloudflare): ' +
      'перед установкой домен должен быть привязан к VPS — ' +
      'A-запись на IP сервера. Порты <code class="tw-kbd">80</code> и ' +
      '<code class="tw-kbd">443</code> свободны: certbot займёт :80, inbound после установки — :443.</p>' +
      '<p><strong>VLESS WS TLS Cloudflare</strong>: путь WebSocket генерируется случайно. ' +
      'Для выпуска сертификата Cloudflare должен быть в режиме DNS only (серое облако); ' +
      'после установки можно включить прокси (оранжевое облако).</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
