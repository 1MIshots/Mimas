/**
 * Справка: активное окно IP Control.
 */
(function (R) {
  R.ip_control_active_window = {
    title: 'Активное окно (сек)',
    body:
      '<p>IP считается <strong>активным</strong>, если на ноде Remnawave поле ' +
      '<code class="tw-kbd">lastSeen</code> для этого адреса <strong>не старше</strong> заданного окна.</p>' +
      '<p><strong>Пример.</strong> Окно = <code>300</code> сек (5 мин):</p>' +
      '<ul>' +
      '<li>Клиент заходил с IP <code>203.0.113.10</code> 2 минуты назад → IP <strong>учитывается</strong>.</li>' +
      '<li>Тот же IP был 8 минут назад → <strong>не учитывается</strong> (сессия «остыла»).</li>' +
      '<li>У пользователя <code>limit_ip = 3</code>, в окне видно 4 разных IP → дальше сравнивается с коэффициентом допуска.</li>' +
      '</ul>' +
      '<p>Меньше окно — строже (быстрее «забываются» старые IP). Больше окно — мягче, но дольше держатся «хвосты» с других сетей.</p>' +
      '<p>Диапазон: <code>60–3600</code> сек. По умолчанию <code>300</code> (5 мин).</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
