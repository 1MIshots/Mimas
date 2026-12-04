/**
 * Справка: коэффициент допуска HWID Control.
 */
(function (R) {
  R.hwid_control_tolerance = {
    title: 'Коэффициент допуска',
    body:
      '<p>Нарушение определяется так:</p>' +
      '<ul>' +
      '<li>коэффициент <code>1.0</code> — строго: <strong>≥ мин. аккаунтов</strong> на одном HWID ' +
      '(мин. <code>2</code> → уже <strong>2 аккаунта</strong> = нарушение);</li>' +
      '<li>коэффициент <code>&gt; 1</code> — допуск: аккаунтов <strong>больше</strong> ' +
      '<code>мин × коэффициент</code>.</li>' +
      '</ul>' +
      '<p><strong>Примеры.</strong></p>' +
      '<ul>' +
      '<li>мин. <code>2</code>, коэфф. <code>1.0</code> → <strong>2+ аккаунта</strong> на HWID = нарушение.</li>' +
      '<li>мин. <code>2</code>, коэфф. <code>1.5</code> → порог <code>3</code> → ' +
      '<strong>4 аккаунта</strong> = нарушение.</li>' +
      '<li>мин. <code>3</code>, коэфф. <code>2.0</code> → порог <code>6</code> → ' +
      '7 аккаунтов = нарушение.</li>' +
      '</ul>' +
      '<p>Удалённые uuid (есть в devices.db, нет в users) в подсчёт не входят.</p>' +
      '<p><strong>Истёкшие.</strong> Если на HWID все подписки истекли — это не нарушение. ' +
      'Если есть хотя бы одна живая — в порог входят и истёкшие ' +
      '(цепочка «попользовались → истекло → новый аккаунт»).</p>' +
      '<p>Диапазон: <code>1.0–10.0</code>. По умолчанию <code>1.5</code>.</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
