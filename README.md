# Mimas

**Последнее уточнение владельца:** вся существующая панель подписок
объединяется с техническим контуром Mimas. Сокращённый макет не определяет
объём. [Полный реестр функций](docs/integration/subscription-parity.md),
[пересмотренный план](docs/plan/unified-product.md) и
[передача Claude](docs/handoffs/unified-product-claude.md).
Исключён только внешний marketplace API; денежное партнёрство и рефералы сохраняются.


**Новое направление, 2026-12-04:** единая Mimas заменяет собственную
коммерческую панель и Remnawave; неиспользуемый marketplace/партнёрский API
исключён. [Решение](docs/adr/0032-unified-product-scope.md),
[план объединения](docs/plan/unified-product.md),
[передача Claude](docs/handoffs/unified-product-claude.md) и
[справочный снимок](docs/reference/deployed-panel-2026-12-04/README.md).
Это целевая граница; существующая реализация продолжает развиваться поэтапно.
Внешний вид по референсам владельца: [спецификация и макет](docs/ux/unified-panel-design.md),
[решение о визуальном направлении](docs/adr/0033-unified-panel-visual-direction.md).


Self-hosted система управления сетевыми нодами, движками (Xray-core, sing-box), техническими пользователями, подписками, профилями и политиками.

**Статус:** Foundation A2 в работе; актуальное состояние —
[PROJECT_STATE.md](docs/PROJECT_STATE.md). A0 завершена, результаты —
[сводка A0](docs/a0-summary.md). Единый продукт пока находится на этапе
проектирования; этот репозиторий не является готовой заменой рабочей панели.

- Требования: [`docs/spec/mimas-tz.md`](docs/spec/mimas-tz.md)
- Решения: [`docs/adr/`](docs/adr/README.md)
- Совместимость (только проверенное): [`docs/compatibility.md`](docs/compatibility.md)
- Продолжение разработки: [`docs/runbooks/development-handoff.md`](docs/runbooks/development-handoff.md)
- Runbooks: [`docs/runbooks/`](docs/runbooks/)
- Компоненты агента: [`agent/README.md`](agent/README.md) — журнал команд
  на SQLite, подготовка части R12 до фазы B.

Лицензия пока не выбрана (см. ADR-0004).
