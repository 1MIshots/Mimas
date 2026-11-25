# A0-01 Engine — запуск

> Пошаговая инструкция для запуска на VPS: [`docs/runbooks/vps-testing-guide.md`](../../docs/runbooks/vps-testing-guide.md).

Скрипт проверяет на Xray-core: добавление и удаление пользователей без рестарта, время отзыва, поведение активных сессий, точность счётчиков, поведение при рестарте.

**Безопасность.** Всё слушает только `127.0.0.1`. Порты не открываются, firewall, SSH и systemd не меняются, root не нужен. Только для **тестового** сервера.

## На тестовом VPS (Ubuntu 22.04 / 24.04)

```sh
sudo apt-get install -y curl unzip python3      # если чего-то нет
git clone https://github.com/1MIshots/Mimas.git && cd Mimas   # нужен доступ к приватному репозиторию
# Хеш — со страницы релиза: https://github.com/XTLS/Xray-core/releases/tag/v26.10.31
# (файл Xray-linux-64.zip.dgst, строка SHA2-256). Проверено 2026-11-25:
XRAY_SHA256=e4bd9119f50ae7c41658b1abd0679ae06f98bd864a2907ff33f2f2cf7081b214 \
TARGET=www.microsoft.com:443 \
  bash spikes/a0-01-engine/run.sh
```

Если клонировать репозиторий неудобно, скопируйте один файл `run.sh` (например, через `scp`).

Результат: `~/mimas-a0-01/results.md`. Пришлите его содержимое. Ключей там нет, а UUID одноразовые. **Не присылайте** файлы из `~/mimas-a0-01/cfg/`: в них приватные ключи.

Переменные окружения: см. заголовок `run.sh`.

## Без доступа в интернет с хоста

`LOCAL_TARGET=1` поднимает локальный TLS-target и требует строки `127.0.0.1 reality.test` в `/etc/hosts`. Так выполнена часть 1 — см. [REPORT.md](REPORT.md).

## Уборка

```sh
rm -rf ~/mimas-a0-01
```
