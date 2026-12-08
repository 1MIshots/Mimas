# Веб-интерфейс Mimas

React + TypeScript ([ADR-0022](../docs/adr/0022-web-interface.md)). Node.js
нужен только для сборки (версия — `.node-version`); панель встраивает
готовые файлы и отдаёт их сама на административном адресе
(`https://admin.<домен>:8443`). Отчёт — [`panel/UI-REPORT.md`](../panel/UI-REPORT.md).

## Сборка и проверки

```sh
bash web/check.sh        # всё: зависимости, типы, тесты, axe-core, мутации, сборка, go build -tags webui
```

Панель с интерфейсом собирается после `npm run build` с тегом `webui`:

```sh
go build -tags webui -o mimas-panel ./panel/cmd/mimas-panel
```

Без тега встраивается заглушка «Веб-интерфейс не собран»: обычной
Go-разработке и мутациям панели Node не нужен.

## Зависимости

- Прямые пакеты — только из `approved-dependencies.txt`, у каждого ссылка
  на принятый ADR. Новый пакет — сначала новый ADR.
- Точные версии; реестр всех пакетов lockfile — `DEPENDENCIES.md`
  (`python3 tools/check_deps.py --write` после изменения lockfile).
- Установка только `npm ci --ignore-scripts`; `.npmrc` выключает скрипты
  и для `npm install`.

## Правила кода

- Ни встроенных скриптов, ни атрибута `style`: панель отдаёт UI под CSP без
  `unsafe-inline`.
- Тексты — в `src/i18n.ts` на двух языках; ключ без перевода не
  собирается.
- CSRF-токен сессии хранится только в памяти страницы (ADR-0023 п. 15).
- Статусы различаются не только цветом; у каждого поля подпись.
