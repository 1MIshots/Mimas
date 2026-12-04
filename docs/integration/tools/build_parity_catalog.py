"""Static source coverage for the full subscription panel. Never imports the app."""
import ast
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[3]
PUB=ROOT
REF=PUB/'docs/reference/deployed-panel-2026-12-04'
SOURCE=REF/'source'
DEST=PUB/'docs/integration'
DEST.mkdir(exist_ok=True,parents=True)

# Retained behavior, not a reduced menu or a choice of features to keep.
CATALOG=[
('overview','Главная и аналитика',[
 ('Главная', 'Итоги клиентов, регистраций, подписок, подключений и быстрые действия; честные пустые/устаревшие состояния', ['bot/web_admin/run.py']),
 ('Ресурсы сервера','CPU/load, память, диск, поток SSE и ручное обновление',['bot/web_admin/core/server_health.py','bot/web_admin/run.py']),
 ('Регистрации и когорты','Периоды, источник Telegram/сайт, активные/истёкшие, среднее, пик и временные ряды',['bot/web_admin/routes/analytics.py']),
 ('Трафик и онлайн','Суточные/исторические ряды, топ клиентов, ноды, свежесть, текущий и последний онлайн',['bot/analytics/database.py','bot/analytics/data_collector.py','bot/web_admin/core/online_status.py']),
 ('Финансовая аналитика','Суммы/валюты/провайдеры, типы продаж, скидки на возвращение и их эффект',['bot/web_admin/routes/analytics.py']),
]),
('clients','Клиенты и полная карточка',[
 ('Список и поиск','Telegram ID, числовой технический ID, UUID, username, email, имя, фильтры, пагинация и сортировка',['bot/web_admin/routes/users.py']),
 ('Отбор и массовое выделение','Наборы клиентов, выбор на странице, выбранные ID, счётчики и пакетные операции',['bot/web_admin/routes/users.py','bot/web_admin/routes/bulk_ops.py']),
 ('Создание и удаление','Создание клиента/доступа, удаление с учётом зависимостей и сохранением результата операции',['bot/web_admin/routes/users.py','bot/web_admin/core/user_delete.py']),
 ('Объединение клиентов','Два источника, предварительный расчёт, выбор сохраняемых данных, сроки/трафик/рефералы/платежи/технические идентификаторы',['bot/web_admin/core/user_merge.py','bot/web_admin/routes/api.py']),
 ('Полная карточка','Обзор, действия, платежи, сотрудничество, устройства, ключи, IP, Telegram Free; закрепление и обновление',['bot/web_admin/templates/user_details.html','bot/web_admin/templates/users.html','bot/web_admin/routes/api.py']),
 ('Профиль клиента','Telegram/email, регистрация, источник приглашения, метки и индивидуальные переопределения',['bot/web_admin/routes/users.py','bot/web_admin/routes/api.py']),
 ('Продлить и уменьшить срок','Изменение оплаченного/ручного срока, актуальный срок, повторяемая операция и техническое применение',['bot/subscription_manager.py','bot/web_admin/routes/users.py']),
 ('Trial и дополнительный trial','Первичная/дополнительная проба, флаг использования и разрешения; выдача без потери истории',['bot/main.py','bot/src/subscription_handlers.py','bot/web_admin/routes/api.py']),
 ('Лимит устройств вручную','Изменение лимита, семантика 0/безлимита, фактическое число и синхронизация технического ограничения',['bot/web_admin/routes/api.py','bot/remnawave_manager.py']),
 ('Трафик вручную','Добавление, уменьшение и сброс использованного трафика; независимость лимита от сброса, история учёта',['bot/web_admin/routes/api.py','bot/db_helpers.py']),
 ('Статус и блокировка','Включение/отключение доступа, блок/разблок, заблокированные списки и их импорт',['bot/web_admin/routes/users.py','bot/web_admin/core/block_reasons.py']),
 ('Отзыв подписки и ключей','Preflight, сохранение оплаченного состояния, обновление ссылок/учётных данных и точный результат отзыва',['bot/web_admin/core/revoke.py','bot/web_admin/routes/users.py']),
 ('Группы доступа','Пресеты при продлении/trial/No Limit+, ручные назначения и состав инбаундов',['bot/subscription_manager.py','bot/web_admin/routes/api.py']),
 ('Ссылки и ключи клиента','Страница/QR/импорт Happ и INCY, кабинет, реферальные/партнёрские ссылки, индивидуальные текстовые ключи',['bot/web_admin/core/user_text_keys.py','bot/web_admin/routes/api.py','bot/src/subscription_handlers.py']),
 ('Помощь клиенту','Отправка помощи, изображения, шаблоны, контекст клиента и уведомления',['bot/web_admin/core/client_help_sender.py','bot/web_admin/routes/api.py']),
 ('Журнал обращений подписки','История запросов, фильтры, удаление записей и связь с устройствами/ошибками',['bot/web_admin/routes/users.py','bot/devices/database.py']),
]),
('devices','Устройства и IP/HWID',[
 ('Устройства клиента','Модель, ОС/версия, User-Agent/версия приложения, HWID, адрес, первое/последнее обращение и число обращений',['bot/devices/database.py','bot/xuiweb/device_names/__init__.py']),
 ('Управление устройствами','Переименование/удаление, корзина, восстановление и очистка; фактическое освобождение лимита',['bot/website/run.py','bot/web_admin/routes/api.py','bot/devices/database.py']),
 ('Ключи по устройствам','Персональные ключи и их связь с устройством/техническим пользователем без утечки чужих данных',['bot/web_admin/routes/api.py','bot/xuiweb/api/device_fetch.py']),
 ('IP клиента','Связи пользователь/нода/IP, история/онлайн, геоданные и собственные IP проекта',['bot/web_admin/core/ip_control_scanner.py','bot/web_admin/core/project_ips.py','bot/web_admin/core/ip_geo_lookup.py']),
 ('IP Control','Ручное/плановое сканирование, окно активности, допуски, нарушения, исключения, журнал запусков и уведомления',['bot/web_admin/routes/ip_control.py','bot/web_admin/core/ip_control_journal.py']),
 ('HWID Control','Поиск между аккаунтами, preview, blocklist/разблок, причины, журналы и расписание',['bot/web_admin/routes/reports.py','bot/web_admin/core/hwid_control_scanner.py']),
 ('Trial HWID abuse','Повторные пробы/мультиаккаунты, настройки допуска и история решений',['bot/xuiweb/abuse/trial_hwid.py','bot/web_admin/core/trial_hwid_abuse.py']),
 ('Отчёты устройств','Статистика устройств, новые/устаревшие, превышения лимита, логи доступа и ошибок клиентов',['bot/web_admin/routes/reports.py','bot/devices/database.py']),
]),
('pricing','Тарифы и коммерческие правила',[
 ('Тарифные линейки','Линейки по срокам, уровни устройств/трафика, цены и активность; массовое создание/редактирование',['bot/web_admin/routes/tariffs.py']),
 ('Семь методов в тарифах','YooKassa, Stars, CryptoBot, YooMoney, Platega, Paydex, Wata; покрытие/расхождения и синхронизация строк методов',['bot/web_admin/routes/tariffs.py']),
 ('Терминалы и каналы оплаты','Wata/Wata 2 используют общие тарифы; порядок/доступность способов отличаются для бота и сайта',['bot/payment_methods.py','bot/src/pay/wata.py']),
 ('Покупка и продление','Срок, трафик, устройства, согласованный оплаченный снимок; без повторного начисления при callback/retry',['bot/subscription_manager.py','bot/main.py']),
 ('Докупка трафика','Каталог пакетов ГБ и добавление оплаченного трафика как отдельный тип операции',['bot/web_admin/routes/tariffs.py','bot/main.py']),
 ('Платный апгрейд устройств','Разница слотов × целые оставшиеся дни × цена за слот-день; ceil и минимальный чек; срок не сбрасывается',['bot/src/device_upgrade_service.py']),
 ('Условия апгрейда','Включение продажи, максимальный лимит, минимум дней, безлимит, соответствие линеек каждому лимиту',['bot/src/device_upgrade_service.py','bot/web_admin/routes/tariffs.py']),
 ('Уменьшение устройств','Разрешение/запрет, нижняя граница по фактическим устройствам и условия доступности; без скрытого сброса срока',['bot/src/device_upgrade_service.py','bot/website/run.py']),
 ('Промокоды','Создание/активация/экспорт, срок/ГБ, лимиты использования, включение и пакетное удаление',['bot/web_admin/routes/promo.py','bot/main.py']),
 ('Скидки возвращения','Настройки/предложение/оплаченная цена/закрытие после успешного возврата и аналитика',['bot/src/return_discount.py','bot/web_admin/routes/analytics.py']),
]),
('payments','Платежи',[
 ('Платёжные адаптеры','Все существующие реализации: YooKassa, YooMoney, Platega, Paydex, Wata/Wata2, Stars, CryptoBot, ручной перевод',['bot/src/pay/__init__.py','bot/payment_methods.py']),
 ('Список и фильтры','Дата/период, клиент, касса/терминал, платёжный инструмент, статус, тип, источник/метаданные',['bot/web_admin/routes/payments.py']),
 ('История клиента','Успешные/ошибочные операции, условия покупки, суммы по валютам и ссылка на конкретную операцию',['bot/web_admin/routes/api.py','bot/db_helpers.py']),
 ('Повторная обработка','processing/succeeded, stale payments, recheck YooKassa, retry выдачи и восстановление после сбоя',['bot/src/tasks/stale_payments.py','bot/src/tasks/yookassa_recheck.py','bot/web_admin/core/payment_retry.py']),
 ('Выгрузки и ручные операции','Экспорт, изменение статуса с полномочиями/аудитом и безопасная обработка pending/failed',['bot/web_admin/routes/payments.py','bot/web_admin/routes/api.py']),
 ('Покупки только в приложении','Настройка доступности оплаты, информационный текст/медиа и согласованное поведение бота/кабинета/ClickHide',['bot/main.py','bot/web_admin/routes/settings.py']),
]),
('cooperation','Сотрудничество — сохраняется',[
 ('Рефералы','Приглашения из бота/сайта, пригласивший, источники, бонусные дни за приглашение и оплату',['bot/src/referral_join_bonus.py','bot/web_admin/routes/misc.py','bot/db_helpers.py']),
 ('Денежная партнёрская программа','Процент и наследование настройки, персональное включение кнопки, суммы/начисления и индивидуальные ссылки',['bot/web_admin/routes/partners.py','bot/web_admin/routes/api.py']),
 ('Статистика и экспорт сотрудничества','Приглашённые, успешные платежи, принесённые деньги, бонусы, начисления и CSV',['bot/web_admin/routes/partners.py','bot/web_admin/routes/misc.py']),
 ('Продвижение/акции','Рекламные источники/кампании, переименование, параметры, детали и экспорт эффективности',['bot/web_admin/routes/promotion.py','bot/web_admin/core/promotion_campaigns.py']),
]),
('tgfree','Telegram Free',[
 ('Льготный доступ после истечения','Состояние, дата истечения, льготное окно, нода, общий/персональный трафик и оставшийся объём',['bot/web_admin/routes/tgfree.py','bot/web_admin/core/tgfree/service.py']),
 ('Управление клиентом TG Free','Выдача/новый ключ, сброс трафика, персональный лимит с наследованием; различение отсутствия ключа и ошибки',['bot/web_admin/routes/tgfree.py','bot/web_admin/core/tgfree/store.py']),
 ('Нода TG Free','Установка, запуск/остановка, профиль, firewall, обновление ядра/geo, онлайн и синхронизация',['bot/web_admin/routes/tgfree.py','bot/web_admin/core/tgfree/sync.py']),
]),
('subpage','Подписки и subpage',[
 ('Страница подписки','Темы, HTML/JSON/URI-ответы, QR, импорт в приложения, инструкция и отправка на TV',['subpage/run.py','subpage/templates/subscription.html']),
 ('Персональные поля','Email/TelegramID/UUID/REGTYPE/MagicToken/RMID, кабинет и индивидуальная информация без раскрытия приватных полей',['bot/web_admin/core/subpage_config.py','bot/xuiweb/run.py']),
 ('Профили приложений','Раздельные заголовки/тексты/параметры для Happ, INCY и v2RayTun, ссылки установки по ОС',['bot/web_admin/core/subpage_config.py','subpage/run.py']),
 ('Настройки без env-правок','Основная информация, примечания, ссылки приложений, HTTP-заголовки, Info клиента, Custom; обновление без рестарта',['bot/web_admin/routes/settings.py','bot/web_admin/core/subpage_config.py']),
 ('Доступность клиентам','Обязательный X-HWID, allowlist User-Agent, копирование ключей, платформенные теги PC/MOBILE/ROUTER/TV',['subpage/run.py','bot/web_admin/core/subpage_config.py']),
 ('HWID и состояния выдачи','Активна/истекла/заблокирована/лимит устройств/нарушение; нельзя выдавать конфиг вопреки этим ограничениям',['bot/xuiweb/run.py','subpage/run.py']),
 ('Дополнительные и текстовые ключи','Индивидуальные/глобальные ссылки, расположение и подстановки, фильтрация для клиента',['bot/web_admin/core/user_text_keys.py','bot/xuiweb/run.py']),
 ('Xray JSON и балансировка','Форматы по UA, routing/DNS, группы/цепочки, Wi-Fi/LTE, нагрузка, дедупликация и проверяемые шаблоны',['bot/xuiweb/balancer/generator.py','bot/xuiweb/balancer/transform.py','bot/xuiweb/dedup/link_dedup.py']),
 ('Кэш и защита подписок','TTL/инвалидация, Redis, ограничения частоты, debounce, фильтры IP/UUID и журналирование',['subpage/cache/cache_manager.py','subpage/security/rate_limiter.py','subpage/security/uuid_validator.py']),
]),
('website','Сайт и клиентские каналы',[
 ('Личный кабинет','Подписка, срок, тарифы, оплата, промокоды, трафик, апгрейд/уменьшение устройств, список/корзина устройств',['bot/website/run.py']),
 ('Вход и регистрация','Email-коды/magic links, Telegram/OIDC, Google/Yandex, captcha и ограничения отправки/регистрации',['bot/website/run.py','bot/website/telegram_oidc.py']),
 ('Белый список email','Домены и быстрые пресеты, включение политики и исключение для уже зарегистрированных пользователей',['bot/website/email_domain_policy.py','bot/web_admin/core/website_cabinet_config.py']),
 ('Приложения кабинета','Каталог приложений по ОС, видимость и ссылки импорта/установки, правила для зарегистрированных каналов',['bot/website/cabinet_apps.py','bot/web_admin/core/website_cabinet_config.py']),
 ('ClickHide API','Информация аккаунта, auth/portal token, checkout/ticket, список/удаление устройств, лимиты и предпросмотр цены',['clickhide-portal/clickhide_portal.py','bot/website/run.py']),
 ('Telegram-бот','Меню, регистрация, проба, покупка, продление, помощь, история, промокоды, устройства, трафик и приглашения',['bot/main.py','bot/src/subscription_handlers.py','bot/src/device_upgrade_handlers.py']),
 ('Проверка канала и обслуживание','Подписка на канал, captcha/защита регистрации, maintenance бота/сайта и честные сообщения',['bot/src/channel_subscription.py','bot/src/maintenance/middleware.py','bot/website/maintenance.py']),
]),
('communications','Тексты и уведомления',[
 ('Тексты/подстановки','Настраиваемые тексты бота, клиентские значения, HTML-совместимость, просмотр и безопасная подстановка',['bot/web_admin/routes/settings.py','bot/src/text_setting_vars.py','bot/src/telegram_html.py']),
 ('Кнопки и стили','Меню/порядок/стили/видимость, импорт/экспорт/сброс конфигурации кнопок',['bot/button_registry.py','bot/web_admin/routes/settings.py']),
 ('Рассылки','Шаблоны, изображения/медиа, сегменты получателей, старт/пауза/продолжение, очередь и результаты по получателям',['bot/web_admin/routes/news.py','bot/web_admin/core/news_broadcast.py','bot/web_admin/routes/tasks.py']),
 ('Напоминания и trial help','Истечение/срок/трафик, помощь пробным клиентам, расписания и предотвращение повторного уведомления',['bot/src/notifications.py','bot/web_admin/core/trial_help_scanner.py']),
 ('Админские уведомления','Отдельный бот/темы, события нод и платежей, восстановление тем, ограничения спама',['bot/web_admin/core/notify_bot.py','bot/src/control_alerts_bot.py']),
 ('PWA и push','Установка, offline, push-подписки, VAPID, устройства, события платежей/нод и тест отправки',['bot/web_admin/routes/push.py','bot/web_admin/routes/pwa.py','bot/web_admin/core/push_sender.py']),
 ('Email/Resend','Письма входа/активации, шаблоны, инструменты Resend, статистика и просмотр результата',['bot/website/email_sender.py','bot/web_admin/routes/resend.py']),
]),
('operations','Инструменты и эксплуатация',[
 ('Массовые операции','Компенсация, удаление истёкших/пустых, сброс extra trial, очистка устройств/ошибок платежей и результаты по каждому клиенту',['bot/web_admin/routes/bulk_ops.py','bot/web_admin/core/bulk_ops.py']),
 ('Задачи','Список, прогресс, детали, управление, возобновление после рестарта и очистка истории',['bot/web_admin/routes/tasks.py','bot/web_admin/async_db.py']),
 ('Бэкапы','Ручное/автоматическое копирование, настройки/расписание/хранилище; полноценный backup всего объединённого продукта',['bot/web_admin/core/backup_job.py','bot/web_admin/routes/settings.py','bot/web_admin/core/s3_uploader.py']),
 ('Сервисы и журналы','Состояния, логи, разрешённые действия и перезапуски процессов; после объединения — соответствующие службы продукта',['bot/web_admin/routes/misc.py']),
 ('Обновления и инструкции','Версии, локальная поставка обновлений, инструкции; адаптация к подписанным обновлениям Mimas без потери самой функции',['bot/web_admin/routes/misc.py']),
 ('DNS и сертификаты','Cloudflare/Timeweb: зоны/домены/записи, создание/изменение/удаление, индекс привязок и сертификаты',['bot/web_admin/routes/cloudflare_dns.py','bot/web_admin/routes/timeweb_dns.py','bot/web_admin/core/ssl_certs.py']),
 ('Диагностика outbound','Проверка доступности выходов, checker-службы и отчёты',['bot/web_admin/core/outbound_check.py','bot/web_admin/routes/outbound_checkers.py']),
 ('Заметки/журнал действий','Заметки с порядком и изменениями, журнал административных действий и фильтры',['bot/web_admin/routes/notes.py','bot/web_admin/routes/action_log.py']),
 ('Редактор БД и dev tools','Сохранить требуемые административные возможности с новым RBAC/валидацией/аудитом; не переносить произвольный SQL/root как публичную возможность',['bot/web_admin/routes/devtools.py']),
 ('Модераторы и доступ','Нынешние разрешённые разделы модератора, API-токены, сессии, разделение администратора и клиента; сопоставить с RBAC/TOTP Mimas без повышения прав',['bot/web_admin/run.py','bot/web_admin/core/api_access_tokens.py']),
]),
('infrastructure','Технический backend и ноды',[
 ('Пользователи технического ядра','Все публичные операции manager: создать/найти/изменить/удалить, сервисные пользователи, идентичность и учётные данные',['bot/remnawave_manager.py']),
 ('Ноды и телеметрия','CRUD, состояние, разрешённые restart/enable/disable, провайдеры/метки/обновление параметров, онлайн/трафик/скорость',['bot/remnawave_manager.py','bot/web_admin/routes/remnawave.py']),
 ('Профили и инбаунды','CRUD, ревизии, ноды, runtime JSON, ключи и валидация; Xray/sing-box через Mimas adapter',['bot/remnawave_manager.py','bot/web_admin/routes/remnawave.py']),
 ('Группы/хосты/шаблоны','Internal squads, назначение инбаундов, CRUD/bulk/reorder хостов, шаблоны Xray-подписок и балансировочные пулы',['bot/remnawave_manager.py','bot/web_admin/routes/remnawave.py']),
 ('Установка/SSH/firewall','Мастер установки, статусы задач, архив нод, синхронизация и сетевые действия с прежними возможностями и защитами Mimas',['bot/web_admin/core/rw_node_ssh_installer.py','bot/web_admin/core/ssh_installer.py','bot/web_admin/routes/settings.py']),
 ('Naive/TUIC/SSH и дополнительные выходы','Существующие установки/профили/ключи и дополнительные подключения, WARP/PIA/routadmin; не исключать по отсутствию в новом макете',['bot/x_ui_manager.py','bot/web_admin/core/routadmin.py','bot/web_admin/core/warp.py','bot/web_admin/core/pia.py']),
 ('Миграции и синхронизация','Текущие инструменты миграции, UUID/ID, сверка устройств/трафика, dry-run и сохранение истории при переходе к Mimas',['bot/web_admin/routes/migration.py','bot/web_admin/core/sync.py','bot/db_helpers.py']),
]),
]

def write(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf8',newline='\n')

def method_name(n):
    return n.attr if isinstance(n,ast.Attribute) else n.id if isinstance(n,ast.Name) else ''

def literal(n):
    if isinstance(n,ast.Constant) and isinstance(n.value,(str,int,bool)):return n.value
    if isinstance(n,(ast.List,ast.Tuple)):return [literal(x) for x in n.elts]
    return None

files=[];all_functions=[];routes=[];schedules=[];settings=[];templates=[]
for path in sorted(SOURCE.rglob('*.py')):
    rel=path.relative_to(SOURCE).as_posix();text=path.read_text(encoding='utf8');tree=ast.parse(text)
    parents={child:parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    def owner(n):
        parts=[];n=parents.get(n)
        while n:
            if isinstance(n,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):parts.append(n.name)
            n=parents.get(n)
        return '.'.join(reversed(parts))
    file_funcs=[]
    for n in ast.walk(tree):
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)):
            name=(owner(n)+'.' if owner(n) else '')+n.name
            row={'id':rel+'::'+name+'@'+str(n.lineno),'file':rel,'name':name,'line':n.lineno,'end':n.end_lineno,'required_disposition':'retain_or_explicitly_replace','implementation_status':'not_verified_in_combined_runtime'}
            all_functions.append(row);file_funcs.append(row['id'])
            for dec in n.decorator_list:
                if not isinstance(dec,ast.Call):continue
                name=method_name(dec.func)
                if name in ['route','get','post','put','patch','delete','websocket']:
                    kw={k.arg:k.value for k in dec.keywords}
                    routes.append({'file':rel,'line':dec.lineno,'handler':row['id'],'kind':'decorator','owner':owner(n),'path':literal(dec.args[0]) if dec.args else None,'methods':literal(kw.get('methods')) or ([name.upper()] if name!='route' else ['GET']),'redacted':any('REDACTED' in str(literal(a)) for a in dec.args)})
        if isinstance(n,ast.Call):
            name=method_name(n.func);kw={k.arg:k.value for k in n.keywords}
            if name in ['add_url_rule','add_api_route','add_get','add_post','add_put','add_delete','add_patch']:
                handler=kw.get('view_func') or kw.get('endpoint') or (n.args[1] if len(n.args)>1 else None)
                routes.append({'file':rel,'line':n.lineno,'handler_expression':ast.unparse(handler) if handler is not None else None,'kind':name,'owner':owner(n),'path':literal(n.args[0]) if n.args else None,'methods':literal(kw.get('methods')) or ([name[4:].upper()] if name.startswith('add_') and name not in ['add_url_rule','add_api_route'] else ['GET']),'redacted':any('REDACTED' in str(literal(a)) for a in n.args[:1])})
            if name in ['add_job','create_task','ensure_future'] or name.startswith('start_') and ('task' in name or 'loop' in name):
                task=n.args[0] if n.args else None
                if isinstance(task,ast.Call):task=task.func
                schedules.append({'file':rel,'line':n.lineno,'call':name,'task':ast.unparse(task) if isinstance(task,(ast.Name,ast.Attribute)) else None,'owner':owner(n)})
            if name in ['get_setting','get_setting_async','get_db_setting_async','_setting_int','_setting_bool','_setting_float'] or isinstance(n.func,ast.Attribute) and ast.unparse(n.func.value) in ['app_conf','settings','self._settings_cache'] and name=='get':
                key=literal(n.args[0]) if n.args else None
                if isinstance(key,str):settings.append({'file':rel,'line':n.lineno,'key':key,'redacted':'REDACTED' in key})
            if name in ['render_template','TemplateResponse']:
                target=literal(n.args[0]) if n.args else None
                if isinstance(target,str):templates.append({'file':rel,'line':n.lineno,'template':target})
    files.append({'file':rel,'lines':len(text.splitlines()),'functions':file_funcs,'disposition':'retain_or_explicitly_replace','redaction_affects_business_strings':'REDACTED_CONFIG_VALUE' in text})

features=[]
for group,title,items in CATALOG:
    for name,behavior,sources in items:
        for src in sources:
            assert (SOURCE/src).is_file(),src
        features.append({'id':'SUB-PAR-%03d'%(len(features)+1),'group':group,'group_title':title,'name':name,'behavior':behavior,'sources':sources,'required':True,'parity_status':'not_implemented_or_verified_in_combined_product','verification_required':['behavior contract','permission/error paths','persistence/restart where applicable','source-to-target demonstration'],'replacement_policy':'preserve outcome; safer implementation permitted; removal requires owner decision'})

# Regression checks against omissions in the earlier limited inventory.
assert any(r['file']=='bot/web_admin/routes/tariffs.py' and r['path']=='/tariffs/device-limits' for r in routes)
assert any(r['file']=='bot/web_admin/routes/analytics.py' and r['kind']=='add_url_rule' and r['path']=='/analytics/data' for r in routes)
assert any(r['file']=='bot/web_admin/routes/push.py' for r in routes)
assert len({r['id'] for r in all_functions})==len(all_functions)
assert len({r['id'] for r in features})==len(features)
assert all(x['required'] for x in features)

catalog={'date':'2026-12-04','status':'full preservation baseline; source-backed starting catalog, not proof of semantic completeness or completed migration','only_authorized_exclusion':'external marketplace partner API, not affiliate/referral program','features':features,'gaps':['The snapshot is sanitized and not runnable; some ordinary strings were overmasked in its first export. Do not guess missing values.','A fresh SSH authentication attempt failed; this inventory uses the saved snapshot and cannot establish later server changes.','Static registrations do not prove execution/registration; dynamic paths/call sites still require contract review.','Every remaining source function must be accounted for even if absent from the human catalog.']}
write(DEST/'subscription-parity-catalog.json',catalog)
write(DEST/'subscription-source-register.json',{'date':'2026-12-04','source_root':'../reference/deployed-panel-2026-12-04/source','note':'Static declarations and call sites; not live API or a runtime readiness claim. Placeholder and duplicate routes remain visibly tagged.','files':files,'functions':all_functions,'http_declarations':routes,'scheduler_call_sites':schedules,'setting_reads':settings,'template_calls':templates})

tree=ast.parse((SOURCE/'bot/remnawave_manager.py').read_text(encoding='utf8'))
methods=[]
for cls in [n for n in tree.body if isinstance(n,ast.ClassDef)]:
    for fn in cls.body:
        if isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)) and not fn.name.startswith('_'):
            methods.append({'name':fn.name,'line':fn.lineno,'required':fn.name not in ['sdk','close'],'disposition':'replace provider behavior through Mimas contract' if fn.name not in ['sdk','close'] else 'provider implementation detail, preserve lifecycle not SDK name','mimas_equivalence':'not_verified; do not pretend provider endpoint already exists'})
write(DEST/'subscription-access-backend.json',{'status':'proposed integration boundary, not an implemented adapter','source':'../reference/deployed-panel-2026-12-04/source/bot/remnawave_manager.py','provider_api_surface':methods,'identity_invariants':['customer ID, Telegram ID, numeric old provider ID, public short token and protocol UUID are distinct','one commercial writer per entitlement','one selected technical provider per access at cutover','no fallback to silent success on unsupported capabilities'],'transaction_invariants':['persist commercial intent and operation ID before remote effect','retry uses same operation ID; target state is versioned','payment success is not undone by provider outage','reconciliation is durable and bounded'],'security_invariants':['one administrator authentication authority','no alternate legacy login bypass','server-side route/action permissions and CSRF','public subpage/customer identities do not gain administrator privileges']})

summary={'features':len(features),'groups':len(CATALOG),'python_files':len(files),'functions':len(all_functions),'http_declarations':len(routes),'scheduler_calls':len(schedules),'settings_reads':len(settings),'provider_methods':len(methods),'redacted_route_paths':sum(r['redacted'] for r in routes),'source_files_with_redactions':sum(f['redaction_affects_business_strings'] for f in files)}
# Print the summary without writing outside docs/integration.
print(json.dumps(summary))
