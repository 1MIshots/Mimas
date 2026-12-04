/**
 * Справка: коэффициент допуска IP Control.
 */
(function (R) {
  R.ip_control_tolerance = {
    title: 'Коэффициент допуска',
    body:
      '<p>Нарушение, если число активных IP <strong>больше</strong> ' +
      '<code class="tw-kbd">limit_ip × коэффициент</code>.</p>' +
      '<p><strong>Примеры.</strong></p>' +
      '<ul>' +
      '<li><code>limit_ip = 3</code>, коэфф. <code>1.5</code> → допустимо до <code>4.5</code> → ' +
      '<strong>5 IP</strong> уже нарушение.</li>' +
      '<li><code>limit_ip = 3</code>, коэфф. <code>1.0</code> → строго: <strong>4 IP</strong> = нарушение.</li>' +
      '<li><code>limit_ip = 2</code>, коэфф. <code>2.0</code> → допустимо до <code>4</code> → ' +
      '5 IP = нарушение (удобно, если часть IP — смена мобильной сети).</li>' +
      '</ul>' +
      '<p>Лимит <code>limit_ip</code> берётся из карточки пользователя в боте. Коэффициент не меняет лимит в панели — ' +
      'только порог, после которого пользователь попадает в отчёт или алерт.</p>' +
      '<p>Диапазон: <code>1.0–10.0</code>. По умолчанию <code>1.5</code>.</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
