# Полный перенос панели подписок: реестр сохранения функций

**Уточнение владельца 2026-12-04:** перенести и объединить с Mimas всю
существующую панель подписок. Предыдущий семиэкранный макет не задаёт
состав продукта и отвергнут как описание полноты. Единственное прямо
согласованное исключение — внешний marketplace/партнёрский API.

**Все функции ниже обязательны для завершённого объединения.** Поэтапная
разработка допустима, но готовность очередного этапа нельзя объявлять полной
заменой панели. Не превращать реестр в список, из которого разработчик сам
выбирает несколько функций. Неизвестная или не поместившаяся в таблицу
существующая возможность по умолчанию также сохраняется.

## Что проверено и чего реестр не доказывает

По сохранённому справочному снимку составлены:

- 92 блока возможностей в 12 группах с указанием исходных файлов;
- полный статический указатель 263 Python-файлов и 3 673 определений функций;
- 602 декларации HTTP-маршрутов, включая вложенные декораторы, `add_url_rule`
  и aiohttp router-вызовы; дубликаты/заглушки и замаскированные пути не скрыты;
- 85 мест запуска/планирования задач и 616 чтений настроек;
- 86 публичных методов текущего RemnawaveManager, с различением пользовательских
  возможностей и служебных `sdk`/`close`.

Это статический реестр, а не 100% подтверждённая карта исполнения или
заявление о завершённой миграции. Сохранены кандидаты, включая неактивные
определения. Факт использования и побочные эффекты проверяются по вызовам
и контрактным сценариям. Новое снятие исходников по прежним SSH-данным не
удалось: сервер отклонил аутентификацию. Свежесть относительно последующих
изменений сервера не подтверждена; реестр основан на уже сохранённом снимке.

В первой обезличенной выгрузке маскирование затронуло и часть обычных строк
(например, некоторые имена настроек). Нельзя восстанавливать такие значения
догадками или использовать эту копию как исполняемую основу. Перед реальным
переносом кода нужна отдельно подготовленная рабочая копия с вынесенными
секретами, сохранёнными бизнес-константами и тестами исходного поведения.

Машинные источники: [каталог](subscription-parity-catalog.json),
[полный указатель исходников](subscription-source-register.json),
[поверхность технического адаптера](subscription-access-backend.json).
Скрипт [построения реестра](tools/build_parity_catalog.py) ничего не импортирует
из панели, не обращается к БД и не выполняет запросы к рабочим сервисам.

## Как читать приёмку

Для каждого ID требуются: исходный сценарий и поля, целевое место,
разрешения/ошибки, результаты на тестовом контуре и отсутствие регрессии
после перезапуска/повтора, где это применимо. Статус всех строк на момент
публикации — **перенос и эквивалентность не реализованы/не проверены**.
Счётчик строк или совпадение имён маршрутов не меняют этот статус.
Существующие дефекты, обходы авторизации и небезопасные команды не обязаны
сохраняться: сохраняется полезная функция с защитами Mimas.

## Главная и аналитика

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-001 | Главная | Итоги клиентов, регистраций, подписок, подключений и быстрые действия; честные пустые/устаревшие состояния | [bot/web_admin/run.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/run.py) |
| SUB-PAR-002 | Ресурсы сервера | CPU/load, память, диск, поток SSE и ручное обновление | [bot/web_admin/core/server_health.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/server_health.py)<br>[bot/web_admin/run.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/run.py) |
| SUB-PAR-003 | Регистрации и когорты | Периоды, источник Telegram/сайт, активные/истёкшие, среднее, пик и временные ряды | [bot/web_admin/routes/analytics.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/analytics.py) |
| SUB-PAR-004 | Трафик и онлайн | Суточные/исторические ряды, топ клиентов, ноды, свежесть, текущий и последний онлайн | [bot/analytics/database.py](../reference/deployed-panel-2026-12-04/source/bot/analytics/database.py)<br>[bot/analytics/data_collector.py](../reference/deployed-panel-2026-12-04/source/bot/analytics/data_collector.py)<br>[bot/web_admin/core/online_status.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/online_status.py) |
| SUB-PAR-005 | Финансовая аналитика | Суммы/валюты/провайдеры, типы продаж, скидки на возвращение и их эффект | [bot/web_admin/routes/analytics.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/analytics.py) |

## Клиенты и полная карточка

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-006 | Список и поиск | Telegram ID, числовой технический ID, UUID, username, email, имя, фильтры, пагинация и сортировка | [bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py) |
| SUB-PAR-007 | Отбор и массовое выделение | Наборы клиентов, выбор на странице, выбранные ID, счётчики и пакетные операции | [bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py)<br>[bot/web_admin/routes/bulk_ops.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/bulk_ops.py) |
| SUB-PAR-008 | Создание и удаление | Создание клиента/доступа, удаление с учётом зависимостей и сохранением результата операции | [bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py)<br>[bot/web_admin/core/user_delete.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/user_delete.py) |
| SUB-PAR-009 | Объединение клиентов | Два источника, предварительный расчёт, выбор сохраняемых данных, сроки/трафик/рефералы/платежи/технические идентификаторы | [bot/web_admin/core/user_merge.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/user_merge.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-010 | Полная карточка | Обзор, действия, платежи, сотрудничество, устройства, ключи, IP, Telegram Free; закрепление и обновление | [bot/web_admin/templates/user_details.html](../reference/deployed-panel-2026-12-04/source/bot/web_admin/templates/user_details.html)<br>[bot/web_admin/templates/users.html](../reference/deployed-panel-2026-12-04/source/bot/web_admin/templates/users.html)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-011 | Профиль клиента | Telegram/email, регистрация, источник приглашения, метки и индивидуальные переопределения | [bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-012 | Продлить и уменьшить срок | Изменение оплаченного/ручного срока, актуальный срок, повторяемая операция и техническое применение | [bot/subscription_manager.py](../reference/deployed-panel-2026-12-04/source/bot/subscription_manager.py)<br>[bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py) |
| SUB-PAR-013 | Trial и дополнительный trial | Первичная/дополнительная проба, флаг использования и разрешения; выдача без потери истории | [bot/main.py](../reference/deployed-panel-2026-12-04/source/bot/main.py)<br>[bot/src/subscription_handlers.py](../reference/deployed-panel-2026-12-04/source/bot/src/subscription_handlers.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-014 | Лимит устройств вручную | Изменение лимита, семантика 0/безлимита, фактическое число и синхронизация технического ограничения | [bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py)<br>[bot/remnawave_manager.py](../reference/deployed-panel-2026-12-04/source/bot/remnawave_manager.py) |
| SUB-PAR-015 | Трафик вручную | Добавление, уменьшение и сброс использованного трафика; независимость лимита от сброса, история учёта | [bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py)<br>[bot/db_helpers.py](../reference/deployed-panel-2026-12-04/source/bot/db_helpers.py) |
| SUB-PAR-016 | Статус и блокировка | Включение/отключение доступа, блок/разблок, заблокированные списки и их импорт | [bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py)<br>[bot/web_admin/core/block_reasons.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/block_reasons.py) |
| SUB-PAR-017 | Отзыв подписки и ключей | Preflight, сохранение оплаченного состояния, обновление ссылок/учётных данных и точный результат отзыва | [bot/web_admin/core/revoke.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/revoke.py)<br>[bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py) |
| SUB-PAR-018 | Группы доступа | Пресеты при продлении/trial/No Limit+, ручные назначения и состав инбаундов | [bot/subscription_manager.py](../reference/deployed-panel-2026-12-04/source/bot/subscription_manager.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-019 | Ссылки и ключи клиента | Страница/QR/импорт Happ и INCY, кабинет, реферальные/партнёрские ссылки, индивидуальные текстовые ключи | [bot/web_admin/core/user_text_keys.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/user_text_keys.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py)<br>[bot/src/subscription_handlers.py](../reference/deployed-panel-2026-12-04/source/bot/src/subscription_handlers.py) |
| SUB-PAR-020 | Помощь клиенту | Отправка помощи, изображения, шаблоны, контекст клиента и уведомления | [bot/web_admin/core/client_help_sender.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/client_help_sender.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-021 | Журнал обращений подписки | История запросов, фильтры, удаление записей и связь с устройствами/ошибками | [bot/web_admin/routes/users.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/users.py)<br>[bot/devices/database.py](../reference/deployed-panel-2026-12-04/source/bot/devices/database.py) |

## Устройства и IP/HWID

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-022 | Устройства клиента | Модель, ОС/версия, User-Agent/версия приложения, HWID, адрес, первое/последнее обращение и число обращений | [bot/devices/database.py](../reference/deployed-panel-2026-12-04/source/bot/devices/database.py)<br>[bot/xuiweb/device_names/__init__.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/device_names/__init__.py) |
| SUB-PAR-023 | Управление устройствами | Переименование/удаление, корзина, восстановление и очистка; фактическое освобождение лимита | [bot/website/run.py](../reference/deployed-panel-2026-12-04/source/bot/website/run.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py)<br>[bot/devices/database.py](../reference/deployed-panel-2026-12-04/source/bot/devices/database.py) |
| SUB-PAR-024 | Ключи по устройствам | Персональные ключи и их связь с устройством/техническим пользователем без утечки чужих данных | [bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py)<br>[bot/xuiweb/api/device_fetch.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/api/device_fetch.py) |
| SUB-PAR-025 | IP клиента | Связи пользователь/нода/IP, история/онлайн, геоданные и собственные IP проекта | [bot/web_admin/core/ip_control_scanner.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/ip_control_scanner.py)<br>[bot/web_admin/core/project_ips.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/project_ips.py)<br>[bot/web_admin/core/ip_geo_lookup.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/ip_geo_lookup.py) |
| SUB-PAR-026 | IP Control | Ручное/плановое сканирование, окно активности, допуски, нарушения, исключения, журнал запусков и уведомления | [bot/web_admin/routes/ip_control.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/ip_control.py)<br>[bot/web_admin/core/ip_control_journal.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/ip_control_journal.py) |
| SUB-PAR-027 | HWID Control | Поиск между аккаунтами, preview, blocklist/разблок, причины, журналы и расписание | [bot/web_admin/routes/reports.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/reports.py)<br>[bot/web_admin/core/hwid_control_scanner.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/hwid_control_scanner.py) |
| SUB-PAR-028 | Trial HWID abuse | Повторные пробы/мультиаккаунты, настройки допуска и история решений | [bot/xuiweb/abuse/trial_hwid.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/abuse/trial_hwid.py)<br>[bot/web_admin/core/trial_hwid_abuse.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/trial_hwid_abuse.py) |
| SUB-PAR-029 | Отчёты устройств | Статистика устройств, новые/устаревшие, превышения лимита, логи доступа и ошибок клиентов | [bot/web_admin/routes/reports.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/reports.py)<br>[bot/devices/database.py](../reference/deployed-panel-2026-12-04/source/bot/devices/database.py) |

## Тарифы и коммерческие правила

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-030 | Тарифные линейки | Линейки по срокам, уровни устройств/трафика, цены и активность; массовое создание/редактирование | [bot/web_admin/routes/tariffs.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tariffs.py) |
| SUB-PAR-031 | Семь методов в тарифах | YooKassa, Stars, CryptoBot, YooMoney, Platega, Paydex, Wata; покрытие/расхождения и синхронизация строк методов | [bot/web_admin/routes/tariffs.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tariffs.py) |
| SUB-PAR-032 | Терминалы и каналы оплаты | Wata/Wata 2 используют общие тарифы; порядок/доступность способов отличаются для бота и сайта | [bot/payment_methods.py](../reference/deployed-panel-2026-12-04/source/bot/payment_methods.py)<br>[bot/src/pay/wata.py](../reference/deployed-panel-2026-12-04/source/bot/src/pay/wata.py) |
| SUB-PAR-033 | Покупка и продление | Срок, трафик, устройства, согласованный оплаченный снимок; без повторного начисления при callback/retry | [bot/subscription_manager.py](../reference/deployed-panel-2026-12-04/source/bot/subscription_manager.py)<br>[bot/main.py](../reference/deployed-panel-2026-12-04/source/bot/main.py) |
| SUB-PAR-034 | Докупка трафика | Каталог пакетов ГБ и добавление оплаченного трафика как отдельный тип операции | [bot/web_admin/routes/tariffs.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tariffs.py)<br>[bot/main.py](../reference/deployed-panel-2026-12-04/source/bot/main.py) |
| SUB-PAR-035 | Платный апгрейд устройств | Разница слотов × целые оставшиеся дни × цена за слот-день; ceil и минимальный чек; срок не сбрасывается | [bot/src/device_upgrade_service.py](../reference/deployed-panel-2026-12-04/source/bot/src/device_upgrade_service.py) |
| SUB-PAR-036 | Условия апгрейда | Включение продажи, максимальный лимит, минимум дней, безлимит, соответствие линеек каждому лимиту | [bot/src/device_upgrade_service.py](../reference/deployed-panel-2026-12-04/source/bot/src/device_upgrade_service.py)<br>[bot/web_admin/routes/tariffs.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tariffs.py) |
| SUB-PAR-037 | Уменьшение устройств | Разрешение/запрет, нижняя граница по фактическим устройствам и условия доступности; без скрытого сброса срока | [bot/src/device_upgrade_service.py](../reference/deployed-panel-2026-12-04/source/bot/src/device_upgrade_service.py)<br>[bot/website/run.py](../reference/deployed-panel-2026-12-04/source/bot/website/run.py) |
| SUB-PAR-038 | Промокоды | Создание/активация/экспорт, срок/ГБ, лимиты использования, включение и пакетное удаление | [bot/web_admin/routes/promo.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/promo.py)<br>[bot/main.py](../reference/deployed-panel-2026-12-04/source/bot/main.py) |
| SUB-PAR-039 | Скидки возвращения | Настройки/предложение/оплаченная цена/закрытие после успешного возврата и аналитика | [bot/src/return_discount.py](../reference/deployed-panel-2026-12-04/source/bot/src/return_discount.py)<br>[bot/web_admin/routes/analytics.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/analytics.py) |

## Платежи

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-040 | Платёжные адаптеры | Все существующие реализации: YooKassa, YooMoney, Platega, Paydex, Wata/Wata2, Stars, CryptoBot, ручной перевод | [bot/src/pay/__init__.py](../reference/deployed-panel-2026-12-04/source/bot/src/pay/__init__.py)<br>[bot/payment_methods.py](../reference/deployed-panel-2026-12-04/source/bot/payment_methods.py) |
| SUB-PAR-041 | Список и фильтры | Дата/период, клиент, касса/терминал, платёжный инструмент, статус, тип, источник/метаданные | [bot/web_admin/routes/payments.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/payments.py) |
| SUB-PAR-042 | История клиента | Успешные/ошибочные операции, условия покупки, суммы по валютам и ссылка на конкретную операцию | [bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py)<br>[bot/db_helpers.py](../reference/deployed-panel-2026-12-04/source/bot/db_helpers.py) |
| SUB-PAR-043 | Повторная обработка | processing/succeeded, stale payments, recheck YooKassa, retry выдачи и восстановление после сбоя | [bot/src/tasks/stale_payments.py](../reference/deployed-panel-2026-12-04/source/bot/src/tasks/stale_payments.py)<br>[bot/src/tasks/yookassa_recheck.py](../reference/deployed-panel-2026-12-04/source/bot/src/tasks/yookassa_recheck.py)<br>[bot/web_admin/core/payment_retry.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/payment_retry.py) |
| SUB-PAR-044 | Выгрузки и ручные операции | Экспорт, изменение статуса с полномочиями/аудитом и безопасная обработка pending/failed | [bot/web_admin/routes/payments.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/payments.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-045 | Покупки только в приложении | Настройка доступности оплаты, информационный текст/медиа и согласованное поведение бота/кабинета/ClickHide | [bot/main.py](../reference/deployed-panel-2026-12-04/source/bot/main.py)<br>[bot/web_admin/routes/settings.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/settings.py) |

## Сотрудничество — сохраняется

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-046 | Рефералы | Приглашения из бота/сайта, пригласивший, источники, бонусные дни за приглашение и оплату | [bot/src/referral_join_bonus.py](../reference/deployed-panel-2026-12-04/source/bot/src/referral_join_bonus.py)<br>[bot/web_admin/routes/misc.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/misc.py)<br>[bot/db_helpers.py](../reference/deployed-panel-2026-12-04/source/bot/db_helpers.py) |
| SUB-PAR-047 | Денежная партнёрская программа | Процент и наследование настройки, персональное включение кнопки, суммы/начисления и индивидуальные ссылки | [bot/web_admin/routes/partners.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/partners.py)<br>[bot/web_admin/routes/api.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/api.py) |
| SUB-PAR-048 | Статистика и экспорт сотрудничества | Приглашённые, успешные платежи, принесённые деньги, бонусы, начисления и CSV | [bot/web_admin/routes/partners.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/partners.py)<br>[bot/web_admin/routes/misc.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/misc.py) |
| SUB-PAR-049 | Продвижение/акции | Рекламные источники/кампании, переименование, параметры, детали и экспорт эффективности | [bot/web_admin/routes/promotion.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/promotion.py)<br>[bot/web_admin/core/promotion_campaigns.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/promotion_campaigns.py) |

## Telegram Free

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-050 | Льготный доступ после истечения | Состояние, дата истечения, льготное окно, нода, общий/персональный трафик и оставшийся объём | [bot/web_admin/routes/tgfree.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tgfree.py)<br>[bot/web_admin/core/tgfree/service.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/tgfree/service.py) |
| SUB-PAR-051 | Управление клиентом TG Free | Выдача/новый ключ, сброс трафика, персональный лимит с наследованием; различение отсутствия ключа и ошибки | [bot/web_admin/routes/tgfree.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tgfree.py)<br>[bot/web_admin/core/tgfree/store.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/tgfree/store.py) |
| SUB-PAR-052 | Нода TG Free | Установка, запуск/остановка, профиль, firewall, обновление ядра/geo, онлайн и синхронизация | [bot/web_admin/routes/tgfree.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tgfree.py)<br>[bot/web_admin/core/tgfree/sync.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/tgfree/sync.py) |

## Подписки и subpage

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-053 | Страница подписки | Темы, HTML/JSON/URI-ответы, QR, импорт в приложения, инструкция и отправка на TV | [subpage/run.py](../reference/deployed-panel-2026-12-04/source/subpage/run.py)<br>[subpage/templates/subscription.html](../reference/deployed-panel-2026-12-04/source/subpage/templates/subscription.html) |
| SUB-PAR-054 | Персональные поля | Email/TelegramID/UUID/REGTYPE/MagicToken/RMID, кабинет и индивидуальная информация без раскрытия приватных полей | [bot/web_admin/core/subpage_config.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/subpage_config.py)<br>[bot/xuiweb/run.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/run.py) |
| SUB-PAR-055 | Профили приложений | Раздельные заголовки/тексты/параметры для Happ, INCY и v2RayTun, ссылки установки по ОС | [bot/web_admin/core/subpage_config.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/subpage_config.py)<br>[subpage/run.py](../reference/deployed-panel-2026-12-04/source/subpage/run.py) |
| SUB-PAR-056 | Настройки без env-правок | Основная информация, примечания, ссылки приложений, HTTP-заголовки, Info клиента, Custom; обновление без рестарта | [bot/web_admin/routes/settings.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/settings.py)<br>[bot/web_admin/core/subpage_config.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/subpage_config.py) |
| SUB-PAR-057 | Доступность клиентам | Обязательный X-HWID, allowlist User-Agent, копирование ключей, платформенные теги PC/MOBILE/ROUTER/TV | [subpage/run.py](../reference/deployed-panel-2026-12-04/source/subpage/run.py)<br>[bot/web_admin/core/subpage_config.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/subpage_config.py) |
| SUB-PAR-058 | HWID и состояния выдачи | Активна/истекла/заблокирована/лимит устройств/нарушение; нельзя выдавать конфиг вопреки этим ограничениям | [bot/xuiweb/run.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/run.py)<br>[subpage/run.py](../reference/deployed-panel-2026-12-04/source/subpage/run.py) |
| SUB-PAR-059 | Дополнительные и текстовые ключи | Индивидуальные/глобальные ссылки, расположение и подстановки, фильтрация для клиента | [bot/web_admin/core/user_text_keys.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/user_text_keys.py)<br>[bot/xuiweb/run.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/run.py) |
| SUB-PAR-060 | Xray JSON и балансировка | Форматы по UA, routing/DNS, группы/цепочки, Wi-Fi/LTE, нагрузка, дедупликация и проверяемые шаблоны | [bot/xuiweb/balancer/generator.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/balancer/generator.py)<br>[bot/xuiweb/balancer/transform.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/balancer/transform.py)<br>[bot/xuiweb/dedup/link_dedup.py](../reference/deployed-panel-2026-12-04/source/bot/xuiweb/dedup/link_dedup.py) |
| SUB-PAR-061 | Кэш и защита подписок | TTL/инвалидация, Redis, ограничения частоты, debounce, фильтры IP/UUID и журналирование | [subpage/cache/cache_manager.py](../reference/deployed-panel-2026-12-04/source/subpage/cache/cache_manager.py)<br>[subpage/security/rate_limiter.py](../reference/deployed-panel-2026-12-04/source/subpage/security/rate_limiter.py)<br>[subpage/security/uuid_validator.py](../reference/deployed-panel-2026-12-04/source/subpage/security/uuid_validator.py) |

## Сайт и клиентские каналы

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-062 | Личный кабинет | Подписка, срок, тарифы, оплата, промокоды, трафик, апгрейд/уменьшение устройств, список/корзина устройств | [bot/website/run.py](../reference/deployed-panel-2026-12-04/source/bot/website/run.py) |
| SUB-PAR-063 | Вход и регистрация | Email-коды/magic links, Telegram/OIDC, Google/Yandex, captcha и ограничения отправки/регистрации | [bot/website/run.py](../reference/deployed-panel-2026-12-04/source/bot/website/run.py)<br>[bot/website/telegram_oidc.py](../reference/deployed-panel-2026-12-04/source/bot/website/telegram_oidc.py) |
| SUB-PAR-064 | Белый список email | Домены и быстрые пресеты, включение политики и исключение для уже зарегистрированных пользователей | [bot/website/email_domain_policy.py](../reference/deployed-panel-2026-12-04/source/bot/website/email_domain_policy.py)<br>[bot/web_admin/core/website_cabinet_config.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/website_cabinet_config.py) |
| SUB-PAR-065 | Приложения кабинета | Каталог приложений по ОС, видимость и ссылки импорта/установки, правила для зарегистрированных каналов | [bot/website/cabinet_apps.py](../reference/deployed-panel-2026-12-04/source/bot/website/cabinet_apps.py)<br>[bot/web_admin/core/website_cabinet_config.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/website_cabinet_config.py) |
| SUB-PAR-066 | ClickHide API | Информация аккаунта, auth/portal token, checkout/ticket, список/удаление устройств, лимиты и предпросмотр цены | [clickhide-portal/clickhide_portal.py](../reference/deployed-panel-2026-12-04/source/clickhide-portal/clickhide_portal.py)<br>[bot/website/run.py](../reference/deployed-panel-2026-12-04/source/bot/website/run.py) |
| SUB-PAR-067 | Telegram-бот | Меню, регистрация, проба, покупка, продление, помощь, история, промокоды, устройства, трафик и приглашения | [bot/main.py](../reference/deployed-panel-2026-12-04/source/bot/main.py)<br>[bot/src/subscription_handlers.py](../reference/deployed-panel-2026-12-04/source/bot/src/subscription_handlers.py)<br>[bot/src/device_upgrade_handlers.py](../reference/deployed-panel-2026-12-04/source/bot/src/device_upgrade_handlers.py) |
| SUB-PAR-068 | Проверка канала и обслуживание | Подписка на канал, captcha/защита регистрации, maintenance бота/сайта и честные сообщения | [bot/src/channel_subscription.py](../reference/deployed-panel-2026-12-04/source/bot/src/channel_subscription.py)<br>[bot/src/maintenance/middleware.py](../reference/deployed-panel-2026-12-04/source/bot/src/maintenance/middleware.py)<br>[bot/website/maintenance.py](../reference/deployed-panel-2026-12-04/source/bot/website/maintenance.py) |

## Тексты и уведомления

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-069 | Тексты/подстановки | Настраиваемые тексты бота, клиентские значения, HTML-совместимость, просмотр и безопасная подстановка | [bot/web_admin/routes/settings.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/settings.py)<br>[bot/src/text_setting_vars.py](../reference/deployed-panel-2026-12-04/source/bot/src/text_setting_vars.py)<br>[bot/src/telegram_html.py](../reference/deployed-panel-2026-12-04/source/bot/src/telegram_html.py) |
| SUB-PAR-070 | Кнопки и стили | Меню/порядок/стили/видимость, импорт/экспорт/сброс конфигурации кнопок | [bot/button_registry.py](../reference/deployed-panel-2026-12-04/source/bot/button_registry.py)<br>[bot/web_admin/routes/settings.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/settings.py) |
| SUB-PAR-071 | Рассылки | Шаблоны, изображения/медиа, сегменты получателей, старт/пауза/продолжение, очередь и результаты по получателям | [bot/web_admin/routes/news.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/news.py)<br>[bot/web_admin/core/news_broadcast.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/news_broadcast.py)<br>[bot/web_admin/routes/tasks.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tasks.py) |
| SUB-PAR-072 | Напоминания и trial help | Истечение/срок/трафик, помощь пробным клиентам, расписания и предотвращение повторного уведомления | [bot/src/notifications.py](../reference/deployed-panel-2026-12-04/source/bot/src/notifications.py)<br>[bot/web_admin/core/trial_help_scanner.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/trial_help_scanner.py) |
| SUB-PAR-073 | Админские уведомления | Отдельный бот/темы, события нод и платежей, восстановление тем, ограничения спама | [bot/web_admin/core/notify_bot.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/notify_bot.py)<br>[bot/src/control_alerts_bot.py](../reference/deployed-panel-2026-12-04/source/bot/src/control_alerts_bot.py) |
| SUB-PAR-074 | PWA и push | Установка, offline, push-подписки, VAPID, устройства, события платежей/нод и тест отправки | [bot/web_admin/routes/push.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/push.py)<br>[bot/web_admin/routes/pwa.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/pwa.py)<br>[bot/web_admin/core/push_sender.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/push_sender.py) |
| SUB-PAR-075 | Email/Resend | Письма входа/активации, шаблоны, инструменты Resend, статистика и просмотр результата | [bot/website/email_sender.py](../reference/deployed-panel-2026-12-04/source/bot/website/email_sender.py)<br>[bot/web_admin/routes/resend.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/resend.py) |

## Инструменты и эксплуатация

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-076 | Массовые операции | Компенсация, удаление истёкших/пустых, сброс extra trial, очистка устройств/ошибок платежей и результаты по каждому клиенту | [bot/web_admin/routes/bulk_ops.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/bulk_ops.py)<br>[bot/web_admin/core/bulk_ops.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/bulk_ops.py) |
| SUB-PAR-077 | Задачи | Список, прогресс, детали, управление, возобновление после рестарта и очистка истории | [bot/web_admin/routes/tasks.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/tasks.py)<br>[bot/web_admin/async_db.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/async_db.py) |
| SUB-PAR-078 | Бэкапы | Ручное/автоматическое копирование, настройки/расписание/хранилище; полноценный backup всего объединённого продукта | [bot/web_admin/core/backup_job.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/backup_job.py)<br>[bot/web_admin/routes/settings.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/settings.py)<br>[bot/web_admin/core/s3_uploader.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/s3_uploader.py) |
| SUB-PAR-079 | Сервисы и журналы | Состояния, логи, разрешённые действия и перезапуски процессов; после объединения — соответствующие службы продукта | [bot/web_admin/routes/misc.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/misc.py) |
| SUB-PAR-080 | Обновления и инструкции | Версии, локальная поставка обновлений, инструкции; адаптация к подписанным обновлениям Mimas без потери самой функции | [bot/web_admin/routes/misc.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/misc.py) |
| SUB-PAR-081 | DNS и сертификаты | Cloudflare/Timeweb: зоны/домены/записи, создание/изменение/удаление, индекс привязок и сертификаты | [bot/web_admin/routes/cloudflare_dns.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/cloudflare_dns.py)<br>[bot/web_admin/routes/timeweb_dns.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/timeweb_dns.py)<br>[bot/web_admin/core/ssl_certs.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/ssl_certs.py) |
| SUB-PAR-082 | Диагностика outbound | Проверка доступности выходов, checker-службы и отчёты | [bot/web_admin/core/outbound_check.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/outbound_check.py)<br>[bot/web_admin/routes/outbound_checkers.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/outbound_checkers.py) |
| SUB-PAR-083 | Заметки/журнал действий | Заметки с порядком и изменениями, журнал административных действий и фильтры | [bot/web_admin/routes/notes.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/notes.py)<br>[bot/web_admin/routes/action_log.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/action_log.py) |
| SUB-PAR-084 | Редактор БД и dev tools | Сохранить требуемые административные возможности с новым RBAC/валидацией/аудитом; не переносить произвольный SQL/root как публичную возможность | [bot/web_admin/routes/devtools.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/devtools.py) |
| SUB-PAR-085 | Модераторы и доступ | Нынешние разрешённые разделы модератора, API-токены, сессии, разделение администратора и клиента; сопоставить с RBAC/TOTP Mimas без повышения прав | [bot/web_admin/run.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/run.py)<br>[bot/web_admin/core/api_access_tokens.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/api_access_tokens.py) |

## Технический backend и ноды

| ID | Возможность | Сохраняемое поведение | Где проверять исходник |
|---|---|---|---|
| SUB-PAR-086 | Пользователи технического ядра | Все публичные операции manager: создать/найти/изменить/удалить, сервисные пользователи, идентичность и учётные данные | [bot/remnawave_manager.py](../reference/deployed-panel-2026-12-04/source/bot/remnawave_manager.py) |
| SUB-PAR-087 | Ноды и телеметрия | CRUD, состояние, разрешённые restart/enable/disable, провайдеры/метки/обновление параметров, онлайн/трафик/скорость | [bot/remnawave_manager.py](../reference/deployed-panel-2026-12-04/source/bot/remnawave_manager.py)<br>[bot/web_admin/routes/remnawave.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/remnawave.py) |
| SUB-PAR-088 | Профили и инбаунды | CRUD, ревизии, ноды, runtime JSON, ключи и валидация; Xray/sing-box через Mimas adapter | [bot/remnawave_manager.py](../reference/deployed-panel-2026-12-04/source/bot/remnawave_manager.py)<br>[bot/web_admin/routes/remnawave.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/remnawave.py) |
| SUB-PAR-089 | Группы/хосты/шаблоны | Internal squads, назначение инбаундов, CRUD/bulk/reorder хостов, шаблоны Xray-подписок и балансировочные пулы | [bot/remnawave_manager.py](../reference/deployed-panel-2026-12-04/source/bot/remnawave_manager.py)<br>[bot/web_admin/routes/remnawave.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/remnawave.py) |
| SUB-PAR-090 | Установка/SSH/firewall | Мастер установки, статусы задач, архив нод, синхронизация и сетевые действия с прежними возможностями и защитами Mimas | [bot/web_admin/core/rw_node_ssh_installer.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/rw_node_ssh_installer.py)<br>[bot/web_admin/core/ssh_installer.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/ssh_installer.py)<br>[bot/web_admin/routes/settings.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/settings.py) |
| SUB-PAR-091 | Naive/TUIC/SSH и дополнительные выходы | Существующие установки/профили/ключи и дополнительные подключения, WARP/PIA/routadmin; не исключать по отсутствию в новом макете | [bot/x_ui_manager.py](../reference/deployed-panel-2026-12-04/source/bot/x_ui_manager.py)<br>[bot/web_admin/core/routadmin.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/routadmin.py)<br>[bot/web_admin/core/warp.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/warp.py)<br>[bot/web_admin/core/pia.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/pia.py) |
| SUB-PAR-092 | Миграции и синхронизация | Текущие инструменты миграции, UUID/ID, сверка устройств/трафика, dry-run и сохранение истории при переходе к Mimas | [bot/web_admin/routes/migration.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/routes/migration.py)<br>[bot/web_admin/core/sync.py](../reference/deployed-panel-2026-12-04/source/bot/web_admin/core/sync.py)<br>[bot/db_helpers.py](../reference/deployed-panel-2026-12-04/source/bot/db_helpers.py) |

## Единственное согласованное исключение

Внешний marketplace/партнёрский API: `marketplace_partner_api.py`, связанные
верхнеуровневые `partner_*` API-модули и их внешние контракты. **Не исключены**
денежная партнёрская программа клиента, процент, ссылки, начисления, кнопки,
статистика сотрудничества и рефералы. Не исключён Entitlement API Mimas.

## Условие полноты до отключения старой системы

1. Каждая строка имеет реализацию/проверенное сохранение либо явно принятое
   владельцем изменение. Слова «позже» и «не в макете» не являются исключением.
2. Все остальные исходные обработчики, настройки, шаблоны и задачи также
   сопоставлены; неопознанные строки полного указателя остаются открытой работой.
3. Пройдены сквозные сценарии бота/кабинета/ClickHide/subpage и административных
   действий; ошибки, повторы, права, остановка и восстановление проверены.
4. Нужные протоколы и технические операции реально поддерживаются Mimas.
   Отсутствие capability блокирует переключение соответствующего доступа.
5. Сохранены идентичность, оплаченные права, устройства, ключи, история,
   настройки, персональные переопределения и текущие фоновые задания.
6. Репетиция миграции и полного backup/restore пройдена на отдельной копии;
   старые writer выключаются по согласованному порядку. Рабочий сервер
   остаётся без изменений до отдельного разрешения на переключение.
