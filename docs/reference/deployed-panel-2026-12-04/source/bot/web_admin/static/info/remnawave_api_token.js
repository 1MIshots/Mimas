/**
 * Справка: Remnawave API Token.
 */
(function (R) {
  R.remnawave_api_token = {
    title: 'API Token',
    body:
      '<p>JWT-токен для запросов бота к API панели Remnawave.</p>' +
      '<p>Настройка переехала в <code>nano /root/bot/.env</code>. Админка токен не показывает и не сохраняет.</p>' +
      '<p>Пример: <code>REDACTED_SECRET_VALUE</code></p>' +
      '<p>Если раньше токен был указан в БД — он продолжит работу. Чтобы изменить, заполните его в <code>.env</code> и перезапустите бот, админку и xuiweb.</p>' +
      '<p><strong>Как получить:</strong> панель Remnawave → Настройки → API токены → создать токен с полными правами.</p>' +
      '<p>Без токена не работают синхронизация пользователей, IP Control, балансировка и опрос нод.</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
