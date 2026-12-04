/**
 * Справка: VAPID Subject для PWA push.
 */
(function (R) {
  R.pwa_vapid_subject = {
    title: 'VAPID Subject',
    body:
      '<p>Контактный идентификатор приложения для push-сервисов браузера (Apple, Google, Mozilla).</p>' +
      '<p><strong>Рекомендуется</strong> указать домен админки в формате ' +
      '<code class="tw-kbd">https://panel.bot.ru</code> — <strong>без слэша</strong> в конце.</p>' +
      '<p>Также допустимы:</p>' +
      '<ul>' +
      '<li><code class="tw-kbd">mailto:redacted@example.invalid</code></li>' +
      '<li>любой публичный <code class="tw-kbd">https://</code>-URL</li>' +
      '</ul>' +
      '<p><strong>Apple (iPhone / Safari)</strong> строго проверяет subject: невалидное значение даёт ' +
      '<code class="tw-kbd">403 BadJwtToken</code>.</p>' +
      '<p>Не используйте локальные домены (<code>.local</code>, <code>localhost</code>) — push не дойдёт до устройства.</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
