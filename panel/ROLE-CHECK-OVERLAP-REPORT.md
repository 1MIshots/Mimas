# Повторный отказ проверки роли: ограниченная проверка перекрытия пакетов

Дата: 2026-12-28. Точная база черновика #132:
`87aacafc3cb32627da94a0c0ffd172c011fd413f`.
Этот коммит добавляет только отчёт. Checker, ожидания тестов, миграции,
workflow, число случаев и настройки production не менялись.

## Почему проверка возобновлена

В [Actions 27 декабря](https://github.com/1MIshots/Mimas/actions/runs/52074920945/job/161018035641)
повторился симптом [20 декабря](https://github.com/1MIshots/Mimas/actions/runs/50598471007/job/156127846844):
`TestServeRefusesTheOwnerAndOverPrivilegedRoles/the_integration_role_(creates_databases_or_is_a_superuser)`
на `roles_check_test.go:137` получил операционный отказ вместо ожидаемого
`ErrRole`. Роль **не была допущена**. Пакеты backup и crypto прошли, но
отдельные A2 E2E и мутации на этом head не запускались.

[Прежняя диагностика](ROLE-CHECK-DIAGNOSIS-REPORT.md) показала возможный
механизм на синхронизированном временном сценарии. Здесь проверялись
**неизменённые существующие тесты**, без искусственного удаления роли,
инструментирования checker или замены policy assertion.

Проверенные исходные Git blob SHA до и после опыта:

| Файл | Git blob SHA |
|---|---|
| `internal/schema/roles.go` | `15b8bff3d390f6a48196ba579b1f911dae37a54c` |
| `internal/schema/roles_check_test.go` | `d9f87077b350c1aaaf446cbd3eff590cc87ed526` |

## Одинаковая ограниченная выборка

Go 1.27.4, PostgreSQL 18.7, Linux Dot Cloud. Использованы проверенные
бинарники, частные одноразовые кластеры на loopback, Unix socket выключен.
Роли, БД, ключи и credential-строки создавались только существующими
синтетическими fixtures. Запуск сервера, тесты и остановка выполнялись в
одном shell с cleanup trap. Нет пользовательских данных или production.

Во всех трёх условиях выбран один и тот же набор из шести top-level тестов:

| Пакет | Существующий тест |
|---|---|
| schema | `TestTheApplicationRolePassesTheCheck` |
| schema | `TestServeRefusesTheOwnerAndOverPrivilegedRoles`, только integration-role subtest |
| crypto | `TestTelegramPostgresMarkerGrantsAndMonotonicProvisioning` |
| crypto | `TestTelegramPostgresVaultPersistsCiphertextAndRotatesExactReference` |
| backup | `TestDeliveryMetadataIndependentStartsEmptyAndReopensExactPair` |
| backup | `TestDeliveryMetadataIndependentClearPreventsCASABA` |

Команда для общей БД кластера, с `P=1` или `P=3`:

```sh
pattern='^Test(TheApplicationRolePassesTheCheck|ServeRefusesTheOwnerAndOverPrivilegedRoles|TelegramPostgresMarkerGrantsAndMonotonicProvisioning|TelegramPostgresVaultPersistsCiphertextAndRotatesExactReference|DeliveryMetadataIndependentStartsEmptyAndReopensExactPair|DeliveryMetadataIndependentClearPreventsCASABA)$/^the_integration_role'
timeout 240 go test -race -p="$P" -count=10 -timeout=180s \
  -run "$pattern" -json ./panel/internal/schema \
  ./panel/internal/crypto ./panel/internal/backup
```

`MIMAS_TEST_DATABASE_REQUIRED=1`, GOMAXPROCS=2 и GOTOOLCHAIN=local заданы
для каждого условия. Новый пустой кластер создавался перед каждым условием;
build/module cache общий для компиляции, не доказательство одинаковой
производительности. Измерение скорости не было целью. `-p` управляет
перекрытием пакетов, а не `-parallel` внутри одного test binary.

В третьем условии schema и остальные два пакета запускались одновременно
**отдельными командами с разными URL двух отдельных кластеров**; у schema
`-p=1`, у crypto/backup `-p=2`, те же `-race`, pattern и `-count=10`.
Это не просто разные базы одного сервера: каталог ролей у отдельных БД
одного кластера остаётся общим.

## Наблюдавшиеся результаты

| Условие | Top-level результаты | Integration-role subtest | Обычная роль приложения | Другие 4 теста |
|---|---|---|---|---|
| Один кластер, пакеты последовательно (`-p=1`) | 60 PASS | 10 PASS | 10 PASS | 40 PASS |
| Один кластер, перекрытие пакетов (`-p=3`) | 57 PASS, 3 FAIL | 7 PASS, 3 FAIL | 10 PASS | 40 PASS |
| Два кластера, schema одновременно с другими пакетами | 60 PASS | 10 PASS | 10 PASS | 40 PASS |

Все три условия завершились в установленном бюджете. Пропусков и иных
падений нет. Три FAIL верхнего теста соответствуют тем же трём падениям
его subtest; это не шесть независимых сбоев. Во втором условии schema
package вернул failure; crypto и backup — PASS. Остальные условия PASS.

Все три неуспеха — тот же безопасный внешний класс отказа:
`the database role could not be checked`, **не `ErrRole`**, этап
`roleProblems` после чтения списка ролей. В исходниках именно этот этап
возвращает данную обезличенную ошибку. Внутренний SQLSTATE/pgx error здесь
**не инструментировался**, поэтому нижележащий класс не установлен.
В отчёт не включены строки подключения, имена случайных ролей/БД,
параметры запросов, секреты и необезличенные ошибки сервера.

PASS policy subtest сохраняет исходную проверку `errors.Is(err, ErrRole)`;
PASS обычной роли сохраняет требование отсутствия ошибки. Операционный
отказ не засчитывался как правильное решение политики. Значение 3/10 —
наблюдение одной ограниченной выборки, не оценка общей вероятности сбоя.

## Вывод и следующий узкий кандидат

Естественное перекрытие **существующих** пакетов воспроизвело симптом
на этом head; последовательное выполнение и разделение кластеров его
в этой выборке не дали. Это поддерживает гипотезу взаимодействия через
общий каталог ролей в тестовом запуске. Только отдельные имена баз такого
разделения не дают. Это не доказывает конкретную нижележащую ошибку либо
причину каждого исторического Actions: в тех логах её нет.

Узкий кандидат для отдельной независимой проверки — выполнить schema
пакет отдельно от остальных Panel пакетов в существующем job, сохранив
тот же полный набор пакетов ровно один раз, `-race`, обязательную БД,
ненулевой exit при любой ошибке и прежний E2E/aggregate gate. Альтернатива —
частный кластер для catalog-sensitive проверок. Время общего job нужно
проверить отдельно: изоляция не решает ограничение монолитного mutation
шага. Здесь ни workflow, ни механизм изоляции в CI не менялись.

Нет предложений считать «любую ошибку» отказом политики, ослабить checker,
добавить production retry, пропустить assertion или повторять hosted job
без изменения условий. Полные schema/Panel suites, A2 E2E, реальные мутации,
архивы и живые интеграции этим ограниченным опытом не проверялись.
Все временные кластеры остановлены и удалены; этот результат не является
зелёным полным CI или приёмкой выпуска.
