# Архитектурные решения (ADR)

Новое решение — копия `0000-template.md` со следующим номером. Принятый ADR не переписывается: новое решение оформляется отдельным ADR со статусом `superseded by`.

| № | Решение | Статус | Пункт §17.1 |
|---|---|---|---|
| [0001](0001-mvp-scope.md) | Состав MVP и измеримые цели | accepted | 1, 8 (бюджеты) |
| [0002](0002-postgresql-migrations-restore.md) | PostgreSQL 18, goose, pg_dump, роли БД | accepted | 6 |
| [0003](0003-keys-secrets-backup-encryption.md) | KEK/DEK, токены, age-шифрование бэкапов | accepted | 6 |
| [0004](0004-repository-and-workflow.md) | Monorepo, порядок работы; лицензия — открыта | accepted / лицензия: решение до публикации (владелец 2026-11-29, 7-А) | 7 |
| [0005](0005-node-installer-trust-and-network-changes.md) | Доверие при установке ноды, транзакция SSH/firewall | accepted | — (A0-04) |
| [0006](0006-access-state-and-forced-revocation.md) | Access State и общий рестарт для принудительного отзыва | rejected (заменён 0008, 0010) | 3, 4 |
| [0007](0007-control-channel-transport-and-trust.md) | HTTP/2/polling, mTLS и доверие прокси | accepted | 2 |
| [0008](0008-selective-xray-revocation-build.md) | Поддерживаемая сборка Xray для выборочного отзыва | accepted | 3, 4 (частично; TTL/модель ещё открыты) |
| [0009](0009-counted-readv-accounting-path.md) | Counted readv как базовый путь учёта для MVP; условия production-выпуска | accepted | 3, 8 (бюджеты) |
| [0010](0010-lease-enforcement-without-agent.md) | Соблюдение AuthorizationLease без живого Agent (срок внутри сборки Xray) | accepted (вариант A; строгий режим подтверждается испытаниями) | 3, 4 |
| [0011](0011-data-model-rights-access-state.md) | Модель данных прав, Access State, изоляция учётных данных | accepted | 4 |
| [0012](0012-accounting-ledger-and-quota-leases.md) | Учёт трафика, ledger и байтовые бюджеты; хранилище агента | accepted (SQLite modernc, проверки до фазы B) | 4 |
| [0013](0013-authorization-lease-strict-mode.md) | AuthorizationLease: строгий режим, часы, TTL как параметр | accepted (6.1 открыто до измерений) | 3, 4 |
| [0014](0014-control-epoch-fencing-recovery-key.md) | Эпоха управления, fencing, офлайн-ключ восстановления | accepted (копии ключа — задача до эксплуатации) | 4, 6 |
| [0015](0015-mimas-spec-overrides-engine-adapter.md) | Mimas Spec, overrides, интерфейс Engine Adapter | accepted | 5 |
| [0016](0016-go-toolchain-version.md) | Версия Go модуля — 1.27 (pgx/goose требуют ≥1.25/1.26, 1.24 без поддержки) | accepted | 2026-11-29 |
| [0017](0017-administrator-authentication-a1.md) | Вход администратора, сессии и API-токены A1 (PBKDF2, токен установки, блокировка перебора в БД) | accepted (владелец 2026-11-29, с правками; восстановление доступа — R16) | — (A1 шаг 3) |
| [0021](0021-command-queue-bounds-and-retention.md) | Пределы очереди команд ноды, номер из счётчика, хранение и очистка истории, порог свежести учёта | accepted (пределы предварительные до R10) | — (A1 шаг 9, обзор upstream) |
| [0020](0020-access-state-delivery.md) | Доставка Access State: синхронизация по версии, хеш канонических байт; «все права на каждой ноде» — только изолированный A1 | accepted (владелец 2026-11-30; группы доступа до реальных клиентов — R18) | — (A1 шаг 6) |
| [0019](0019-node-enrollment-and-panel-ca.md) | Регистрация ноды, CA панели (ключ в файле 600), удостоверение по БД на каждом запросе | accepted (владелец 2026-11-30; обновление сертификата endpoint — R17) | — (A1 шаг 5a) |
| [0018](0018-entitlement-api-contract.md) | Контракт Entitlement API: версия и `event_id`, токен интеграции, сверка по курсору | accepted (владелец 2026-11-30) | — (A1 шаг 4) |

## Решения A0

Все решения, которых ждал A0, приняты 2026-11-29 (ADR-0011…0015).
Открыты: значение TTL (после измерений восстановления, ADR-0013) и лицензия
(до публикации кода, ADR-0004).
