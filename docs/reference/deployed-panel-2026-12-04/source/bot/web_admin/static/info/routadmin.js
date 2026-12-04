/**
 * Справка: ROUTADMIN — служебный профиль, сквад и ключи с нод.
 */
(function (R) {
  R.routadmin = {
    title: 'ROUTADMIN',
    body:
      '<p>Служебный контур, чтобы собирать <strong>VLESS</strong> и <strong>Shadowsocks</strong> ключи с нод и подставлять их как исходящие в других профилях.</p>' +

      '<p><strong>Что создаётся автоматически</strong> (кнопка «Создать автоматически»):</p>' +
      '<ul>' +
      '<li>Config-профиль <code class="tw-kbd">ROUTADMIN</code> с двумя инбаундами: <code class="tw-kbd">ROUTADMINVS</code> (VLESS Reality, порт 443) и <code class="tw-kbd">ROUTADMINSS</code> (Shadowsocks chacha20, порт 1080).</li>' +
      '<li>Внутренний сквад <code class="tw-kbd">ROUTADMIN</code> — в него сразу вешаются оба инбаунда.</li>' +
      '<li>Пользователь панели <code class="tw-kbd">ROUTADMIN</code> (долгий срок, без лимита трафика) с этим сквадом.</li>' +
      '</ul>' +
      '<p>Ключи Reality генерируются через API панели, не вручную.</p>' +

      '<p><strong>ID клиента Remnawave</strong> — числовой id из панели (не UUID). С этого клиента берутся UUID VLESS и пароль SS для всех ссылок. После создания подставляется id пользователя ROUTADMIN; можно указать другой. При сохранении сквад ROUTADMIN клиенту дописывается.</p>' +
      '<p>Пример: в панели у пользователя ROUTADMIN поле <em>ID</em> = <code class="tw-kbd">12</code> — сюда пишем <code class="tw-kbd">12</code>.</p>' +

      '<p><strong>Карточки нод</strong> появляются только если на ноде:</p>' +
      '<ul>' +
      '<li>привязан профиль <code class="tw-kbd">ROUTADMIN</code>;</li>' +
      '<li>включены <strong>оба</strong> инбаунда (VS + SS).</li>' +
      '</ul>' +
      '<p>Адрес в ключе — <code class="tw-kbd">address</code> ноды из панели, порты из профиля (443 / 1080). Имя после <code class="tw-kbd">#</code> и тег JSON — внутреннее имя ноды.</p>' +

      '<p><strong>Пример ключа VLESS</strong> для ноды <em>🇷🇺 Russia FORNEX 176-213</em>:</p>' +
      '<p><code class="tw-kbd">REDACTED_SUBSCRIPTION_URI Russia FORNEX 176-213</code></p>' +
      '<p><strong>Пример ключа SS:</strong></p>' +
      '<p><code class="tw-kbd">REDACTED_SUBSCRIPTION_URI Russia FORNEX 176-213</code></p>' +
      '<p>Кнопки <em>JSON VLESS</em> / <em>JSON SS</em> копируют исходящий в формате редактора профилей (тег = имя ноды).</p>' +

      '<p><strong>Редактор профилей → Аутбаунды → ROUTADMIN.</strong> Если вкладка настроена и есть ноды — выбираете ноду и протокол (VLESS или SS). В текущий профиль добавляется исходящий с тегом = внутреннее имя ноды. Так можно собрать routing через чужие ноды ROUTADMIN.</p>' +

      '<p>Ноды на этот профиль сами не переключаются: в панели Remnawave назначьте профиль ROUTADMIN и оба инбаунда, затем обновите вкладку.</p>',
  };
})(window.AdminInfoRegistry = window.AdminInfoRegistry || {});
