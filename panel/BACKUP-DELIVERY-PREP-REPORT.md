# A2. Подготовка доставки копии

Первый, локальный шаг [ADR-0029](../docs/adr/0029-encrypted-backup-telegram-delivery.md)
(требования MIM-OPS-001 и MIM-SEC-001). Доставка не включена.

## Что сделано

- [Публикация](internal/backup/files.go) сохраняет размер и идентичность файла
  с открытого дескриптора вместе с уже вычисляемым SHA-256 всего шифртекста.
  [Create](internal/backup/create.go) связывает закрытую квитанцию с результатом
  только при успешной публикации, записи `backup.created` и завершении
  штатного хранения. Значения `Path`, `SHA256` и `Manifest` сами по себе не
  дают подготовить доставку, в том числе при `ErrAudit` или `ErrDurability`.
- [PrepareDelivery](internal/backup/delivery.go) открывает опубликованный
  файл относительно закреплённого каталога и сверяет тип, идентичность,
  размер и весь SHA-256. Символические ссылки и подменённые файлы не
  принимаются. На Linux открытие не следует за ссылкой и не ждёт писателя
  подставленного FIFO. Неоднозначный путь может лишить резервную копию
  квитанции для доставки, но не меняет семантику локального `--output` или
  очистки старых поколений.
- Наружу подготовка выдаёт только нейтральное имя поколения `.age`, UTC
  снимка, размер в байтах, SHA-256 всего шифртекста и режим. При размере
  до **50 000 000 байт включительно** выдаётся режим `archive`: те же байты,
  которые прошли сверку, остаются в отдельном снимке памяти. Для получения
  нового потока файл не открывается повторно. При превышении лимита
  проверка идёт потоком, а результат `metadata_only` не содержит файла.
- Ошибки не раскрывают локальные пути. Подготовка не читает ключи,
  не расшифровывает архив, не меняет сгенерированную копию или её хеш
  и ничего не отправляет. Новых зависимостей нет.

## Проверки

Linux amd64, Go 1.27.4. Входные файлы тестов синтетические. Проверены
точная граница размера, хеш последнего байта большой копии, подмена пути
и содержимого, отказ без завершённой публикации, отсутствие пути в
ошибках, сохранение исходных байтов после записи в тот же файл и
сохранение прежнего поведения `--output`.

Команды из корня репозитория:

```sh
unit='^(TestPrepareDelivery|TestOpenDeliveryFile|TestPublish|TestRetention|TestCreateRejectsMissingRecipients|TestDump|TestArchive|TestRecipients|TestOptionalCA|TestNodesRequire|TestInvalidMetadata|TestCorruptTruncated|TestManifestHashes|TestSourceRead|TestCloseAndFinalization|TestVerificationSpool|TestCancellationDuringInput|TestRehearsalRefusesDigest)'
go test -count=1 -timeout=3m ./panel/internal/backup -run "$unit"
go test -race -count=1 -timeout=3m ./panel/internal/backup -run '^(TestPrepareDelivery|TestOpenDeliveryFile|TestPublish|TestRetention)'
go vet ./panel/internal/backup ./panel/cmd/mimas-panel
GOOS=windows GOARCH=amd64 go test -c -o /tmp/mimas-backup.test.exe ./panel/internal/backup
gofmt -l panel/internal/backup
python3 .github/ci/check_docs.py --all
git diff --check
```

Прошли 27 модульных тестов (и 56 подтестов), с `-race` ещё 9 тестов
(и 8 подтестов). Падений и пропусков в обоих прогонах нет. `go vet`,
форматирование, проверка 149 Markdown-файлов и сборка тестового бинарника
Windows/amd64 также прошли.

## Границы и следующий шаг

Квитанция живёт только в памяти текущего процесса, сохраняемая очередь
не появилась. Транспорт Telegram, API/настройки панели, выдача токена,
повторы, «Требует внимания» и миграции не реализованы. Windows-код только
собран, не запускался. Полный архивный E2E с PostgreSQL и ручную проверку
браузера не выполняли. Следующий отдельный шаг: проверяемый транспорт
на синтетических ответах с подтверждением ID и типа личного чата,
безопасными кодами ошибок и запретом перенаправлений.
