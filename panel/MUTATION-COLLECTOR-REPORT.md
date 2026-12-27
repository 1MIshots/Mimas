# Локальный сборщик доказательств CI

Дата: 2026-12-27. База #131:
`79856f69bd65e0ea0a6b73194ce2d91f4c242a4e`.

## Сделано

`mutation_collect.py` связывает локальные partition/metadata/receipt-контракты
через один entry point. План и состав групп выводятся заново из проверенного
Git-объекта; скачанный план или manifest не принимается как ожидание.

Перед планированием проверяются:

- точный Git root, чистое отслеживаемое и неигнорируемое рабочее дерево;
  скрытые assume-unchanged/skip-worktree и несведённые записи индекса отвергаются;
- наличие commit-объектов base/head/tested, точные HEAD и tested tree;
- режим `head`: tested совпадает с head, base является его предком;
- режим `merge`: raw commit headers содержат ровно два упорядоченных
  родителя base/head; не просто похожий SHA дерева;
- фиксированный `panel/mutation_check.py` — обычный committed blob, не symlink.
  Его данные читаются из объекта tested commit без импорта runner.

Git вызывается без shell и сетевых операций; внешние fsmonitor hooks,
replacement objects и grafts отключены. Независимая проверка выявила, что
одного отключения replacement objects недостаточно против локального graft:
искусственная родительская связь могла ошибочно считаться настоящей.
`GIT_GRAFT_FILE` переопределён пустым файлом, а родители merge теперь читаются
из raw commit, а не из форматированного `show %P`. Независимые регрессии
проверяют и ложную ancestry, и merge без настоящих родителей.

Changed-режим вызывает доверенный `selector(checkout)` с точными base/head/
tested/tree и исходником. Он возвращает выбранные имена либо консервативный
`None`/all. Неизвестные/повторные имена отвергаются; пустой changed остаётся
одной группой с обязательным завершением. All-режим не вызывает selector и
не сужает набор независимо от global full. Проверка Git повторяется после
selector и после сбора, чтобы не принять результат при изменившемся checkout.

## Контракт сборщика

```python
prepare(root, context, planner, selector=None, max_groups=1)
collect(root, context, planner, transport, selector=None, max_groups=1)
```

Для grouped PR `context` имеет ровно `event`, `identity`, `api_head_sha` и
`checkout_mode`. Identity имеет прежние поля receipt-контракта.
API head SHA остаётся отдельным от SHA проверяемого merge-коммита.
Для неактивного Panel или non-PR контекст содержит только `event`.

`transport` — две **доверенные** внедрённые возможности:
`request_json(path)` и `download_receipt(artifact_id)`. Сборщик сам формирует
точный attempt-specific endpoint jobs и run-scoped endpoint artifacts.
Все страницы получаются в порядке, с фиксированным общим числом и границей
10 000 записей. Нет фильтра latest, URL из артефакта или silent truncation.

До скачивания содержимого проверяются отдельные завершившиеся успешные jobs
всех групп и точные текущие неистёкшие artifacts. Прошлые attempts могут
быть видны в списке, но их ID не скачиваются и не восполняют текущий.
Каждый выбранный ID скачивается отдельно, затем передаётся metadata audit;
общего matrix output вместо отдельных квитанций нет.

Результат — прежний dispatch (`path`, `planner`, `plan`) и дополнительный
`audit`. Non-PR сохраняет `legacy-all`, запланированный Panel skip сохраняет
`planned-skip`; в обоих `audit=null`, **не** выдуманный общий успех CI.
Прежний `ci-result` остаётся обязательным для всего графа.

## Локальная команда

```sh
python3 panel/mutation_collect.py plan --checkout CHECKOUT \
  --context context.json --planner planner.json --max-groups 2
python3 panel/mutation_collect.py audit --checkout CHECKOUT \
  --context context.json --planner planner.json --max-groups 2 \
  --transcript inert-transcript.json
```

Для changed CLI требуется отдельный `--selection`, JSON-список или `null`,
полученный доверенным selector для того же checkout. `Transcript` — только
явный fixture provider: JSON имеет `responses` (exact request path → body)
и `receipts` (строковый artifact ID → decoded receipt). Код не реализует
сетевой клиент, скачивание/распаковку ZIP или доступ к credential.
Код 0 означает успешное локальное планирование/учёт (либо выбранный legacy/
skip путь), 1 — неполный receipt audit, 2 — неверный вход. Сообщения ошибок
не выводят пути, служебные ответы, содержимое квитанций или исходники.

## Проверки и ограничения

22 новых unit/CLI-теста прошли на маленьких временных Git-репозиториях и
вымышленных именах случаев. Проверены локальная commit/tree/ancestry,
упорядоченные родители merge, symlink/dirty/index flags, replacement objects,
оба global full/all, changed/fallback/empty, legacy/skip, пагинация 100+2,
старый artifact, несовпадение ID/group, отказ до download и TOCTOU.
Полный локальный Panel discovery: **222 теста PASS** (200 прежних + 22).
`git diff --check` и проверка **159 Markdown-файлов** прошли.
Новый набор ещё должен быть явно добавлен root в self-test manifest.

Никакие настоящие мутации, Go, сеть, API, БД или workflow не запускались
этим сборщиком. Контекст события, planner, selector, Git executable/config
и транспорт остаются доверенными входами будущего вызывающего кода.
Локальная согласованность графа не доказывает происхождение remote PR;
JSON transcript не аутентифицирует API. Имя/хеш artifact и совпадающий job
не удостоверяют uploader: будущий workflow должен ограничивать загрузчиков.
Ignored outputs не используются как исходник и не входят в clean-status.
Сборщик не предотвращает изменение checkout после возврата и не служит
песочницей для произвольного доверенного callback.

Реальная интеграция Actions, доверенный сетевой provider и выполнение групп
не включены. Отменённый Panel и незавершённый охват 1 118 случаев этим
результатом не становятся PASS; приёмка релиза/R5/R22 не закрыта.
