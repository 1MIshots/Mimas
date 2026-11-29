# Архитектурные решения (ADR)

Новое решение — копия `0000-template.md` со следующим номером. Принятый ADR не переписывается: новое решение оформляется отдельным ADR со статусом `superseded by`.

| № | Решение | Статус | Пункт §17.1 |
|---|---|---|---|
| [0001](0001-mvp-scope.md) | Состав MVP и измеримые цели | accepted | 1, 8 (бюджеты) |
| [0002](0002-postgresql-migrations-restore.md) | PostgreSQL 18, goose, pg_dump, роли БД | accepted | 6 |
| [0003](0003-keys-secrets-backup-encryption.md) | KEK/DEK, токены, age-шифрование бэкапов | accepted | 6 |
| [0004](0004-repository-and-workflow.md) | Monorepo, порядок работы; лицензия — открыта | accepted / лицензия открыта | 7 |
| [0005](0005-node-installer-trust-and-network-changes.md) | Доверие при установке ноды, транзакция SSH/firewall | proposed | — (A0-04) |
| [0006](0006-access-state-and-forced-revocation.md) | Access State и общий рестарт для принудительного отзыва | proposed | 3, 4 |
| [0007](0007-control-channel-transport-and-trust.md) | HTTP/2/polling, mTLS и доверие прокси | accepted | 2 |
| [0008](0008-selective-xray-revocation-build.md) | Поддерживаемая сборка Xray для выборочного отзыва | accepted | 3, 4 (частично; TTL/модель ещё открыты) |
| [0009](0009-counted-readv-accounting-path.md) | Counted readv как базовый путь учёта для MVP; условия production-выпуска | accepted | 3, 8 (бюджеты) |
| [0010](0010-lease-enforcement-without-agent.md) | Соблюдение AuthorizationLease без живого Agent (срок внутри сборки Xray) | accepted (вариант A; строгий режим подтверждается испытаниями) | 3, 4 |
| [0011](0011-data-model-rights-access-state.md) | Модель данных прав, Access State, изоляция учётных данных | proposed | 4 |
| [0012](0012-accounting-ledger-and-quota-leases.md) | Учёт трафика, ledger и байтовые бюджеты; хранилище агента | proposed | 4 |
| [0013](0013-authorization-lease-strict-mode.md) | AuthorizationLease: строгий режим, часы, TTL как параметр | proposed | 3, 4 |
| [0014](0014-control-epoch-fencing-recovery-key.md) | Эпоха управления, fencing, офлайн-ключ восстановления | proposed | 4, 6 |
| [0015](0015-mimas-spec-overrides-engine-adapter.md) | Mimas Spec, overrides, интерфейс Engine Adapter | proposed | 5 |

## Ожидают A0

| Решение | Спайк |
|---|---|
| Access State, отзыв, TTL AuthorizationLease | A0-01, A0-03, A0-06 |
| Control epoch / fencing, перенос счётного узла | A0-02, A0-06 |
| Mimas Spec, overrides, интерфейс адаптера | A0-05 |
