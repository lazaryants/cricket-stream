#!/usr/bin/env bash
# One-time deployment of PR 15 on de.cricket-stream.icu.
# Run as root during a maintenance window, with both commits already fetched.
# Only Git and the virtual environment change. Backups stay in /root.
set -Eeuo pipefail
export LC_ALL=C SYSTEMD_PAGER=cat
trap 'echo "STOP line $LINENO" >&2' ERR
test "$EUID" = 0
test "$(hostname)" = de.cricket-stream.icu
cd /opt/cricket-stream/backend
S() { sudo -n -Hu stream -- "$@" </dev/null; }
G() { S git --no-pager -C /opt/cricket-stream "$@"; }

echo "=== GIT ==="
OLD=b1301d6cb00e15d423a235eb698e8df08f1f55f5
NEW=c8d7d7a0c3191f1ca6fa4187cff3b44b12112f2f
G status -sb
test "$(G rev-parse HEAD)" = "$OLD"
test "$(G branch --show-current)" = main
test -z "$(G status --porcelain)"
test "$(G diff --no-ext-diff --name-only "$OLD" "$NEW")" = backend/uv.lock
systemctl is-active cricket-backend

test -d .venv && test ! -L .venv || { echo "Expected a local .venv directory"; exit 1; }
echo "=== PREPARE ==="
T=$(mktemp -d /opt/cricket-update.XXXXXX)
trap 'rm -rf -- "$T"' EXIT
install -m755 "$(command -v uv)" "$T/uv"
install -m644 pyproject.toml "$T/"
G show "$NEW:backend/uv.lock" > "$T/uv.lock"
chmod 644 "$T/uv.lock"
chmod 755 "$T"
install -d -o stream -m700 "$T/check"
U() { S env UV_PROJECT_ENVIRONMENT="$1" "$T/uv" sync --locked --inexact --python "$PWD/.venv/bin/python" "${@:2}"; }
U "$PWD/.venv" --check
U "$T/check/env" --directory "$T" --quiet
S "$T/check/env/bin/streamlink" --version | grep -Fx 'streamlink 8.6.3'
S "$T/check/env/bin/yt-dlp" --version | grep -Fx '2026.12.12'
U "$PWD/.venv" --directory "$T" --offline --dry-run

echo "=== BACKUP ==="
DB=$(S .venv/bin/python -c 'from app.core.config import settings; from sqlalchemy.engine import make_url; print(make_url(settings.database_url).database)')
[[ "$DB" =~ ^[a-zA-Z0-9_-]+$ ]]
B=$(mktemp -d /root/cricket-backup.XXXXXX)
echo "$B"
echo "$OLD" > "$B/commit"
cp -a .env uv.lock .venv /etc/nginx "$B/"
systemctl --no-pager cat cricket-backend > "$B/service.txt"
sudo -u postgres pg_dump -Fc -d "$DB" > "$B/db.dump"
pg_restore -l "$B/db.dump" >/dev/null
echo "Backup OK"

busy=$(sudo -u postgres psql -XAt -v ON_ERROR_STOP=1 -d "$DB" -c "
SELECT EXISTS(
 SELECT 1 FROM streams WHERE upper(status::text) IN ('RUNNING','STARTING','STOPPING','RESTARTING')
 UNION ALL
 SELECT 1 FROM stream_sessions WHERE upper(status::text) IN ('RUNNING','STARTING','STOPPING','RESTARTING')
);")
if [[ "$busy" != f ]] || pgrep -u stream -x 'ffmpeg|streamlink|yt-dlp'; then
    echo "BUSY"; exit 1
fi

restore_cricket() {
    trap - EXIT
    if [[ "$(G rev-parse HEAD)" = "$NEW" ]]; then
        echo "Git already advanced. Check the service and the external health endpoint."
        rm -rf -- "$T"
        exit 1
    fi
    echo "ROLLBACK $B"
    systemctl stop cricket-backend
    mv .venv "$B/failed-venv"
    cp -a "$B/.venv" .
    systemctl start cricket-backend
    rm -rf -- "$T"
    exit 1
}
test "$(G rev-parse HEAD)" = "$OLD"
test -z "$(G status --porcelain)"
echo "=== UPDATE ==="
trap restore_cricket EXIT
systemctl stop cricket-backend
U "$PWD/.venv" --directory "$T" --offline
S "$T/uv" pip check --python .venv/bin/python
S .venv/bin/streamlink --version | grep -Fx 'streamlink 8.6.3'
S .venv/bin/yt-dlp --version | grep -Fx '2026.12.12'
systemctl start cricket-backend
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 --max-time 5 http://127.0.0.1:8000/api/v1/health
echo
systemctl is-active cricket-backend
G merge --ff-only "$NEW"
trap 'rm -rf -- "$T"' EXIT
G status -sb
curl -fsS --max-time 10 https://de.cricket-stream.icu/api/v1/health
echo
echo "UPDATE COMPLETE"
