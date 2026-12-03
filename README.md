# Mimas

Self-hosted система управления сетевыми нодами, движками (Xray-core, sing-box), техническими пользователями, подписками, профилями и политиками.

**Статус:** фаза A0 (проверка реализуемости). Есть экспериментальные реализации
канала, компилятора, квот/restore и установщика с результатами испытаний.
Готовность и условия перехода к Foundation A1 — в [сводке A0](docs/a0-summary.md).

- Требования: [`docs/spec/mimas-tz.md`](docs/spec/mimas-tz.md)
- Решения: [`docs/adr/`](docs/adr/README.md)
- Совместимость (только проверенное): [`docs/compatibility.md`](docs/compatibility.md)
- Продолжение разработки: [`docs/runbooks/development-handoff.md`](docs/runbooks/development-handoff.md)
- Runbooks: [`docs/runbooks/`](docs/runbooks/)
- Компоненты агента: [`agent/README.md`](agent/README.md) — журнал команд
  на SQLite, подготовка части R12 до фазы B.

Лицензия пока не выбрана (см. ADR-0004).
