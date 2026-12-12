#!/bin/sh
# Executed by systemd-run as a transient, unprivileged user on mimas-test.
# stdin: two length-delimited binaries, then JSON from the test operator.
set -eu
umask 077
export PATH=/usr/lib/postgresql/18/bin:/usr/bin:/bin
test "$(id -u)" -ne 0
test "$(ip -o link show | wc -l)" -eq 1
ip link show lo >/dev/null
test "$(df -Pk /var/tmp | awk 'END {print $4}')" -gt 524288
dir=$(mktemp -d /var/tmp/mimas-drill.XXXXXXXX)
cd "$dir"
export HOME="$dir" TMPDIR="$dir" GOMAXPROCS=2
head -c "$1" > panel
head -c "$2" > worker
printf '%s  panel\n%s  worker\n' "$3" "$4" | sha256sum --check --status
chmod 700 panel worker
openssl rand -hex 32 > password
initdb -D db --locale=C --encoding=UTF8 --auth-local=peer --auth-host=scram-sha-256 --pwfile=password >/dev/null
pg_ctl -D db -l "$dir/postgres.log" -o "-h 127.0.0.1 -k $dir -p 55431 -c shared_buffers=16MB -c max_connections=35 -c jit=off" -w start >/dev/null
trap 'pg_ctl -D db -m fast -w stop >/dev/null' EXIT
export MIMAS_TEST_DATABASE_REQUIRED=1
MIMAS_TEST_DATABASE_URL="postgres://$(id -un):$(cat password)@127.0.0.1:55431/postgres?sslmode=disable"
export MIMAS_TEST_DATABASE_URL
export MIMAS_DRILL_WORKER=1
./worker -test.run '^TestRestoreHostWorker$' -test.timeout 5m
trap - EXIT
pg_ctl -D db -m fast -w stop >/dev/null
