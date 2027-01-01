# Изоляция schema в существующем Panel job

Дата: 2026-12-29. Точная база черновика #132:
`596efcb6b9bce60db6c90418019533ea9edfb06f`.

## Причина и границы

В [Actions 28 декабря](https://github.com/1MIshots/Mimas/actions/runs/52250548100/job/161580632816)
снова упал integration-role subtest: вместо ожидаемого `ErrRole` получен
операционный отказ. Роль **не допущена**. Локальная
[диагностика перекрытия](ROLE-CHECK-OVERLAP-REPORT.md) воспроизвела такой
симптом при параллельных пакетах в одном кластере, но не установила
нижний SQLSTATE исторического сбоя.

Изменён только запуск обычных тестов в существующем Panel job:
`python3 .github/ci/panel_tests.py`. Нет новых jobs, второго PostgreSQL,
нового timeout, изменения checker, role assertions, тестов Go, миграций
или production-кода. Соседние A2 E2E, mutation step, triggers, concurrency,
выбор задач и `ci-result` сохранены.

## Контракт запуска

1. Требовать `MIMAS_TEST_DATABASE_REQUIRED=1` и непустой URL, не печатая URL.
2. Выполнить один `go list ./panel/...`; nonzero exit, недоступный Go,
   некорректный UTF-8, пустой, повторный или чужой путь дают ошибку **до**
   запуска тестов. Обязательны schema, e2e и непустой остаток.
3. Из успешного полного списка получить schema и все остальные пакеты,
   исключив только точный e2e. Каждый пакет из исходного списка попадает
   ровно один раз в эти две группы или в прежний отдельный E2E step.
   Новые пакеты не теряются; порядок остатка сохраняется.
4. Дождаться `go test -race -count=1 -v <schema>` и только затем вызвать
   `go test -race -count=1 -v <весь остаток>`. Тесты других пакетов не
   пересекаются со schema. Внутренние настройки test binary не меняются.
5. Запустить остаток также после обычной ошибки schema для диагностики;
   ошибка **любой** группы остаётся ошибкой общего шага. После signal exit
   Go остановить шаг: возможный осиротевший процесс не должен пересечься
   со второй группой. E2E не повторяется.

Источник полного множества — успешный `go list` в текущем checkout,
не вручную поддерживаемый список. Нельзя обнаружить неизвестный пропуск,
если сам доверенный Go инструмент вернёт неполный успешный ответ; это не
аутентификация toolchain. Проверка не пытается доказать отсутствие всех
возможных взаимодействий внутри одного test binary.

## Проверки

- 12 новых Python-тестов, 67 тестов `.github/ci` суммарно: PASS.
  Inert fake-Go исполняется через настоящий CLI entrypoint: точные аргументы,
  окружение и порядок start/end; полное множество; будущие пакеты;
  ошибки каждой/обеих групп; partial list failure; отсутствие Go/DB;
  пропуски schema/e2e, дубликаты, пустые и некорректные строки.
- Настоящий Go 1.27.4 `go list` на этой базе: 31 пакет, partition —
  1 schema + 29 остальных + 1 отдельно запускаемый e2e.
- Настоящий CLI entrypoint завершился с exit 0 на одноразовом PostgreSQL
  18.7/Linux Dot Cloud: выбранные шесть прежних top-level тестов и один
  integration-role subtest прошли с `-race -count=1 -v`, без пропусков
  среди выбранных тестов. Использован `GOFLAGS=-run=...` **только для этого
  ограниченного локального smoke**; в workflow фильтра нет. Schema
  закончился до остальных 29 пакетов. Остальные пакеты скомпилированы,
  но их невыбранные тесты не запускались: это **не полный suite**.
  БД и роли синтетические; сервер остановлен, временный кластер удалён.
- Документы: 171 Markdown, 0 проблем; `git diff --check`: PASS.

Точный фильтр локального smoke:

```text
^Test(TheApplicationRolePassesTheCheck|ServeRefusesTheOwnerAndOverPrivilegedRoles|TelegramPostgresMarkerGrantsAndMonotonicProvisioning|TelegramPostgresVaultPersistsCiphertextAndRotatesExactReference|DeliveryMetadataIndependentStartsEmptyAndReopensExactPair|DeliveryMetadataIndependentClearPreventsCASABA)$/^the_integration_role
```

Новый hosted run, полный Panel suite и весь CI здесь не подтверждены.
Никакие security mutants, ручной workflow dispatch, реальные архивы,
VPS, Telegram или пользовательские credentials не запускались.
Изоляция может изменить wall time; ускорение и устранение исторического
сбоя можно оценить только по следующему обычному Actions run.
