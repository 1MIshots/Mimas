/**
 * Справка: Remnawave Base URL.
 */
(function (R) {
  R.remnawave_base_url = {
    title: 'Base URL',
    body:
      '<p>Адрес панели Remnawave <strong>без</strong> пути к API — только схема, домен и порт.</p>' +
      '<p><strong>Примеры:</strong></p>' +
      '<ul>' +
      '<li>Панель на внешнем reverse-proxy: <code class="tw-kbd">https://rem.panel.ru</code> — обязательно <code>https://</code>.</li>' +
      '<li>Панель на том же сервере, что и бот (локально): <code class="tw-kbd">http://REDACTED_CONFIG_VALUE:3000</code>.</li>' +
      '</ul>' +
      '<p>Не добавляйте <code>/api</code> и слэш в конце. Проверьте, что URL открывается из окружения, где работает бот.</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
