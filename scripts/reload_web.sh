#!/usr/bin/env bash
# Generation-aware USR2 reload. Run as root on the yatterra web host.
set -Eeuo pipefail

ROOT=${YATTERRA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
WEB=$ROOT/web
URL=${YATTERRA_READINESS_URL:-http://127.0.0.1:8090/internal/readiness}
SECRET_FILE=${YATTERRA_READINESS_SECRET_FILE:-$WEB/.readiness-secret}
RELEASE_FILE=${YATTERRA_READINESS_RELEASE_FILE:-$WEB/.release}
LOCK_FILE=${YATTERRA_RELOAD_LOCK:-/run/yatterra-web-reload.lock}
READY_TIMEOUT=${YATTERRA_READY_TIMEOUT:-120}
DRAIN_TIMEOUT=${YATTERRA_DRAIN_TIMEOUT:-150}
UNIT=yatterra-web.service

[[ $(id -u) == 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -d $WEB && -f $WEB/app.py ]] || { echo "missing $WEB/app.py" >&2; exit 1; }
set -a
[[ ! -f $ROOT/.env ]] || . "$ROOT/.env"
set +a

exec 9>"$LOCK_FILE"
flock -n 9 || { echo "another reload is active" >&2; exit 1; }

service_pid=$(systemctl show "$UNIT" -p MainPID --value)
[[ $service_pid =~ ^[1-9][0-9]*$ ]] || { echo "web supervisor is not running" >&2; exit 1; }
kill -0 "$service_pid"
[[ $(tr '\0' ' ' < "/proc/$service_pid/cmdline") == *web_supervisor.py* ]] || {
    echo "MainPID $service_pid is not web_supervisor.py; migrate the unit before reloading" >&2; exit 1;
}

# The stable systemd MainPID is the supervisor. USR2 targets its one direct
# Gunicorn master child, never the supervisor.
master_pids() {
    local pid
    for pid in $(cat "/proc/$service_pid/task/$service_pid/children" 2>/dev/null || true); do
        [[ $pid =~ ^[1-9][0-9]*$ ]] || continue
        [[ $(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true) == *gunicorn* ]] && printf '%s\n' "$pid"
    done
}
mapfile -t masters < <(master_pids)
((${#masters[@]} == 1)) || {
    echo "expected exactly one Gunicorn master, found ${#masters[@]}" >&2; exit 1;
}
master_pid=${masters[0]}
kill -0 "$master_pid"
cd "$WEB"

release=${1:-$(date -u +%Y%m%dT%H%M%SZ)-$$}
[[ $release =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || {
    echo "invalid release ID" >&2; exit 1;
}

# Preflight is deliberately before any signal. --check-config imports app:app.
/usr/bin/python3 -m py_compile "$WEB/app.py" "$WEB/gunicorn.conf.py"
/usr/bin/python3 -m gunicorn -c "$WEB/gunicorn.conf.py" --check-config app:app

if [[ ! -s $SECRET_FILE ]]; then
    (umask 077; /usr/bin/python3 -c 'import secrets; print(secrets.token_hex(32))' > "$SECRET_FILE")
fi
chmod 600 "$SECRET_FILE"
[[ -s $SECRET_FILE ]] || { echo "cannot create readiness secret" >&2; exit 1; }
secret=$(cat "$SECRET_FILE")
[[ -n $secret ]] || { echo "empty readiness secret" >&2; exit 1; }

worker_pids() {
    local pid
    for pid in $(cat "/proc/$master_pid/task/$master_pid/children" 2>/dev/null || true); do
        [[ $pid =~ ^[1-9][0-9]*$ ]] || continue
        [[ $(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true) == *gunicorn* ]] && printf '%s\n' "$pid"
    done
}
mapfile -t old_workers < <(worker_pids)
((${#old_workers[@]} == 1)) || {
    echo "expected exactly one old worker, found ${#old_workers[@]}" >&2; exit 1;
}
old_worker=${old_workers[0]}

previous_release=""
[[ ! -f $RELEASE_FILE ]] || previous_release=$(cat "$RELEASE_FILE")
tmp=$(mktemp "$WEB/.release.XXXXXX")
printf '%s\n' "$release" > "$tmp"
chmod 644 "$tmp"
mv -f "$tmp" "$RELEASE_FILE"

new_master=""
new_worker=""
committed=0
restore_release() {
    if [[ -n $previous_release ]]; then
        printf '%s\n' "$previous_release" > "$tmp"
        chmod 644 "$tmp"
        mv -f "$tmp" "$RELEASE_FILE"
    else
        rm -f "$RELEASE_FILE"
    fi
}
cleanup() {
    status=$?
    trap - EXIT INT TERM
    if [[ $committed == 0 ]]; then
        restore_release
        if [[ -n $new_master ]]; then
            # Failed generation only. The old master and worker keep serving;
            # terminating the new master also prevents failed-worker respawns.
            kill -TERM "$new_master" 2>/dev/null || true
            for _ in $(seq 1 30); do
                kill -0 "$new_master" 2>/dev/null || break
                sleep 1
            done
        fi
    fi
    exit "$status"
}
trap cleanup EXIT INT TERM

# Installed Gunicorn reexec() forks a new master image that inherits the
# listeners. Both masters briefly serve; readiness must identify the new
# master and one of its workers before the old generation is retired.
kill -USR2 "$master_pid"

ready=0
deadline=$((SECONDS + READY_TIMEOUT))
while (( SECONDS < deadline )); do
    kill -0 "$master_pid" 2>/dev/null || break
    body=$(mktemp)
    code=$(curl --noproxy '*' -sS --max-time 3 -o "$body" -w '%{http_code}' \
        -H "Authorization: Bearer $secret" "$URL" 2>/dev/null || true)
    candidate=$(/usr/bin/python3 - "$body" "$release" "$master_pid" "$old_worker" <<'PY'
import json, sys
try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
    assert data.get("ready") is True
    assert data.get("release_id") == sys.argv[2]
    new_master = data.get("master_pid")
    assert isinstance(new_master, int) and new_master > 0
    assert new_master != int(sys.argv[3])
    pid = data.get("worker_pid")
    assert isinstance(pid, int) and pid > 0 and pid != int(sys.argv[4])
except (OSError, ValueError, AssertionError, TypeError):
    pass
else:
    print(new_master, pid)
PY
)
    if [[ $code == 200 && -n $candidate ]]; then
        read -r candidate_master candidate_worker <<< "$candidate"
        # Exclude transient forks and require a stable new master/worker pair.
        sleep 1
        if kill -0 "$candidate_master" 2>/dev/null && kill -0 "$candidate_worker" 2>/dev/null \
            && [[ $(tr '\0' ' ' < "/proc/$candidate_master/cmdline" 2>/dev/null) == *gunicorn* ]] \
            && [[ " $(cat "/proc/$candidate_master/task/$candidate_master/children" 2>/dev/null) " == *" $candidate_worker "* ]]; then
            new_master=$candidate_master
            new_worker=$candidate_worker
            ready=1
            rm -f "$body"
            break
        fi
    fi
    rm -f "$body"
    sleep 1
done
[[ $ready == 1 ]] || { echo "new generation failed readiness; old worker $old_worker retained" >&2; exit 1; }

# The new generation is proven ready. Retire only the old master; its worker
# drains with it while the new master continues serving on the inherited
# listener. Never signal the new generation during a successful cutover.
committed=1
kill -TERM "$master_pid"
deadline=$((SECONDS + DRAIN_TIMEOUT))
while kill -0 "$master_pid" 2>/dev/null && (( SECONDS < deadline )); do
    state=$(awk '/^State:/{print $2}' "/proc/$master_pid/status" 2>/dev/null || echo gone)
    [[ $state == Z ]] && break
    sleep 1
done
if kill -0 "$master_pid" 2>/dev/null; then
    state=$(awk '/^State:/{print $2}' "/proc/$master_pid/status" 2>/dev/null || echo gone)
    [[ $state == Z ]] || { echo "old master did not drain; new generation remains active" >&2; exit 1; }
fi
kill -0 "$service_pid"
kill -0 "$new_master"
kill -0 "$new_worker"
new_parent=$(awk '/^PPid:/{print $2}' "/proc/$new_master/status" 2>/dev/null || true)
[[ $new_parent == "$service_pid" ]] || {
    echo "new master was not adopted by supervisor; inspect service state" >&2; exit 1;
}
committed=1
echo "reload complete: release=$release supervisor=$service_pid old_master=$master_pid old_worker=$old_worker new_master=$new_master new_worker=$new_worker"
