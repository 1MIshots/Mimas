# A0-02 Channel — отчёт спайка

- **Статус:** loopback и прямой Windows↔VPS подтверждены; 60 команд/60 уникальных выполнений, разрыв до ACK, журнал, polling и периодический heartbeat с конечным хешем. Контракты 2/1 проверены, в том числе неизменённым прежним клиентом. Обычный путь через Happ TUN даёт таймаут; причина внутри этого пути неизвестна. Длительный простой, смена NAT и Nginx открыты. См. `NETWORK-REPORT.md` и `HEARTBEAT-REPORT.md`.
- **Дата обновления:** 2026-11-28
- **Требования:** MIM-NODE-001, MIM-NODE-002, MIM-NODE-004 (контракты A0 2/1, не выпущенные Agent), MIM-NODE-007, §3.1, §11.1 ТЗ
- **Окружение:** Go 1.24.7, только стандартная библиотека: `crypto/tls`, `net/http` с HTTP/2. Реальный TLS 1.3 через `httptest`, без моков криптографии.
- **Запуск:** `go test -race -count=1 ./spikes/a0-02-channel/...`; исходные транспортные тесты дополнены сетевым пробником и проверками привязки исходного адреса.

## Что проверено

| Вопрос A0-02 | Тест | Результат |
|---|---|---|
| Регистрация по одноразовому токену с TTL и привязкой к ноде | `TestTokenIsSingleUse`, `TestTokenExpires`, `TestUnknownTokenRejected`, `TestTokenOnlyForExistingNode` | повтор и просроченный токен отклоняются; хранится только SHA-256 токена |
| Ключ ноды не покидает ноду; идентичность назначает панель | `TestCSRSubjectCannotChooseIdentity` | нода присылает CSR; URI в CSR игнорируется |
| Доверие к панели при регистрации (подмена панели) | `TestEnrollRefusesPanelWithWrongPin`, `TestPinnedVerifierRejectsOtherCA` | нода принимает панель только с закреплённым отпечатком CA; токен при этом не расходуется |
| Явный исходный адрес без ослабления доверия | `TestEnrollmentUsesProvidedDialerAndKeepsTokenOnBindFailure`, `TestBoundEnrollmentStillChecksPinBeforeSendingToken`, `TestProbeCanBindSourceAddress` | ошибка bind и неверный CA отклоняются до расходования токена; 60 команд выполняются с привязанным адресом |
| Замена VPS / отзыв | `TestReEnrollRevokesOldCert`, `TestRevokedCertNotAuthorized`, `TestRevokedNodeLosesAccess` | повторная регистрация отзывает старый сертификат |
| mTLS, идентичность только из сертификата | `TestControlRequiresClientCert`, `TestForeignCAClientCertRejected` | без сертификата — 401; сертификат чужого CA не проходит TLS |
| Нода не может выдать себя за другую и не видит чужие команды | `TestNodeCannotImpersonateOrSeeOthers`, `TestAckClaimingAnotherNodeRejected` | `node_id` в конверте обязан совпадать с сертификатом, иначе 403 |
| Порядок | `TestStreamDeliversInOrderOverHTTP2`, `TestGapIsRejectedThenFilled` | seq без пропусков; пропуск → отказ с `retry`, панель досылает |
| Повторная доставка без повторного выполнения | `TestStreamLostAckRedeliveredNotReExecuted`, `TestPollingLostAckRedeliveredNotReExecuted`, `TestRedeliveryDoesNotReExecute`, `TestIdempotencySurvivesRestart` | выполнено ровно один раз, в том числе после рестарта агента |
| delivered ≠ applied | те же тесты | без ACK панель показывает `delivered`, а не успех |
| Сбой между приёмом и результатом | `TestCrashAfterAcceptNeedsReconcile` | намерение сохраняется до выполнения; после сбоя — `needs_check`, слепого повтора нет |
| Deadline, checksum, закрытый список операций, дрейф часов, версия протокола | `TestExpiredDeadlineFailsWithoutExecution`, `TestChecksumMismatchFails`, `TestUnknownKindRejected`, `TestClockSkewRejected`, `TestUnsupportedProtocolVersionRejected` | всё отклоняется до выполнения |
| **Эпоха управления и fencing (MIM-NODE-007)** | `TestHigherEpochNeedsSignedAdvance`, `TestForgedAdvanceRejected`, `TestAdvanceFencesOldEpochAndPersists`, `TestStalePanelIsFencedByNode` | см. схему ниже |
| Резервный транспорт с тем же контрактом | `TestStreamAndPollingShareOneContract`, `TestRunFallsBackToPolling` | polling продолжает ту же последовательность; при недоступном потоке `Run` переходит на polling |
| Ограниченные очереди | `TestQueueIsBounded` | `ErrQueueFull` при превышении лимита |
| Heartbeat без команд, offline и часы | `TestHeartbeatIdleStreamAndPolling`, `TestHeartbeatTTLAndReplay`, `TestHeartbeatClockDriftIsDistinctFromLiveness` | таймер в stream/poll, истечение LastSeen, повтор не продлевает доступность; большой дрейф отмечен отдельно |
| Применённое состояние и конкуренция | `TestHeartbeatCanReadApplyingStateWhileHandlerIsBusy`, `TestNormalizedAccessHashBindsContentAndOrder` | снимок не блокируется долгим handler и не показывает частично применённую версию; нормализованный хеш детерминирован |
| N/N−1 и возможности | `TestPanelNWithUnmodifiedPreviousNode`, `TestHighestMutualVersionIsUsedOnBothTransports`, `TestCapabilitiesRejectBeforeAllocatingSequence`, `TestPendingUnsupportedCommandDoesNotReachNode` | прежний клиент из Git работает с новой Panel; неподдерживаемая операция не меняет активную ревизию, отказ до seq; причина несовместимости видна |
| Переподключение без лавины повторов | `TestBackoffFullJitter` | экспоненциальная задержка с full jitter в пределах `[0, min(max, base·2ⁿ)]` |
| Задержка доставки онлайн-ноде (§2.1, p95 ≤ 5 с) | `TestMeasureStreamDelivery` | loopback, 500 последовательных команд: p50 0,70 мс, **p95 1,86 мс**, p99 2,43 мс, max 3,94 мс |

Тесты проверены мутациями: 9 проверок безопасности по очереди ослаблялись, и каждый раз падал хотя бы один тест. Изначально два мутанта прошли незамеченными. Один не компилировался (ошибка самой мутации), второй выявил настоящий пробел: в тестах не было подтверждения с чужим `node_id`. На это добавлен тест.

Дополнительно три новых мутанта — игнорирование явного dialer, отключение
проверки CA в ветке с dialer и потеря выбранного адреса на контрольных
соединениях после enrollment — пойманы соответствующими тестами (3/3). Скрипт
`mutation_check.py` выполняет их в отдельных копиях; исходная защита не меняется.
Эти три проверки включены в CI. После реализации heartbeat и контрактов 2/1
набор расширен до **13 мутаций, 13/13 пойманы**; подробности и сетевой прогон
с 10 heartbeat — в `HEARTBEAT-REPORT.md`.

## Предлагаемые решения (кандидаты в ADR канала)

1. **Транспорт:** HTTP/2 full-duplex поток с NDJSON-конвертами плюс HTTPS polling с теми же обработчиками. Всё на стандартной библиотеке Go, без gRPC, protoc и сторонних зависимостей. ТЗ предварительно предпочитает gRPC; в первоначальном эксперименте сравнение с ним не проводилось. Нужные свойства (поток в обе стороны, mTLS, порядок, резервный транспорт) получены без него. **Рекомендация:** зафиксировать в ADR HTTP/2 + JSON. Формат конверта можно позже заменить на protobuf без смены семантики.
2. **mTLS завершается в Go-сервисе** на выделенном endpoint (первый вариант §3.1). Идентичность берётся только из `VerifiedChains` (URI SAN `mimas://node/<id>`) и сверяется с реестром: текущий серийный номер, не отозван. Заголовкам не доверяем. Вариант с завершением TLS на Nginx не проверялся.
3. **Fencing эпохи:**
   - Обычная команда принимается только при **равной** эпохе; меньшая отклоняется как устаревшая. Более высокая принимается только после `EpochAdvance`, подписанного офлайн-ключом восстановления (Ed25519), публичная часть которого закрепляется при регистрации. Исправлена прежняя неточная формулировка отчёта; код уже проверял равенство.
   - Эпоха и журнал сохраняются до отправки ответа; после смены эпохи seq начинается заново.
   - Панель, узнав из `Hello`, что нода уже на большей эпохе, отказывает (409, `ErrFenced`) и не выдаёт команды.
   - Восстановленная из старого бэкапа панель не может ни понизить, ни сама повысить эпоху: ключа восстановления у неё нет.
4. **Идемпотентность:** журнал `command_id → результат` на ноде. Порядок записи: намерение → выполнение → результат → ACK. Сбой посередине даёт `needs_check` и сверку, а не повторное выполнение.

## Что не проверено (передаётся дальше)

- [x] Прямой публичный TLS/HTTP2: Windows → Ethernet с частным IPv4 → 443 VPS, 60/60, настоящий TCP-close до ACK; SSH-forward проверен отдельно. Обычный маршрут через Happ TUN по-прежнему даёт таймаут (`NETWORK-REPORT.md`).
- [ ] Длительный простой соединения, смена NAT и точная причина таймаута пути Happ. Один успешный прогон не подтверждает эти свойства.
- [ ] Вариант TLS на Nginx с закрытым upstream (§3.1, альтернатива).
- [ ] gRPC для сравнения, если ADR всё же будет его рассматривать.
- [ ] Настоящий адаптер должен поставлять digest полного нормализованного разрешения и наблюдённые Engine Capabilities. Передача хеша/статуса, таймер и отдельный дрейф уже проверены; это не реализация AuthorizationLease или NTP.
- [ ] Совместимость выпущенных бинарных Agent и эксплуатационное обновление. Контракты A0 2/1 и неизменённый старый клиент подтверждены; старый клиент не отправляет heartbeat, обновлять сначала Panel.
- [ ] Очередь панели сейчас в памяти. В Foundation — в PostgreSQL, с transactional outbox.
- [ ] Обрезка журнала идемпотентности по возрасту и эпохе.
- [ ] Процедура обращения с ключом восстановления: кто хранит, как доставляется публичная часть установщиком, ротация. Связано с A0-04 и A0-06.
- [ ] Нагрузка: 50 нод одновременно (MIM-PERF-001).

## Решение (предварительное)

**Go** по A0-02: идентичность, порядок, повторная доставка и восстановление эпохи подтверждены. Блокеров нет. Выбор транспорта и схемы fencing выносится в ADR после ревью владельцем.
