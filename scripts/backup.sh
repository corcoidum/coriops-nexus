#!/bin/sh
# 암호문만 파일에 쓴다. 복원은 비어 있는 합성 검증 DB에만 허용한다.
set -eu
set -o pipefail
umask 077
unset PGSERVICE PGSERVICEFILE PGHOSTADDR PGOPTIONS
: "${PGHOST:?PGHOST가 필요합니다}"
: "${PGDATABASE:?PGDATABASE가 필요합니다}"
: "${PGUSER:?PGUSER가 필요합니다}"
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"
case "$PGDATABASE" in *[!A-Za-z0-9_]*|'') echo 'DB_NAME_INVALID' >&2; exit 2;; esac

check_empty() {
    [ "${CORIOPS_ALLOW_SYNTHETIC_RESTORE:-}" = 1 ] || { echo 'RESTORE_NOT_ALLOWED' >&2; exit 2; }
    case "$PGDATABASE" in *_restore_test) ;; *) echo 'RESTORE_TEST_DB_REQUIRED' >&2; exit 2;; esac
    # 새 PostgreSQL 16 DB의 사용자 스키마 덤프 목록은 비어 있다. 함수·타입·빈 스키마도 센다.
    objects=$(pg_dump --schema-only --format=custom | pg_restore --list | awk '/^[0-9]+;/ {n++} END {print n+0}')
    clean=$(psql -XAtq -v ON_ERROR_STOP=1 -c "SELECT to_regnamespace('public') IS NOT NULL
        AND NOT EXISTS (SELECT FROM pg_largeobject_metadata)
        AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspname NOT IN
            ('pg_catalog','information_schema','pg_toast','public'))")
    [ "$objects" = 0 ] && [ "$clean" = t ] || { echo 'RESTORE_TARGET_NOT_EMPTY' >&2; exit 2; }
}

case "${1:-}" in
  check-empty)
    check_empty
    echo RESTORE_TARGET_EMPTY
    ;;
  backup)
    : "${CORIOPS_BACKUP_RECIPIENT:?공개 recipient가 필요합니다}"
    [ -d /backups ] && [ ! -L /backups ] || exit 2
    target=$(mktemp "/backups/coriops_$(date -u +%Y%m%dT%H%M%SZ)_XXXXXXXX")
    trap 'rm -f "$target"' EXIT
    trap 'exit 1' HUP INT TERM
    pg_dump --format=custom --no-owner --no-privileges | age -r "$CORIOPS_BACKUP_RECIPIENT" > "$target"
    final="$target.age"
    mv "$target" "$final"
    sha256sum "$final" > "$final.sha256"
    basename "$final"
    ;;
  restore-test)
    check_empty
    # 처음부터 닫아 둔 합성 작업본이면 아래 pg_restore 연결 하나에만 쓰기를 허용한다. DB 기본값은 바꾸지 않는다.
    options=
    if [ "${CORIOPS_RESTORE_CLOSED_COPY:-}" = 1 ]; then
        [ "$(psql -XAtq -v ON_ERROR_STOP=1 -c 'SHOW default_transaction_read_only')" = on ] || { echo 'WORK_COPY_NOT_CLOSED' >&2; exit 2; }
        options='-c default_transaction_read_only=off'
    fi
    input=${2:-}
    case "$input" in coriops_*.age) ;; *) echo 'BACKUP_NAME_INVALID' >&2; exit 2;; esac
    [ "$input" = "$(basename "$input")" ] && [ -f "/backups/$input" ] && [ ! -L "/backups/$input" ] || exit 2
    identity=${AGE_IDENTITY_PATH:-/keys/identity.key}
    identity=$(readlink -f "$identity")
    case "$identity" in /keys/*.key) ;; *) exit 2;; esac
    [ -f "$identity" ] && [ ! -L "$identity" ] || exit 2
    # 동일한 암호문 사본의 인증을 먼저 끝낸다. 실패한 스트림으로 DB를 확정하지 않는다.
    sealed=$(mktemp /tmp/coriops-restore.XXXXXXXX)
    trap 'rm -f "$sealed"' EXIT
    trap 'exit 1' HUP INT TERM
    cp "/backups/$input" "$sealed"
    age -d -i "$identity" "$sealed" > /dev/null
    age -d -i "$identity" "$sealed" | PGOPTIONS="$options" pg_restore --dbname="$PGDATABASE" --exit-on-error --single-transaction --no-owner --no-privileges
    echo RESTORE_OK
    ;;
  *) echo 'USE: backup | check-empty | restore-test BACKUP_NAME' >&2; exit 2;;
esac
