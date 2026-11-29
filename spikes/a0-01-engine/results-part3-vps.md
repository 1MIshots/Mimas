# A0-01 part 3 — ending active sessions (MIM-SUB-003)

- Date (UTC): 2026-11-27T18:31:32Z
- Host: Ubuntu 24.04 LTS, kernel 6.8.0-31-generic, 2 vCPU
- Xray 26.10.31 (Xray, Penetrates Everything.) a4a3dff (go1.27.3 linux/amd64); REALITY target: www.microsoft.com:443; SHA-256 `e4bd9119f50ae7c41658b1abd0679ae06f98bd864a2907ff33f2f2cf7081b214`
- Downloads: 64 MiB, source throttled to 16 KiB / 50 ms; curl is not throttled. Both streams must grow before the action. Observation: 10 s.
- A stopped payload is not a per-user transport-close API. Restart kills the whole server process.

| # | Mechanism | alice's running download | bob's running download | alice new connection | bob new connection |
|---|---|---|---|---|---|
| M1 | `rmu` only | still running after 10 s | running | refused (73 ms) | ok (73 ms) |
| M2 | `rmu` + routing rule user→blackhole (`adrules`) | still running after 10 s | running | refused (72 ms) | ok (81 ms) |
| M3 | `rmu` + `sib` (block source IP; on loopback alice and bob share it, as behind NAT) | still running after 10 s | running | refused (81 ms) | **broken** |
| M4 | remove + re-add the inbound without alice (`rmi` + `adi`) | still running after 10 s | running | refused (65 ms) | ok (74 ms) |
| M5 | restart Xray with a re-materialized config without alice | payload stopped <= 0 ms after action start | **payload stopped <= 0 ms after action start** | refused (3016 ms) | ok (3378 ms) |

**Revocation of new connections (`rmu` → first refused probe), 25 runs:** {"max": 177, "min": 147, "n": 25, "p50": 156, "p95": 172, "p99": 177}
All samples include API + the refused bob probe + a successful alice health probe (milliseconds). Percentiles: nearest rank.

**Validated restart, 1000 users, 20 runs, API port ready (ms):** {"max": 416, "min": 168, "n": 20, "p50": 212, "p95": 318, "p99": 416}
**Validated restart → bob reconnected and alice refused (ms):** {"max": 6696, "min": 6448, "n": 20, "p50": 6505, "p95": 6620, "p99": 6696}

Probe = HTTP request through the client (3 s timeout, every 50 ms); the time includes the API call. Loopback only: real network latency is not included.
Restart samples include materialization, config validation, stop/start and health probes. This is not Panel-to-Node latency; no production Agent, persistent Access State, quotas or clock faults are exercised.

## Примечание к сырому выводу

Прогон завершился с кодом 0; после него тестовых Xray, curl и HTTP-источника
не осталось. Строка M5 `payload stopped <= 0 ms` содержит ошибку представления:
после действия скрипт брал новый размер файла, но оставлял прежнюю временную
метку. Она означает отсутствие дальнейшего роста, **не нулевое время закрытия**.
В итоговом `sessions.sh` числовое утверждение убрано, осталось наблюдение
«нет роста в течение 1,5 с». Остальная методика не менялась. Сырые строки выше
сохранены, чтобы исправление не выглядело новым измерением.

Консервативная граница для выхода старого серверного процесса получена
отдельной серией рестартов: он завершается до готовности нового API
(p95 318 мс, максимум 416 мс от начала материализации). Для клиента это
не время завершения собственного SOCKS-процесса и не гарантия отсутствия
ранее накопленных буферов. Сквозная проверка повторного доступа — отдельно,
p95 6620 мс, максимум 6696 мс.
