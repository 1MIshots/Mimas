# Изолированный эксперимент с внутренним отзывом Xray

Это патч к **Xray 26.10.31**, исходный commit
`a4a3dff5b20c2faae567b742c172c7b95e75c083`, Go **1.27.4 linux/amd64**.
Он не устанавливается Mimas и не является принятым production-движком.
Root `go.mod` Mimas не меняется. Файлы `overlay/*.go.txt` копируются только
в отдельный checkout Xray; рабочий код Mimas их не импортирует.

`xray.patch` меняет существующие файлы; `overlay/` добавляет механизм и тесты.
`prepare.py` проверяет точный upstream commit и сохраняет чужие staged,
tracked и конфликтующие untracked правки. Успешное повторное применение
допускается; автоматического reset или удаления каталога нет.
Перед stock-сборкой `--check-pristine` требует байты tracked файлов как в Git
и отсутствие любых untracked (включая ignored). Используйте свежий LF checkout
в Linux/WSL: чистый Git diff при Windows CRLF не гарантирует тот же binary hash.

```sh
git -c core.autocrlf=input clone --depth 1 --branch v26.10.31 https://github.com/XTLS/Xray-core.git /tmp/mimas-xray-source
export MIMAS_XRAY_SOURCE=/tmp/mimas-xray-source
export MIMAS_XRAY_ARTIFACTS=/tmp/mimas-xray-results
export GO_BIN=/path/to/go1.27.4/bin/go
bash spikes/a0-01-engine/xray-selective/build_and_check.sh
```

Нужны Linux amd64, Git, Python stdlib, Go 1.27.4, gcc/libc для `-race`, curl,
ss. Для проверки отсоединённого XUDP нужен уже разрешённый `sudo -n ss -K`:
инструмент прерывает только проверенный транспорт Alice на loopback.
Сам отзыв выполняется через `rmu` без socket kill, SO_MARK и CAP_NET_ADMIN;
сервер и оба stock-клиента — обычные дочерние процессы. Сеть/SSH/firewall
хоста не меняются. REALITY использует public target `www.microsoft.com:443`.

Скрипт собирает чистый stock-клиент, применяет патч, запускает vet, полные
race-тесты затронутых подсистем, мутации в одноразовых копиях и короткую
проверку реального процесса с тремя потоками каждого пользователя.
Артефакты содержат только binaries, SHA256SUMS и агрегаты; закрытые config/keys
живут в отдельных temporary directories и туда не копируются.

Для ручной расширенной серии с ранее проверенным stock-клиентом:

```sh
python3 spikes/a0-01-engine/internal_probe.py \
  --server /private/path/xray-selective --server-sha256 <digest> \
  --client /private/path/stock-xray --client-sha256 <digest> \
  --source-commit <mimas-source-sha> --repeat 25 --flows 3 --udp-repeat 5 --detach \
  --out /private/path/internal-result.json
```

Нельзя считать сборку или unit tests доказательством успешного реального
отзыва. Завершённые измерения, включая неуспешные, сохраняются. Ошибка setup/API
прерывает серию; частичный набор не получает итогового успеха или p95.
При незавершённых потоках программа возвращает ошибку и не строит p95
по успешному подмножеству. Поля `*_states_at_ack` — первый снимок после
ответа API, а не измерение в точный момент ACK.
Известная upstream race `TestTagsCache` воспроизведена на нетронутом commit;
патч также переносит чтение указателя кэша под lock и исправляет неатомарные
stop-флаги этого теста, сохраняя 10 секунд/50 потоков нагрузки. Тест не пропускается.

Текущие доказательства и границы — [INTERNAL-REPORT.md](../INTERNAL-REPORT.md).
Продолжение учёта после принятия ADR-0008 — [ACCOUNTING-REPORT.md](../ACCOUNTING-REPORT.md).
Новый патч учитывает также workers task.Run, включая detached context;
build script проверяет common/task и запускает отдельную реальную серию counters.
