# Как выгрузить журнал аудита Mimas

Начните с полной сессии Administrator и подтвердите её свежим кодом TOTP
через `POST /api/v1/sessions/current/confirmation`. Инструкция входа и
поля ответа — в [документации панели](../../panel/README.md).

## Скачать журнал в один файл

Выполните на своём компьютере в Bash, например в WSL. Замените
`https://admin.example.net` на HTTPS-адрес панели. По запросу введите поле
`token` **той же полной сессии**, которую только что подтвердили. Ввод
скрыт, токен передаётся curl через stdin. Запустите сразу после
подтверждения, оно действует пять минут.

```bash
MIMAS_URL='https://admin.example.net' bash <<'BASH'
set -euo pipefail
umask 077
read -rsp 'Токен подтверждённой сессии Administrator: ' audit_session </dev/tty
printf '\n'
if [[ ! $audit_session =~ ^mimas_ses_[A-Za-z0-9_-]+$ ]]; then
    printf '%s\n' 'Нужен токен полной сессии из ответа входа.' >&2
    exit 1
fi

audit_tmp=$(mktemp -d .mimas-audit.XXXXXXXX)
trap 'rm -f -- "$audit_tmp/headers" "$audit_tmp/page" "$audit_tmp/export"; rmdir -- "$audit_tmp"' EXIT
: > "$audit_tmp/export"
audit_after=0
audit_through=''
audit_header() {
    awk -v name="$1" 'tolower($1) == name ":" {sub(/\r$/, "", $2); value=$2} END {print value}' "$audit_tmp/headers"
}
while :; do
    audit_query="limit=500&after=$audit_after"
    if [[ -n $audit_through ]]; then audit_query+="&through=$audit_through"; fi
    printf 'header = "Authorization: Bearer %s"\n' "$audit_session" |
        curl -q --config - --proto '=https' --silent --show-error --fail --max-time 60 \
            --request POST --dump-header "$audit_tmp/headers" --output "$audit_tmp/page" \
            "${MIMAS_URL%/}/api/v1/audit/export?$audit_query"
    audit_ceiling=$(audit_header x-mimas-audit-through)
    if [[ $(audit_header content-type) != application/x-ndjson ||
          ! $audit_ceiling =~ ^(0|[1-9][0-9]{0,18})$ ||
          ( -n $audit_through && $audit_through != "$audit_ceiling" ) ]]; then
        printf '%s\n' 'Панель вернула неверный формат или границу экспорта.' >&2
        exit 1
    fi
    audit_through=$audit_ceiling
    cat -- "$audit_tmp/page" >> "$audit_tmp/export"
    audit_next=$(audit_header x-mimas-next-after)
    if [[ -z $audit_next ]]; then break; fi
    if [[ ! $audit_next =~ ^[1-9][0-9]{0,18}$ ]] || (( audit_next <= audit_after || audit_next > audit_through )); then
        printf '%s\n' 'Панель вернула неверный курсор экспорта.' >&2
        exit 1
    fi
    audit_after=$audit_next
done
ln -T -- "$audit_tmp/export" mimas-audit.ndjson
printf '%s\n' 'Сохранено в mimas-audit.ndjson'
BASH
```

Файл появляется в текущем каталоге после скачивания всех страниц. Если
файл с таким именем уже есть, выберите другой каталог. При HTTP 403
проверьте роль, подтвердите сессию снова и запустите команду ещё раз.
При обрыве связи или отказе частичный файл удаляется.

## Запросы для клиентов панели

`POST /api/v1/audit/export` принимает `after`, `limit` от 1 до 500
(по умолчанию 100), `action` и `target_id`, как обычное чтение аудита.
Тело запроса пустое. При входе через cookie действуют обычные проверки
`Host`, `Origin` и `X-Mimas-CSRF`.

Ответ 200 — скачиваемый `application/x-ndjson`. Одна строка содержит
одну запись того же формата, что у обычного чтения. Пустая страница
содержит 0 байт. Порядок всегда по возрастанию ID.

1. Сохраните `X-Mimas-Audit-Through` с первой страницы. Это последний ID,
   который экспорт может включить.
2. Пока есть `X-Mimas-Next-After`, передавайте его как `after`, а
   сохранённую границу как `through`. Оставляйте фильтры прежними.
   Отсутствие `X-Mimas-Next-After` означает конец выгрузки.
3. Сохраняйте страницы в файл в порядке получения. Если клиент повторяет
   запрос после обрыва, добавляйте только полностью полученную страницу.

Новые записи, включая события о самом экспорте, остаются выше границы.
Очистка по сроку хранения по-прежнему действует между запросами. Долгая
выгрузка может не включить строки, которые успела удалить очистка.

Перед выдачей каждой страницы панель фиксирует `audit.export` с автором,
границами, первым и последним ID и количеством записей. `prepared`
означает, что страница была подготовлена и запись сохранена. Полноту
скачивания проверяет клиент. При ошибке фиксации аудита ответ содержит
только ошибку.
