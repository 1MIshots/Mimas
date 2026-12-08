# Вход владельца в админку Mimas

Основной способ по [ADR-0026](../adr/0026-access-policies-admin-recovery.md)
— HTTPS через SSH-туннель. Сертификат проверяется браузером по имени
админки. В примерах замените `admin.example.com` на ваш поддомен,
`mimas-host` — на SSH-алиас сервера, а пути и имя службы — на те,
которые используются в вашей установке.

## 1. Выпустите сертификат через DNS

Нужен домен, где вы можете создавать DNS-записи. Проверка ACME DNS-01
использует TXT-запись. Для выпуска сертификата через DNS открывать
HTTP-порт админки или публиковать её A-запись не требуется.
[Как работает DNS-01](https://letsencrypt.org/docs/challenge-types/#dns-01-challenge)

Если Certbot установлен, разовый выпуск можно сделать на сервере панели.

```sh
sudo certbot certonly --manual --preferred-challenges dns -d admin.example.com
```

1. Certbot покажет имя и значение TXT-записи, обычно имя начинается с
   `_acme-challenge.admin`. Добавьте запись в панели вашего DNS.
2. Дождитесь, пока значение начнёт возвращаться через публичный DNS.
   Например, проверьте `nslookup -type=TXT _acme-challenge.admin.example.com`.
   Затем продолжите в окне Certbot.
3. Certbot укажет каталог сертификата. Нужны `fullchain.pem` и
   `privkey.pem`. Его имя может отличаться от поддомена. Для
   автоматического продления настройте DNS-плагин вашего провайдера.
   Ручной выпуск без автоматического обработчика DNS требует повторного
   подтверждения TXT при продлении. [Руководство Certbot](https://eff-certbot.readthedocs.io/en/stable/using.html#getting-certificates-and-choosing-plugins)

## 2. Укажите сертификат и адрес в настройках панели

На Linux закройте приватный ключ правами `600`. Его владелец должен
совпадать с пользователем, под которым работает панель. Для установки
через systemd имя пользователя покажет команда
`systemctl show mimas-panel --property=User,Group`. В примере пользователь
и группа — `mimas`. Укажите свою группу, под которой процесс может
пройти в каталог. В путях слева используйте каталог из вывода Certbot.

```sh
sudo install -d -o root -g mimas -m 0750 /etc/mimas-admin-tls
sudo install -o root -g mimas -m 0644 \
  /etc/letsencrypt/live/admin.example.com/fullchain.pem \
  /etc/mimas-admin-tls/fullchain.pem.next
sudo install -o mimas -g mimas -m 0600 \
  /etc/letsencrypt/live/admin.example.com/privkey.pem \
  /etc/mimas-admin-tls/privkey.pem.next
sudo mv -fT /etc/mimas-admin-tls/fullchain.pem.next /etc/mimas-admin-tls/fullchain.pem
sudo mv -fT /etc/mimas-admin-tls/privkey.pem.next /etc/mimas-admin-tls/privkey.pem
```

Добавьте блок `admin` в существующий `/etc/mimas/panel.json`.
Уберите прежний параметр `web_origins`, если он задан. Пример показывает
только добавляемые поля. Настройки БД, ключей и остальные поля берутся
из вашей установки.

```json
{
  "admin": {
    "hostname": "admin.example.com",
    "tunnel_listen": "127.0.0.1:8443",
    "tls_cert_file": "/etc/mimas-admin-tls/fullchain.pem",
    "tls_key_file": "/etc/mimas-admin-tls/privkey.pem"
  },
  "rate_limits": {
    "login_per_minute": 10,
    "integration_address_per_minute": 6000,
    "integration_token_per_minute": 3000
  }
}
```

В примере стандартные лимиты, поэтому этот блок можно опустить.
`login_per_minute` ограничивает установку и попытки входа с адреса.
У SSH-туннеля и прямого HTTPS отдельные счётчики. Два других значения
относятся к API бота. Для бота за прокси есть отдельная
[инструкция Nginx](nginx-integration.md).

Проверьте файл настроек командой `mimas-panel serve -config
/etc/mimas/panel.json -check-config`, запущенной от пользователя панели
в её обычной среде. Примените настройки штатным перезапуском службы.
При продлении повторите установку пары файлов. Панель увидит новую пару
при следующем TLS-подключении. После продления проверьте срок
сертификата на подключении через туннель. Для автоматического
продления этот шаг выполняет обработчик после успешного выпуска.
[Обновление и обработчики Certbot](https://eff-certbot.readthedocs.io/en/stable/using.html#renewing-certificates)

## 3. Откройте туннель из Windows

1. На компьютере откройте «Блокнот» от имени администратора. Через меню
   «Открыть» выберите файл
   `C:\Windows\System32\drivers\etc\hosts`. Если его не видно,
   в списке типов файлов выберите «Все файлы». Добавьте одну строку и
   сохраните исходный файл `hosts`. [Права на файл hosts в Windows](https://learn.microsoft.com/en-us/troubleshoot/windows-server/networking/cannot-modify-hosts-lmhosts-files)

   ```text
   127.0.0.1 admin.example.com
   ```

2. В PowerShell запустите туннель и оставьте окно открытым.

   ```powershell
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8443:127.0.0.1:8443 mimas-host
   ```

   Первый адрес и порт — на вашем компьютере, второй — на сервере.
   Если 8443 занят, выберите свободный порт и согласуйте его в
   `tunnel_listen`, обеих частях команды и адресе браузера.
   [Параметр SSH -L](https://man.openbsd.org/ssh#L)

3. Откройте `https://admin.example.com:8443`. Проверьте имя и
   сертификат в адресной строке. Когда UI будет подключён, войдите со
   своим паролем, затем введите код TOTP. Для первого аккаунта понадобится
   токен установки, который выпускается на сервере. [Команда выпуска
   токена, шаг 1](../../panel/README.md#первый-администратор-и-вход-adr-0017)

   До подключения UI доступность административного API можно проверить
   в PowerShell.

   ```powershell
   curl.exe -i https://admin.example.com:8443/api/v1/whoami
   ```

   `401 unauthenticated` здесь значит, что TLS и маршрут сработали.
   В Firefox тот же адрес показывает этот ответ как JSON, без
   предупреждения о сертификате.
   После работы выйдите из админки и закройте туннель клавишами `Ctrl+C`.

   Первого администратора до появления UI создают на сервере: токен
   установки и запрос `POST /api/v1/setup` на административный адрес
   (`curl --resolve admin.example.com:8443:127.0.0.1 https://admin.example.com:8443/…`).
   На `listen` при блоке `admin` установки нет. [Команды
   установки](../../panel/README.md#первый-администратор-и-вход-adr-0017).
   Проверка этой инструкции на тестовом VPS —
   [`ADMIN-ACCESS-CHECK-REPORT.md`](../../panel/ADMIN-ACCESS-CHECK-REPORT.md).

## Проверка: cookie не уходит другой программе (по желанию)

Сценарий 2 ADR-0026 можно повторить на своём компьютере. Нужен Python 3.
Программа-маркер изображает постороннюю программу на `localhost` и
записывает имена cookie, без значений.

1. В PowerShell, в каталоге с копией `panel/tools/cookie_marker.py`,
   сделайте одноразовый сертификат. `openssl` есть в Git for Windows.

   ```powershell
   & 'C:\Program Files\Git\usr\bin\openssl.exe' req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost -keyout key.pem -out cert.pem
   ```

2. Запустите маркер и оставьте окно открытым.

   ```powershell
   python cookie_marker.py --log marker.ndjson --http 3000 --https 3443 --cert cert.pem --key key.pem
   ```

3. Войдите в админку и в том же браузере откройте `http://localhost:3000/`,
   `http://127.0.0.1:3000/`, `http://admin.example.com:3000/` и
   `https://admin.example.com:3443/`.
4. Остановите маркер (`Ctrl+C`) и откройте `marker.ndjson`. В строках
   `"event": "request"` поле `cookie_names` не должно содержать
   `__Host-mimas_session`. Для адресов с именем админки ожидаются
   `tls_on_http_port` (браузер с HSTS сам перешёл на TLS) и
   `tls_handshake_failed` (сертификат не тот). Удалите журнал, ключ и
   сертификат.

Результаты прогона —
[`ADMIN-BROWSER-CHECK-REPORT.md`](../../panel/ADMIN-BROWSER-CHECK-REPORT.md).

## Прямой HTTPS по желанию

Оставьте `tunnel_listen`. Добавьте к блоку `admin` два поля, заменив
пример адреса на собственный разрешённый исходящий IP. В примере выбран
порт 9443, чтобы он мог работать рядом с обычным HTTPS на порту 443.
Если 9443 уже использует канал нод или другая служба, выберите другой
свободный порт. В DNS направьте имя админки на сервер панели.

```json
{
  "https_listen": "0.0.0.0:9443",
  "allowed_ips": ["203.0.113.8"]
}
```

Подключайтесь к `https://admin.example.com:9443` с разрешённого адреса.
Для порта 443 адрес пишется без порта. Запись `hosts` из шага 3 ведёт
на ваш компьютер. Для прямого входа используйте компьютер, где действует
публичная DNS-запись, либо временно уберите запись из `hosts` и верните
её перед следующим входом через туннель. Nginx обслуживает
отдельный вход бота. [Настройка Nginx для интеграции](nginx-integration.md)

## Если вход не проходит

| Симптом | Что проверить |
|---|---|
| `403 host_not_allowed` | Сверьте имя в адресной строке с `admin.hostname` и порт с выбранным listener. Для туннеля проверьте строку в `hosts` и совпадение обоих портов в SSH-команде. |
| `429 rate_limited` | Дождитесь количества секунд из `Retry-After` и повторите один раз. В браузере заголовок можно посмотреть в инструментах разработчика на вкладке «Сеть». |
| Браузер сообщает об ошибке сертификата | Сверьте имя, срок, системное время и полную цепочку. На сервере проверьте, что процесс читает оба файла, приватный ключ имеет права `600`, а журнал панели подтверждает применение новой пары. Продолжайте вход после исправления ошибки TLS. |
| Прямое подключение закрывается до страницы | Проверьте текущий внешний адрес клиента и `admin.allowed_ips`. Для диагностики войдите через SSH-туннель. |

## Если потерян доступ

Восстановление требует доступа к серверу панели по SSH. Оно заменяет
пароль учётной записи, сбрасывает TOTP и коды восстановления и завершает
её активные сессии. [ADR-0026, шаг 10г](../adr/0026-access-policies-admin-recovery.md#восстановление-доступа-администратора-r16)

Запрос восстановления принимает только административный вход (SSH-туннель
или прямой HTTPS). Если в настройках нет блока `admin` (режим A1), `listen`
ответит 404: сначала выполните шаги 1–3 этой инструкции.

1. На сервере выпустите токен от имени пользователя панели. Подставьте имя
   своей активной учётной записи, путь к программе и закрытый каталог,
   куда этот пользователь может записать файл. В примере пользователь
   Linux — `mimas`, а имя учётной записи в панели — `admin`.

   ```sh
   sudo -u mimas -- /usr/local/bin/mimas-panel recovery-token \
     -config /etc/mimas/panel.json -account admin \
     -out /var/lib/mimas/admin-recovery-token
   ```

   Команда создаёт новый файл с правами `600`. Если имя занято, выберите
   новый путь. Токен действует один час по умолчанию и принимается один раз.

2. Откройте туннель из шага 3. Во втором окне PowerShell прочитайте токен
   через SSH и передайте его вместе с новым паролем по HTTPS. Команда
   чтения предполагает, что SSH-учётной записи разрешён `sudo -n -u mimas`
   для этого файла. Если вы входите по SSH уже как пользователь панели,
   используйте `cat` без `sudo`. При отказе в доступе выполните шаг
   из SSH-учётной записи с разрешённым чтением файла.

   ```powershell
   $tokenLines = ssh -T mimas-host 'sudo -n -u mimas -- cat /var/lib/mimas/admin-recovery-token'
   if ($LASTEXITCODE -ne 0 -or -not $tokenLines) { throw 'Токен не прочитан' }
   $token = ($tokenLines -join '').Trim()
   $password = Read-Host 'Новый пароль, минимум 15 символов' -AsSecureString
   $previousEncoding = $OutputEncoding
   try {
       $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
       $credential = [pscredential]::new('recovery', $password)
       @{
           recovery_token = $token
           password = $credential.GetNetworkCredential().Password
       } | ConvertTo-Json -Compress |
           curl.exe --noproxy '*' --silent --show-error --fail-with-body `
             -H 'Content-Type: application/json' --data-binary '@-' `
             'https://admin.example.com:8443/api/v1/recovery'
   } finally {
       $OutputEncoding = $previousEncoding
       $password.Dispose()
       Remove-Variable tokenLines, token, password, credential -ErrorAction SilentlyContinue
   }
   ```

   `Read-Host` скрывает пароль при вводе. JSON передаётся по стандартному
   вводу, поэтому пароль и токен не попадают в аргументы `curl.exe`
   или историю команд. При успехе ответ `200` содержит имя учётной записи.

3. После успеха удалите использованный файл на сервере.

   ```sh
   sudo -u mimas -- rm -- /var/lib/mimas/admin-recovery-token
   ```

4. Войдите новым паролем и снова настройте TOTP. Сохраните новые
   одноразовые коды восстановления. [Настройка TOTP](../../panel/README.md#totp-adr-0023-шаг-4-a2)

| Ответ | Действие |
|---|---|
| `400` | Проверьте поля запроса и длину пароля. При отклонённом пароле токен остаётся действительным до истечения срока. |
| `401 invalid_credentials` | Проверьте, что прочитали новый файл для активной учётной записи. Для истёкшего или уже использованного токена выпустите новый. |
| `429 rate_limited` | Дождитесь интервала из `Retry-After` и повторите запрос один раз. |

Событие `admin.recover` появляется в аудите с автором `host`. В
«Требует внимания» (`GET /api/v1/alerts`) появляется запись
`admin.recovered`; она остаётся там, пока Administrator не отметит, что
видел (`POST /api/v1/alerts/{id}/acknowledge` с числом повторений). Если
восстановление делали не вы, смените пароли и проверьте, у кого есть
доступ к серверу.
