#!/usr/bin/env bash
# Private socket only. Run from the repository root as an unprivileged user.
set -euo pipefail
umask 077
export PYTHONPATH="$PWD:$PWD/sdk/python"
export PGCLIENTENCODING=UTF8
root=$(mktemp -d /tmp/sl13.XXXXXXXX)
export PGHOST="$root" PGUSER=pilot PGPORT=55641 PGDATABASE=postgres
unset PGSERVICE PGSERVICEFILE PGHOSTADDR PGOPTIONS PGDATA DELIVERED_RETENTION_DAYS
export ENV=staging SECRET_KEY="$(openssl rand -hex 32)"
mkdir "$root/wal"
touch "$root/p13-fixture"
cleanup(){
  for dir in primary standby restored; do
    if [[ -s "$root/$dir/postmaster.pid" ]]; then
      pg_ctl -D "$root/$dir" -m fast stop || return 1
    fi
  done
  rm -rf -- "$root"
}
trap cleanup EXIT
initdb -U pilot --auth-local=trust --auth-host=reject --encoding=UTF8 --locale=C -D "$root/primary" > "$root/init.log"
cat >> "$root/primary/postgresql.conf" <<EOF
listen_addresses = ''
unix_socket_directories = '$root'
port = 55641
track_commit_timestamp = on
archive_mode = on
archive_command = 'test ! -f $root/wal/%f && cp %p $root/wal/%f'
EOF
start_cluster(){
  pg_ctl -D "$root/$1" -l "$root/$1.log" -o "$2" start || { tail "$root/$1.log"; exit 1; }
}
url(){ printf 'postgresql+asyncpg://pilot@/%s?host=%s&port=%s' "$1" "$root" "$PGPORT"; }
sql(){ psql -XAtq -v ON_ERROR_STOP=1 "$@"; }
start_cluster primary ""
for db in bookshop west; do
  createdb "$db"
  DATABASE_URL="$(url "$db")" python -m alembic upgrade head
  sql -d "$db" <<'SQL'
CREATE TABLE pilot_orders(id text PRIMARY KEY, posting uuid UNIQUE NOT NULL REFERENCES journal(transaction_id));
CREATE TABLE pilot_commit(id uuid PRIMARY KEY);
CREATE FUNCTION pilot_track() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN INSERT INTO pilot_commit VALUES (NEW.id); RETURN NEW; END $$;
CREATE TRIGGER pilot_clock AFTER INSERT ON outbox_events FOR EACH ROW EXECUTE FUNCTION pilot_track();
SQL
done
exercise(){
  DATABASE_URL="$(url bookshop)" TENANT_DATABASES="{\"west\":\"$(url west)\"}" python -m ci.rehearsal "$1"
}
capture(){
  for db in bookshop west; do
    drift=$(sql -d "$db" -f app/db/reconcile.sql)
    test -z "$drift"
    for table in pilot_orders journal ledger_entries holds hold_captures idempotency_keys balances outbox_events; do
      sql -d "$db" -c "SELECT row_to_json(r)::text FROM $table r ORDER BY 1" > "$root/$db-$table-$1"
      if [[ $1 != before ]]; then cmp "$root/$db-$table-before" "$root/$db-$table-$1"; fi
    done
  done
}
ms(){ python -c 'import time;print(time.monotonic_ns()//1000000)'; }
pg_basebackup -D "$root/standby" -c fast -X stream
cp -R "$root/standby" "$root/restored"
echo "primary_conninfo = 'host=$root port=55641 user=pilot'" >> "$root/standby/postgresql.auto.conf"
touch "$root/standby/standby.signal"
start_cluster standby "-p 55642 -c archive_mode=off"
exercise initial
capture before
sql -c "create table marker(id int primary key); insert into marker values(1)"
sql -c "select pg_create_restore_point('verified')"
sql -c "insert into marker values(2)"
wal=$(sql -c 'select pg_walfile_name(pg_current_wal_lsn())')
sql -c 'select pg_switch_wal()'
for i in {1..150}; do
  if [[ -s "$root/wal/$wal" && $(sql -p 55642 -c 'select count(*) from marker') == 2 ]]; then break; fi
  sleep .1
done
test -s "$root/wal/$wal"
test "$(sql -p 55642 -c 'select count(*) from marker')" = 2
begin=$(ms)
pg_ctl -D "$root/primary" -m fast stop
pg_ctl -D "$root/standby" promote
export PGPORT=55642
capture promoted
exercise promoted
echo "Promotion through verified HTTP and delivery $(( $(ms)-begin )) ms, missing acknowledged postings 0"
pg_ctl -D "$root/standby" -m fast stop
cat >> "$root/restored/postgresql.auto.conf" <<EOF
restore_command = 'cp $root/wal/%f %p'
recovery_target_name = 'verified'
recovery_target_action = 'promote'
EOF
touch "$root/restored/recovery.signal"
begin=$(ms)
export PGPORT=55643
start_cluster restored "-p 55643 -c archive_mode=off"
for i in {1..150}; do
  if [[ $(sql -c 'select pg_is_in_recovery()') == f ]]; then break; fi
  sleep .1
done
test "$(sql -c 'select pg_is_in_recovery()')" = f
test "$(sql -c 'select id from marker')" = 1
capture restored
exercise restored
echo "Named restore through verified HTTP and delivery $(( $(ms)-begin )) ms, missing pre-target postings 0"
