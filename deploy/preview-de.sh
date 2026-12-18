#!/usr/bin/env bash
# Run as root on de. Select the reviewed PR commit without advancing main.
set -Eeuo pipefail
export LC_ALL=C SYSTEMD_PAGER=cat
trap 'echo "STOP at line $LINENO" >&2' ERR
ROOT=/opt/cricket-stream
HOST=de.cricket-stream.icu
BASE=c8d7d7a0c3191f1ca6fa4187cff3b44b12112f2f
NEW=f4a6ca66d85939c2ab1552720533e56af821b73d
[[ $EUID = 0 && $(hostname) = "$HOST" ]] || exit 1
cd "$ROOT"
exec 9>/run/cricket-preview.lock
flock -n 9 || exit 1
S() { sudo -n -Hu stream -- "$@" </dev/null; }
G() { S git --no-pager -C "$ROOT" "$@"; }
PY=$ROOT/backend/.venv/bin/python
local_health() {
    curl -fsS --noproxy '*' --max-time 4 http://127.0.0.1:8000/api/v1/health
}
DB=$(cd backend && S "$PY" -c 'from app.core.config import settings; from sqlalchemy.engine import make_url; print(make_url(settings.database_url).database)')
[[ $DB =~ ^[a-zA-Z0-9_-]+$ ]]
idle() {
    local busy
    busy=$(sudo -n -u postgres psql -XAt -v ON_ERROR_STOP=1 -d "$DB" -c "
      SELECT EXISTS (
      SELECT 1 FROM streams WHERE upper(status::text) IN ('RUNNING','STARTING','STOPPING','RESTARTING')
      UNION ALL SELECT 1 FROM stream_sessions WHERE upper(status::text) IN ('RUNNING','STARTING','STOPPING','RESTARTING')
      );")
    if [[ $busy != f ]] || pgrep -u stream -x 'ffmpeg|streamlink|yt-dlp' >/dev/null; then
        echo 'Active streams or sessions. Deployment cancelled.'
        exit 1
    fi
}
echo '=== PRECHECK ==='
G status -sb
test -z "$(G status --porcelain)"
test "$(G rev-parse main)" = "$BASE"
test -d frontend/dist && test ! -L frontend/dist
test -s frontend/dist/index.html
systemctl is-active cricket-backend
idle
T=$(mktemp -d /opt/cricket-stage.XXXXXXXX)
trap 'rm -rf -- "$T"' EXIT
chmod 755 "$T"
install -d -o stream -m 700 "$T/stage"
STAGE=$T/stage
if [[ ${1:-} = --rollback ]]; then
    B=${2:?Provide the original backup directory}
    [[ "$B" =~ ^/root/cricket-preview\.[a-zA-Z0-9]+$ ]]
    test "$(cat "$B/commit")" = "$BASE"
    test "$(G rev-parse HEAD)" = "$NEW"
    test -s "$B/dist/index.html"
    cp -a "$B/dist" "$STAGE/dist"
    TARGET=main
    NEXT=$STAGE/dist
    PREVIOUS=$NEW
else
    test "$#" = 0
    test "$(G branch --show-current)" = main
    G cat-file -e "$NEW^{commit}"
    G diff --quiet "$BASE" "$NEW" -- frontend/package.json frontend/package-lock.json backend/migrations
    echo '=== STAGE AND TEST ==='
    G archive "$NEW" backend frontend > "$T/code.tar"
    chmod 644 "$T/code.tar"
    S tar -xf "$T/code.tar" -C "$STAGE"
    (cd "$STAGE/backend"; S "$PY" -m unittest discover -s tests)
    (cd backend; S env PYTHONPATH="$STAGE/backend" "$PY" -P -c '
from app.main import app
from app.core.config import release_version
assert release_version == "1.1.0"
assert "/api/v1/maintenance" in app.openapi()["paths"]
print("Staged backend OK", release_version)')
    S test -w "$ROOT/var"
    S test -w "$ROOT/var/session-logs"
    G diff --quiet "$BASE" "$NEW" -- backend/app/core/database.py
    echo '=== BUILD FRONTEND ==='
    # The npm dependency tree is unchanged. Build a private copy under the service account.
    node_path=$(S sh -c 'command -v node' || true)
    if [[ -z "$node_path" ]] || ! S "$node_path" -e 'process.exit(+ (parseInt(process.versions.node)<22))'; then
        node_path=$(command -v node || true)
        if [[ -z "$node_path" || "$node_path" = */shims/node ]]; then
            node_path=$(find /root/.local/share/mise/installs/node /home/stream/.local/share/mise/installs/node -name node -path '*/bin/node' -type f 2>/dev/null | sort -V | tail -1 || true)
        fi
        test -n "$node_path" || { echo "Node.js not found"; exit 1; }
        install -m755 "$node_path" "$T/node"
        node_path=$T/node
    fi
    S "$node_path" --version
    S cp -a --no-preserve=ownership --reflink=auto frontend/node_modules "$STAGE/frontend/"
    for file in frontend/.env frontend/.env.local frontend/.env.production frontend/.env.production.local; do
        if [[ -f "$file" ]]; then S cp "$file" "$STAGE/frontend/"; fi
    done
    (
        cd "$STAGE/frontend"
        S "$node_path" node_modules/typescript/bin/tsc -b --force
        S "$node_path" node_modules/vite/bin/vite.js build
        S chmod -R a+rX dist
        test -s dist/index.html
        grep -q '/maintenance' dist/assets/*.js
    )
    echo '=== BACKUP ==='
    B=$(mktemp -d /root/cricket-preview.XXXXXXXX)
    echo "Backup $B"
    echo "$BASE" > "$B/commit"
    cp -a frontend/dist backend/.env backend/uv.lock /etc/nginx "$B/"
    if [[ -f var/maintenance.json ]]; then cp -a var/maintenance.json "$B/"; fi
    systemctl --no-pager cat cricket-backend > "$B/service.txt"
    sudo -n -u postgres pg_dump -Fc -d "$DB" > "$B/db.dump"
    pg_restore -l "$B/db.dump" >/dev/null
    TARGET=$NEW
    NEXT=$STAGE/frontend/dist
    PREVIOUS=main
fi

# Keep the old site intact until the candidate API actually answers.
recover() {
    trap - EXIT ERR
    set +e
    echo "Restoring $PREVIOUS. Backup $B"
    systemctl stop cricket-backend
    if [[ -d "$T/old" ]]; then
        if [[ -d frontend/dist ]]; then mv frontend/dist "$T/rejected"; fi
        mv "$T/old" frontend/dist
    fi
    G switch --no-overwrite-ignore "$PREVIOUS" 2>/dev/null || G switch --detach --no-overwrite-ignore "$PREVIOUS"
    systemctl start cricket-backend
    echo "Inspect service and health. Staging kept at $T"
    exit 1
}
test -z "$(G status --porcelain)"
test "$(G rev-parse HEAD)" = "$(G rev-parse "$PREVIOUS")"
test "$(G rev-parse main)" = "$BASE"
idle
echo '=== SWITCH ==='
trap recover EXIT
systemctl stop cricket-backend
if [[ $TARGET = main ]]; then G switch --no-overwrite-ignore main
else G switch --detach --no-overwrite-ignore "$NEW"; fi
systemctl start cricket-backend
for n in {1..25}; do
    if local_health > "$T/health" 2>/dev/null; then break; fi
    sleep 1
done
cat "$T/health"; echo
if [[ $TARGET != main ]]; then
    python3 -c 'import json,sys; assert json.load(sys.stdin)["version"]=="1.1.0"' < "$T/health"
    code=$(curl -sS --noproxy '*' -o /dev/null -w "%{http_code}" --max-time 5 http://127.0.0.1:8000/api/v1/maintenance)
    test "$code" = 401
fi
python3 -c 'import json,sys; assert json.load(sys.stdin)["status"]=="ok"' < "$T/health"
mv frontend/dist "$T/old"
mv "$NEXT" frontend/dist
systemctl is-active cricket-backend
curl -fsS --noproxy '*' --resolve "$HOST:443:127.0.0.1" --max-time 10 "https://$HOST/" -o "$T/page"
cmp -s "$T/page" frontend/dist/index.html
curl -fsS --noproxy '*' --resolve "$HOST:443:127.0.0.1" --max-time 10 "https://$HOST/api/v1/health"
echo
trap 'rm -rf -- "$T"' EXIT
G status -sb
G log -1 --oneline
echo "Backup $B"
echo "DEPLOY COMPLETE"
