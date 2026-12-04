/**
 * Справка: squad при исчерпании трафика (NO LIMIT+).
 * @see docs/docssite/remnawave.html#nolimit
 */
(function (R) {
  R.remnawave_traffic_exhausted_squad = {
    title: 'Squad при исчерпании трафика',
    body:
      '<p>Безлимитный <strong>внутренний сквад</strong> для режима <strong>NO&nbsp;LIMIT+</strong>.</p>' +
      '<p><strong>Если список пустой</strong> — при исчерпании трафика только уведомление и аналитика, squad не меняется.</p>' +
      '<p><strong>Если сквад выбран</strong> — при вебхуке об исчерпании лимита бот переносит пользователя в этот squad, сбрасывает счётчик и уведомляет клиента. По умолчанию так только после первой оплаты; чекбокс «Вкл No Limit+ при триале» включает ту же логику и на пробном периоде. При продлении или докупке GB возвращается сквад при продлении.</p>' +
      '<p>Выберите сквад из списка Remnawave. Можно добавить несколько — у каждого крестик, чтобы убрать.</p>' +
      '<p><strong>Требования к squad и нодам:</strong></p>' +
      '<ul>' +
      '<li>Создайте отдельный Internal Squad с «безлимитными» нодами.</li>' +
      '<li>У каждой такой ноды в Remnawave установите <strong>коэффициент потребления = 0</strong> — иначе трафик будет продолжать расходоваться.</li>' +
      '</ul>' +
      '<p><a href="https://docs.3xstore.ru/remnawave.html#nolimit" target="_blank" rel="noopener noreferrer">Подробнее: режим NO LIMIT+ в документации</a></p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
