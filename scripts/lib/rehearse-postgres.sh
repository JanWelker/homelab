#!/bin/sh
# Inside the isolated check pod only. All paths are below its scratch mounts.
set -eu
umask 077
exec 3>&1 >/dev/null 2>&1
step() { printf '%s\n' "$1" >&3; }
export LC_ALL=C PGUSER=postgres PGHOST="$PWD/work/private" PGPORT=55432
case "$1" in
    umami) export PGDATABASE=umami; table=website ;;
    advent-wollbi) export PGDATABASE=payload; table=pages ;;
    *) exit 1 ;;
esac

control() {
    pg_controldata "$1" | awk -F ': *' -v key="$2" '$1 == key {print $2}'
}

check_data() {
    data=$1/pgdata
    [ -d "$data" ] && [ ! -L "$data" ] || exit 1
    [ "$(stat -c %u "$data")" = "$(id -u)" ]
    [ "$(cat "$data/PG_VERSION")" = "$(postgres -V | awk '{split($3,v,"."); print v[1]}')" ]
    [ -d "$data/pg_wal" ] && [ ! -L "$data/pg_wal" ] || exit 1
    [ -z "$(ls -A "$data/pg_tblspc")" ] && [ ! -f "$data/recovery.signal" ] || exit 1
    [ "$(control "$data" 'Database system identifier')" = "$system_id" ]
    state=$(control "$data" 'Database cluster state')
    if [ "$1" = primary ]; then
        [ ! -f "$data/standby.signal" ] || exit 1
        case "$state" in 'in production'|'shut down') ;; *) exit 1 ;; esac
    else
        [ -f "$data/standby.signal" ] || exit 1
        case "$state" in 'in archive recovery'|'shut down in recovery') ;; *) exit 1 ;; esac
    fi
}

step 'Checking restored control files'
system_id=$(control primary/pgdata 'Database system identifier')
[ -n "$system_id" ]
check_data primary
if [ "$1" = advent-wollbi ]; then check_data replica; fi

# Use only local sockets. Ignore the operator's config and remove stale PID
# and ALTER SYSTEM settings (including standby connection info) on copies.
mkdir work/private
printf 'local all postgres trust\nlocal replication postgres trust\n' >work/hba
: >work/ident
cat >work/offline.conf <<EOF
listen_addresses = ''
unix_socket_directories = '$PGHOST'
hba_file = '$PWD/work/hba'
ident_file = '$PWD/work/ident'
archive_mode = off
ssl = off
wal_level = logical
wal_log_hints = on
hot_standby = on
max_worker_processes = 32
max_logical_replication_workers = 0
shared_buffers = '64MB'
huge_pages = off
EOF

start() {
    chmod 700 "$1/pgdata"
    if [ "$1" != rebuilt ]; then
        rm -f "$1/pgdata/postmaster.pid" "$1/pgdata/postgresql.auto.conf"
    fi
    pg_ctl -D "$1/pgdata" -l "$PWD/work/$1.log" -t 120 -w \
        -o "-c config_file=$PWD/work/offline.conf -p $2" start
}
stop() { pg_ctl -D "$1/pgdata" -m fast -t 60 -w stop; }
cleanup() {
    for name in rebuilt replica primary; do
        if [ -f "$name/pgdata/postmaster.pid" ] && [ -f "work/$name.log" ]; then
            stop "$name" || :
        fi
    done
}
trap cleanup EXIT
sql() { psql -XAtqw -v ON_ERROR_STOP=1 -p "$1" -c "$2"; }
check_db() {
    [ "$(sql "$1" "SELECT pg_is_in_recovery() = $2
         AND (SELECT system_identifier FROM pg_control_system()) = $system_id
         AND EXISTS (SELECT 1 FROM public.$table)")" = t ]
}

step 'Recovering primary from local WAL'
start primary "$PGPORT"
check_db "$PGPORT" false
step 'Primary application data verified'
if [ "$1" = advent-wollbi ]; then
    step 'Checking independent standby snapshot'
    start replica 55433
    check_db 55433 true
    stop replica
    step 'Standby application data verified'

    # Independent PVC snapshots can be at different LSNs. Seed a new standby.
    step 'Rebuilding standby from recovered primary'
    pg_basebackup -D rebuilt/pgdata -R -c fast -X stream -w
    start rebuilt 55434
    check_db 55434 true
    sql "$PGPORT" 'CHECKPOINT'
    marker=$(sql "$PGPORT" 'SELECT pg_current_wal_flush_lsn()')
    streaming=false
    for _ in $(seq 60); do
        if [ "$(sql 55434 "SELECT pg_last_wal_replay_lsn() >= '$marker'::pg_lsn
            AND EXISTS (SELECT 1 FROM pg_stat_wal_receiver WHERE status = 'streaming')")" = t ] &&
           [ "$(sql "$PGPORT" "SELECT EXISTS (SELECT 1 FROM pg_stat_replication
            WHERE state = 'streaming' AND replay_lsn >= '$marker'::pg_lsn)")" = t ]; then
            streaming=true
            break
        fi
        sleep 1
    done
    [ "$streaming" = true ]
    stop rebuilt
    step 'Rebuilt standby streamed and replayed new WAL'
fi
stop primary
step 'PostgreSQL scratch recovery OK'
