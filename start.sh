#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
RUN_DIR="$ROOT_DIR/.run"
BACKEND_PORT="${BACKEND_PORT:-8010}"
FRONTEND_PORT="${FRONTEND_PORT:-5177}"
HOST="${HOST:-127.0.0.1}"
FRONTEND_HOST="${FRONTEND_HOST:-127.0.0.1}"
for port_name in BACKEND_PORT FRONTEND_PORT; do
  port_value="${!port_name}"
  if [[ ! "$port_value" =~ ^[0-9]{1,5}$ ]]; then
    echo "$port_name must be a port number from 1 to 65535." >&2
    exit 1
  fi
  normalized_port=$((10#$port_value))
  if (( normalized_port < 1 || normalized_port > 65535 )); then
    echo "$port_name must be a port number from 1 to 65535." >&2
    exit 1
  fi
  printf -v "$port_name" '%s' "$normalized_port"
done
if [[ "$BACKEND_PORT" == "$FRONTEND_PORT" ]]; then echo "Backend and frontend ports must differ." >&2; exit 1; fi
PYTHON_BIN="${PYTHON:-python3}"
if [[ -x "$ROOT_DIR/backend/.venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT_DIR/backend/.venv/bin/python"
elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
fi

mkdir -p "$RUN_DIR"
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  if command -v flock >/dev/null 2>&1; then
    exec flock -o -w 30 "$RUN_DIR/services.lock" bash -c 'source "$1"; start_services' _ "$ROOT_DIR/start.sh"
  elif command -v lockf >/dev/null 2>&1; then
    exec lockf -t 30 "$RUN_DIR/services.lock" bash -c 'source "$1"; start_services' _ "$ROOT_DIR/start.sh"
  else
    echo "Install flock (Linux) or lockf (macOS) to manage service concurrency." >&2
    exit 1
  fi
fi
resolve_file_path() {
  local input="$1" parent base
  parent="$(cd "$(dirname "$input")" 2>/dev/null && pwd)" || return 1
  base="$(basename "$input")"
  printf '%s/%s\n' "$parent" "$base"
}
if [[ -n "${VITE_HTTPS_KEY:-}" ]]; then
  VITE_HTTPS_KEY="$(resolve_file_path "$VITE_HTTPS_KEY")" || { echo "VITE_HTTPS_KEY parent directory is inaccessible." >&2; exit 1; }
  export VITE_HTTPS_KEY
fi
if [[ -n "${VITE_HTTPS_CERT:-}" ]]; then
  VITE_HTTPS_CERT="$(resolve_file_path "$VITE_HTTPS_CERT")" || { echo "VITE_HTTPS_CERT parent directory is inaccessible." >&2; exit 1; }
  export VITE_HTTPS_CERT
fi
if [[ -n "${VITE_HTTPS_KEY:-}" || -n "${VITE_HTTPS_CERT:-}" ]]; then
  if [[ -z "${VITE_HTTPS_KEY:-}" || -z "${VITE_HTTPS_CERT:-}" || ! -f "$VITE_HTTPS_KEY" || ! -r "$VITE_HTTPS_KEY" || ! -f "$VITE_HTTPS_CERT" || ! -r "$VITE_HTTPS_CERT" ]]; then
    echo "VITE_HTTPS_KEY and VITE_HTTPS_CERT must point to readable regular TLS files." >&2
    exit 1
  fi
  key_fingerprint="$(openssl pkey -passin pass: -in "$VITE_HTTPS_KEY" -pubout -outform DER 2>/dev/null | openssl dgst -sha256 | awk '{print $NF}')" || { echo "VITE_HTTPS_KEY is not a valid private key." >&2; exit 1; }
  cert_fingerprint="$(openssl x509 -in "$VITE_HTTPS_CERT" -pubkey -noout 2>/dev/null | openssl pkey -pubin -outform DER 2>/dev/null | openssl dgst -sha256 | awk '{print $NF}')" || { echo "VITE_HTTPS_CERT is not a valid X.509 certificate." >&2; exit 1; }
  if [[ -z "$key_fingerprint" || "$key_fingerprint" != "$cert_fingerprint" ]]; then echo "The TLS certificate does not match the private key." >&2; exit 1; fi
fi
if [[ "$FRONTEND_HOST" != "127.0.0.1" && "$FRONTEND_HOST" != "localhost" && "$FRONTEND_HOST" != "::1" && ( -z "${VITE_HTTPS_KEY:-}" || -z "${VITE_HTTPS_CERT:-}" ) ]]; then
  echo "Binding the frontend to a network interface requires VITE_HTTPS_KEY and VITE_HTTPS_CERT." >&2
  exit 1
fi
frontend_scheme="http"
if [[ -n "${VITE_HTTPS_KEY:-}" && -n "${VITE_HTTPS_CERT:-}" ]]; then frontend_scheme="https"; fi
frontend_origin_host="${FRONTEND_HOST#[}"; frontend_origin_host="${frontend_origin_host%]}"
frontend_origin_host="$($PYTHON_BIN -c 'import ipaddress,sys; h=sys.argv[1]; print(ipaddress.ip_address(h).compressed if ":" in h else h)' "$frontend_origin_host")"
case "$frontend_origin_host" in *:*) frontend_origin_host="[$frontend_origin_host]" ;; esac
frontend_port_suffix=":$FRONTEND_PORT"
if { [[ "$frontend_scheme" == http && "$FRONTEND_PORT" == 80 ]] || [[ "$frontend_scheme" == https && "$FRONTEND_PORT" == 443 ]]; }; then frontend_port_suffix=""; fi
frontend_origin="${FRONTEND_ORIGIN:-$frontend_scheme://$frontend_origin_host$frontend_port_suffix}"
if [[ "$frontend_origin_host" == "0.0.0.0" || "$frontend_origin_host" == "[::]" ]]; then
  frontend_origin="${FRONTEND_ORIGIN:-}"
fi
FRONTEND_ORIGIN_CONFIG="${frontend_origin:+$frontend_origin,}$frontend_scheme://localhost$frontend_port_suffix,$frontend_scheme://127.0.0.1$frontend_port_suffix,$frontend_scheme://[::1]$frontend_port_suffix"
PROXY_SECRET_FILE="$RUN_DIR/proxy-secret"
OWNER_PASSWORD_FILE="$RUN_DIR/owner-password"
umask 077
if [[ ! -s "$PROXY_SECRET_FILE" ]]; then openssl rand -hex 32 > "$PROXY_SECRET_FILE"; fi
if [[ ! -s "$OWNER_PASSWORD_FILE" ]]; then openssl rand -hex 24 > "$OWNER_PASSWORD_FILE"; fi
chmod 600 "$PROXY_SECRET_FILE" "$OWNER_PASSWORD_FILE"
PROXY_SECRET="$(cat "$PROXY_SECRET_FILE")"
OWNER_PASSWORD="$(cat "$OWNER_PASSWORD_FILE")"
unset TWITTER_AGENT_OWNER_PASSWORD
PROXY_FINGERPRINT="$(printf '%s' "$PROXY_SECRET" | openssl dgst -sha256 | awk '{print $NF}')"
OWNER_FINGERPRINT="$(printf '%s' "$OWNER_PASSWORD" | openssl dgst -sha256 | awk '{print $NF}')"
echo "Local owner password is stored in $OWNER_PASSWORD_FILE"

# Linux commonly provides setsid; macOS Bash can create a process group for
# background jobs when job control is enabled.
launch_in_session() {
  local log_file="$1"
  local command="$2"
  shift 2

  if command -v setsid >/dev/null 2>&1; then
    setsid bash -c "$command" _ "$@" >"$log_file" 2>&1 &
  else
    set -m
    bash -c "$command" _ "$@" >"$log_file" 2>&1 &
    set +m
  fi

  echo $!
}

is_running() {
  local pid_file="$1"
  [[ -f "$pid_file" ]] && kill -0 "$(cat "$pid_file")" 2>/dev/null
}

group_has_live_members() {
  local listing
  listing="$(ps -axo pid=,pgid=,stat= 2>/dev/null)" || return 2
  awk -v target="$1" '$2 == target && $3 !~ /^Z/ { found=1 } END { exit !found }' <<< "$listing"
}

process_cwd() {
  local pid="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1
  elif [[ -r "/proc/$pid/cwd" ]]; then
    readlink "/proc/$pid/cwd"
  fi
}

group_matches_service() {
  local pgid="$1" kind="$2" pid command cwd listing
  listing="$(ps -axo pid=,pgid= 2>/dev/null)" || return 2
  while read -r pid; do
    [[ -n "$pid" ]] || continue
    command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    cwd="$(process_cwd "$pid")"
    case "$kind:$command:$cwd" in
      backend:*uvicorn*"app.main:app"*:"$ROOT_DIR") return 0 ;;
      frontend:*vite*:"$ROOT_DIR/frontend") return 0 ;;
    esac
  done < <(awk -v target="$pgid" '$2 == target { print $1 }' <<< "$listing")
  return 1
}

stop_tracked_service() {
  local pid_file="$1"
  local identity_file="${pid_file%.pid}.identity"
  [[ -f "$pid_file" ]] || return 0
  local pid expected current pgid kind leader_matches=0 group_matches=0 running=0
  kind="${pid_file##*/}"
  kind="${kind%.pid}"
  pid="$(cat "$pid_file")" || { echo "Could not read $kind PID file; keeping tracking files." >&2; return 1; }
  [[ "$pid" =~ ^[0-9]+$ ]] || { echo "Invalid $kind PID file; keeping tracking files." >&2; return 1; }
  if [[ -f "$identity_file" ]]; then expected="$(cat "$identity_file")" || { echo "Could not read $kind identity file; keeping tracking files." >&2; return 1; }
  else expected=""
  fi
  current="$(process_start_identity "$pid")" || { echo "Could not inspect $kind process $pid; keeping tracking files." >&2; return 1; }
  if [[ -z "$expected" && -n "$current" ]] && adopt_legacy_service "$pid_file" "$kind" "$pid"; then
    expected="$(cat "$identity_file" 2>/dev/null || true)"
  fi
  if [[ -z "$expected" ]]; then
    if [[ -z "$current" ]]; then rm -f "$pid_file"; return 0; fi
    echo "Cannot safely stop unverified $kind process $pid; keeping tracking files." >&2
    return 1
  fi
  expected="$(identity_prefix "$expected")"
  pgid="${expected##*|}"
  [[ "$current" == "$expected" ]] && leader_matches=1 || true
  if [[ -n "$current" && "$leader_matches" != 1 ]]; then
    local live_status
    if group_has_live_members "$pgid"; then live_status=0; else live_status=$?; fi
    [[ "$live_status" != 2 ]] || { echo "Could not inspect $kind process group $pgid; keeping tracking files." >&2; return 1; }
    if [[ "$live_status" == 1 ]]; then rm -f "$pid_file" "$identity_file" "${pid_file%.pid}.config" "${pid_file%.pid}.frontend-port"; return 0; fi
    if group_matches_service "$pgid" "$kind"; then
      echo "The recorded $kind PID was replaced while its original group may still be running; keeping tracking files." >&2
      return 1
    else
      local match_status=$?
      [[ "$match_status" != 2 ]] || { echo "Could not verify $kind process group $pgid; keeping tracking files." >&2; return 1; }
      rm -f "$pid_file" "$identity_file" "${pid_file%.pid}.config" "${pid_file%.pid}.frontend-port"
      return 0
    fi
  fi
  if [[ -z "$current" || "$leader_matches" == 1 ]]; then
    if group_has_live_members "$pgid"; then
      if group_matches_service "$pgid" "$kind"; then group_matches=1
      else local group_state=$?; [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group $pgid; keeping tracking files." >&2; return 1; }
      fi
    else
      local group_state=$?
      [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group $pgid; keeping tracking files." >&2; return 1; }
    fi
  fi
  if [[ "$leader_matches" != 1 && "$group_matches" != 1 ]]; then
    if [[ "$leader_matches" != 1 && -z "$current" ]]; then
      if group_has_live_members "$pgid"; then
        if [[ "$pgid" != "$pid" ]]; then rm -f "$pid_file" "$identity_file"; return 0; fi
        if group_matches_service "$pgid" "$kind"; then group_matches=1
        else local group_state=$?; [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group $pgid; keeping tracking files." >&2; return 1; }
        fi
      else
        local group_state=$?
        if [[ "$group_state" == 1 ]]; then rm -f "$pid_file" "$identity_file"; return 0; fi
        echo "Could not inspect $kind process group $pgid; keeping tracking files." >&2
        return 1
      fi
    fi
    echo "Cannot safely stop unverified $kind process group $pgid; keeping tracking files." >&2
    return 1
  fi
  if [[ "$pgid" == "$pid" ]]; then kill -- "-$pgid" 2>/dev/null || true; else kill "$pid" 2>/dev/null || true; fi
  for _ in {1..20}; do
    running=0
    if [[ "$pgid" == "$pid" ]]; then
      if group_has_live_members "$pgid"; then running=1
      else local group_state=$?; [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group $pgid." >&2; return 1; }
      fi
    elif [[ "$(process_start_identity "$pid")" == "$expected" ]]; then running=1
    fi
    [[ "$running" == 1 ]] || break
    sleep 0.2
  done
  if [[ "$running" == 1 ]]; then
    current="$(process_start_identity "$pid")" || { echo "Could not revalidate $kind process before SIGKILL." >&2; return 1; }
    if [[ "$pgid" == "$pid" ]]; then
      if group_has_live_members "$pgid"; then
        if [[ "$current" == "$expected" ]]; then kill -9 -- "-$pgid" 2>/dev/null || true
        elif [[ -z "$current" ]] && group_matches_service "$pgid" "$kind"; then kill -9 -- "-$pgid" 2>/dev/null || true
        else local group_state=$?; [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group before SIGKILL." >&2; return 1; }
        fi
      else
        local group_state=$?
        [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group before SIGKILL." >&2; return 1; }
      fi
    elif [[ "$current" == "$expected" ]]; then kill -9 "$pid" 2>/dev/null || true
    fi
  fi
  for _ in {1..30}; do
    running=0
    if [[ "$pgid" == "$pid" ]]; then
      if group_has_live_members "$pgid"; then running=1
      else local group_state=$?; [[ "$group_state" != 2 ]] || { echo "Could not inspect $kind process group $pgid." >&2; return 1; }
      fi
    elif [[ "$(process_start_identity "$pid")" == "$expected" ]]; then running=1
    fi
    [[ "$running" == 1 ]] || break
    sleep 0.2
  done
  if [[ "$running" == 1 ]]; then
    echo "Service process group $pgid did not exit; refusing to restart it." >&2
    return 1
  fi
  if ! rm -f "$pid_file" "$identity_file"; then
    echo "Could not clear $kind tracking files." >&2
    return 1
  fi
}

identity_prefix() {
  awk -F '|' '{ print $1 "|" $2 }' <<< "$1"
}

tracked_identity_matches() {
  local pid="$1" identity_file="$2" expected
  expected="$(cat "$identity_file" 2>/dev/null || true)"
  [[ -n "$expected" && "$(identity_prefix "$expected")" == "$(process_start_identity "$pid")" ]]
}

process_start_identity() {
  local pid="$1"
  local started pgid
  kill -0 "$pid" 2>/dev/null || return 0
  started="$(TZ=UTC ps -p "$pid" -o lstart= 2>/dev/null | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')" || { kill -0 "$pid" 2>/dev/null && return 2; return 0; }
  [[ -n "$started" ]] || { kill -0 "$pid" 2>/dev/null && return 2; return 0; }
  pgid="$(ps -p "$pid" -o pgid= 2>/dev/null | tr -d ' ')" || { kill -0 "$pid" 2>/dev/null && return 2; return 0; }
  [[ -n "$pgid" ]] || { kill -0 "$pid" 2>/dev/null && return 2; return 0; }
  printf '%s|%s\n' "$started" "$pgid"
}

record_process_identity() {
  local pid="$1" identity_file="$2" require_session="${3:-false}" identity=""
  for _ in {1..40}; do
    identity="$(process_start_identity "$pid")"
    if [[ -n "$identity" ]] && { [[ "$require_session" != true ]] || [[ "$(ps -p "$pid" -o pgid= 2>/dev/null | tr -d ' ')" == "$pid" ]]; }; then break; fi
    identity=""
    sleep 0.05
  done
  [[ -n "$identity" ]] || return 1
  printf '%s\n' "$identity" > "$identity_file"
}

terminate_new_process() {
  local pid="$1" identity="$2" current
  [[ -n "$identity" ]] || return 0
  current="$(process_start_identity "$pid")" || return 1
  [[ "$current" == "$identity" ]] || return 0
  kill -- "-${identity##*|}" 2>/dev/null || true
}

adopt_legacy_service() {
  local pid_file="$1" kind="$2" pid="$3" command cwd
  command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  cwd="$(process_cwd "$pid")"
  case "$kind:$command" in
    backend:*"uvicorn app.main:app"*) [[ "$cwd" == "$ROOT_DIR" ]] || return 1 ;;
    frontend:*"npm exec vite"*|frontend:*"node_modules/.bin/vite"*) [[ "$cwd" == "$ROOT_DIR/frontend" ]] || return 1 ;;
    *) return 1 ;;
  esac
  record_process_identity "$pid" "${pid_file%.pid}.identity"
}

process_group_listens_on_port() {
  local pgid="$1" port="$2" candidate
  if command -v lsof >/dev/null 2>&1; then
    while read -r candidate; do
      [[ -n "$candidate" ]] || continue
      lsof -nP -a -p "$candidate" -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 && return 0
    done < <(ps -axo pid=,pgid= | awk -v target="$pgid" '$2 == target { print $1 }')
    return 1
  fi
  "$PYTHON_BIN" - "$pgid" "$port" <<'PYPROC'
import os, sys
pgid, port = int(sys.argv[1]), int(sys.argv[2])
inodes = set()
for process in os.listdir("/proc"):
    if not process.isdigit():
        continue
    try:
        if os.getpgid(int(process)) != pgid:
            continue
        entries = os.listdir(f"/proc/{process}/fd")
    except OSError:
        continue
    for entry in entries:
        try:
            target = os.readlink(f"/proc/{process}/fd/{entry}")
        except OSError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = open(table).read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        fields = row.split()
        if fields[1].rsplit(":", 1)[-1].upper() == f"{port:04X}" and fields[3] == "0A" and fields[9] in inodes:
            raise SystemExit(0)
raise SystemExit(1)
PYPROC
}

process_listens_on_port() {
  local pgid
  pgid="$(ps -p "$1" -o pgid= 2>/dev/null | tr -d ' ')" || return 1
  [[ -n "$pgid" ]] || return 1
  process_group_listens_on_port "$pgid" "$2"
}

verified_listener_group() {
  local kind="$1" pid_file="$RUN_DIR/$1.pid" identity_file="$RUN_DIR/$1.identity" port="$2"
  local pid expected current pgid
  [[ -f "$pid_file" && -f "$identity_file" ]] || return 1
  pid="$(cat "$pid_file")" || return 1
  expected="$(cat "$identity_file")" || return 1
  expected="$(identity_prefix "$expected")"
  pgid="${expected##*|}"
  current="$(process_start_identity "$pid")" || return 2
  if [[ "$current" != "$expected" && -n "$current" ]]; then return 1; fi
  group_has_live_members "$pgid" || return $?
  if [[ -z "$current" ]] && ! group_matches_service "$pgid" "$kind"; then return 1; fi
  process_group_listens_on_port "$pgid" "$port" || return 1
  printf '%s\n' "$pgid"
}

port_listeners_owned_by_group() {
  local pgid="$1" port="$2" pid actual_group
  local listeners
  if command -v lsof >/dev/null 2>&1; then
    listeners="$(lsof -nP -t -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | sort -u)" || return 1
  elif [[ -d /proc ]]; then
    listeners="$("$PYTHON_BIN" - "$port" <<'PYLISTEN'
import os, sys
port = int(sys.argv[1]); sockets = {}
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    try: rows = open(table).read().splitlines()[1:]
    except OSError: continue
    for row in rows:
        fields = row.split()
        if len(fields) > 9 and fields[1].rsplit(":", 1)[-1].upper() == f"{port:04X}" and fields[3] == "0A": sockets[fields[9]] = []
if not sockets: raise SystemExit(1)
for proc in os.listdir("/proc"):
    if not proc.isdigit(): continue
    try:
        for fd in os.listdir(f"/proc/{proc}/fd"):
            target = os.readlink(f"/proc/{proc}/fd/{fd}")
            if target.startswith("socket:[") and target[8:-1] in sockets: sockets[target[8:-1]].append(proc)
    except OSError: continue
if any(not owners for owners in sockets.values()): raise SystemExit(2)
print("\n".join(sorted({pid for owners in sockets.values() for pid in owners})))
PYLISTEN
)" || return 1
  else return 1
  fi
  [[ -n "$listeners" ]] || return 1
  while read -r pid; do
    [[ -n "$pid" ]] || continue
    actual_group="$(ps -p "$pid" -o pgid= 2>/dev/null | tr -d ' ')" || return 1
    [[ "$actual_group" == "$pgid" ]] || return 1
  done <<< "$listeners"
}

bind_probe() {
  local host="$1" port="$2" select_first="${3:-false}"
  "$PYTHON_BIN" - "$host" "$port" "$select_first" <<'PYBIND'
import socket, sys
host, port, select_first = sys.argv[1], int(sys.argv[2]), sys.argv[3] == "true"
try:
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
except OSError:
    raise SystemExit(1)
if select_first and addresses:
    addresses = addresses[:1]
for family, socktype, proto, _, address in addresses:
    try:
        with socket.socket(family, socktype, proto) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(address)
    except OSError:
        raise SystemExit(1)
raise SystemExit(0)
PYBIND
}

start_backend() {
  local pid_file="$RUN_DIR/backend.pid"
  local log_file="$RUN_DIR/backend.log"
  local port_file="$RUN_DIR/backend.frontend-port"
  local identity_file="$RUN_DIR/backend.identity"
  BACKEND_STARTED=0
  local config="$HOST|$BACKEND_PORT|$FRONTEND_PORT|$FRONTEND_ORIGIN_CONFIG|$PROXY_FINGERPRINT|$OWNER_FINGERPRINT"

  if [[ -f "$pid_file" ]]; then
    if is_running "$pid_file" && process_listens_on_port "$(cat "$pid_file")" "$BACKEND_PORT" && [[ -f "$port_file" && "$(cat "$port_file")" == "$config" && -f "$identity_file" ]] \
      && tracked_identity_matches "$(cat "$pid_file")" "$identity_file"; then
      echo "Backend already running on pid $(cat "$pid_file")."
      return
    fi
    echo "Restarting backend for the requested port configuration."
    stop_tracked_service "$pid_file" || return 1
  fi

  rm -f "$port_file" "$pid_file" "$identity_file" || return 1
  local pid
  pid="$(TWITTER_AGENT_PROXY_SECRET="$PROXY_SECRET" TWITTER_AGENT_OWNER_PASSWORD="$OWNER_PASSWORD" TWITTER_AGENT_FRONTEND_ORIGINS="$FRONTEND_ORIGIN_CONFIG" launch_in_session "$log_file" '
    cd "$1"
    export FRONTEND_PORT="$5"
    exec "$2" -m uvicorn app.main:app --app-dir backend --host "$3" --port "$4"
  ' "$ROOT_DIR" "$PYTHON_BIN" "$HOST" "$BACKEND_PORT" "$FRONTEND_PORT")"

  if ! printf '%s\n' "$pid" > "$pid_file"; then
    local untracked_identity
    untracked_identity="$(process_start_identity "$pid")" || true
    terminate_new_process "$pid" "$untracked_identity" || true
    echo "Could not save backend PID; stopped the untracked server." >&2
    return 1
  fi
  if ! record_process_identity "$pid" "$identity_file" true; then
    local untracked_identity
    untracked_identity="$(process_start_identity "$pid")" || true
    stop_tracked_service "$pid_file" || terminate_new_process "$pid" "$untracked_identity" || true
    echo "Backend process did not start." >&2
    return 1
  fi
  local identity
  if ! identity="$(cat "$identity_file")"; then
    stop_tracked_service "$pid_file"
    echo "Could not read backend process identity." >&2
    return 1
  fi
  local ready=0 code probe_host="$HOST"
  case "$probe_host" in
    ""|0.0.0.0) probe_host="127.0.0.1" ;;
    "::"|"0:0:0:0:0:0:0:0") probe_host="[::1]" ;;
    *:*) [[ "$probe_host" == \[*\] ]] || probe_host="[$probe_host]" ;;
  esac
  for _ in {1..50}; do
    if [[ "$(process_start_identity "$pid")" != "$identity" ]]; then break; fi
    code="$(curl --noproxy '*' -sS -o /dev/null -w '%{http_code}' --max-time 0.3 "http://$probe_host:$BACKEND_PORT/api/health" 2>/dev/null || true)"
    if [[ "$code" == "200" ]] && process_listens_on_port "$pid" "$BACKEND_PORT"; then ready=1; break; fi
    sleep 0.2
  done
  if [[ "$ready" != 1 ]]; then
    stop_tracked_service "$pid_file"
    echo "Backend failed to start on port $BACKEND_PORT. See $log_file." >&2
    return 1
  fi
  if ! echo "$config" > "$port_file"; then
    echo "Could not save backend configuration to $port_file." >&2
    stop_tracked_service "$pid_file" || true
    return 1
  fi
  BACKEND_STARTED=1
  echo "Backend started: http://$HOST:$BACKEND_PORT (pid $(cat "$pid_file"))"
  echo "Backend log: $log_file"
}

start_frontend() {
  local pid_file="$RUN_DIR/frontend.pid"
  local log_file="$RUN_DIR/frontend.log"
  local port_file="$RUN_DIR/frontend.config"
  local identity_file="$RUN_DIR/frontend.identity"
  local api_host="$HOST"
  case "$api_host" in
    *:*) [[ "$api_host" == \[*\] ]] || api_host="[$api_host]" ;;
  esac
  local api_target="${VITE_API_TARGET:-http://$api_host:$BACKEND_PORT}"
  local tls_fingerprint="disabled"
  if [[ -n "${VITE_HTTPS_KEY:-}" && -n "${VITE_HTTPS_CERT:-}" ]]; then
    local key_digest cert_digest
    key_digest="$(openssl dgst -sha256 "$VITE_HTTPS_KEY" | awk '{print $NF}')"
    cert_digest="$(openssl dgst -sha256 "$VITE_HTTPS_CERT" | awk '{print $NF}')"
    tls_fingerprint="$VITE_HTTPS_KEY|$key_digest|$VITE_HTTPS_CERT|$cert_digest"
  fi
  local config="$FRONTEND_HOST|$FRONTEND_PORT|$api_target|$PROXY_FINGERPRINT|$tls_fingerprint"

  if [[ -f "$pid_file" ]]; then
    if is_running "$pid_file" && process_listens_on_port "$(cat "$pid_file")" "$FRONTEND_PORT" && [[ -f "$port_file" && "$(cat "$port_file")" == "$config" && -f "$identity_file" ]] \
      && tracked_identity_matches "$(cat "$pid_file")" "$identity_file"; then
      echo "Frontend already running on pid $(cat "$pid_file")."
      return
    fi
    echo "Restarting frontend for the requested configuration."
    stop_tracked_service "$pid_file" || return 1
  fi

  if ! rm -f "$port_file" "$pid_file" "$identity_file"; then
    echo "Could not clear frontend tracking files." >&2
    return 1
  fi
  local pid
  pid="$(TWITTER_AGENT_PROXY_SECRET="$PROXY_SECRET" launch_in_session "$log_file" '
    cd "$1/frontend"
    export VITE_API_TARGET="$2"
    export FRONTEND_PORT="$4"
    exec npm exec vite -- --host "$3" --port "$4" --strictPort
  ' "$ROOT_DIR" "$api_target" "$FRONTEND_HOST" "$FRONTEND_PORT")"

  if ! printf '%s\n' "$pid" > "$pid_file"; then
    local new_identity
    new_identity="$(process_start_identity "$pid")" || true
    if [[ -n "$new_identity" ]]; then
      if [[ "${new_identity##*|}" == "$pid" ]]; then kill -- "-$pid" 2>/dev/null || true
      else kill -- "$pid" 2>/dev/null || true; fi
    fi
    echo "Could not save frontend PID; stopped the untracked Vite process." >&2
    return 1
  fi
  if ! record_process_identity "$pid" "$identity_file" true; then
    local untracked_identity
    untracked_identity="$(process_start_identity "$pid")" || true
    stop_tracked_service "$pid_file" || terminate_new_process "$pid" "$untracked_identity" || true
    echo "Frontend process did not start." >&2
    return 1
  fi
  local identity
  identity="$(cat "$identity_file")"
  local probe_host="$FRONTEND_HOST"
  case "$probe_host" in
    ""|0.0.0.0) probe_host="127.0.0.1" ;;
    "::"|"0:0:0:0:0:0:0:0") probe_host="[::1]" ;;
    *:*) [[ "$probe_host" == \[*\] ]] || probe_host="[$probe_host]" ;;
  esac
  local probe_scheme="http"
  [[ -n "${VITE_HTTPS_KEY:-}" && -n "${VITE_HTTPS_CERT:-}" ]] && probe_scheme="https"
  local probe_url="$probe_scheme://$probe_host:$FRONTEND_PORT/"
  local ready=0
  for _ in {1..30}; do
    if [[ "$(process_start_identity "$pid")" != "$identity" ]]; then
      break
    fi
    if grep -q "ready in" "$log_file" \
      && curl --noproxy '*' --insecure -fsS --max-time 0.3 "$probe_url" >/dev/null 2>&1 \
      && [[ "$(curl --noproxy '*' --insecure -sS -o /dev/null -w '%{http_code}' --max-time 0.5 "${probe_url}api/health" 2>/dev/null || true)" == "200" ]] \
      && process_listens_on_port "$pid" "$FRONTEND_PORT"; then
      ready=1
      break
    fi
    sleep 0.2
  done
  if [[ "$ready" != 1 ]]; then
    stop_tracked_service "$pid_file"
    echo "Frontend failed to start on port $FRONTEND_PORT. See $log_file." >&2
    return 1
  fi
  if ! echo "$config" > "$port_file"; then
    echo "Could not save frontend configuration to $port_file." >&2
    stop_tracked_service "$pid_file" || true
    return 1
  fi
  echo "Frontend started: $probe_url (pid $(cat "$pid_file"))"
  echo "Frontend log: $log_file"
}

backend_port_available() {
  local group="" pid host="$HOST" config
  host="${host#[}"; host="${host%]}"
  config="$HOST|$BACKEND_PORT|$FRONTEND_PORT|$FRONTEND_ORIGIN_CONFIG|$PROXY_FINGERPRINT|$OWNER_FINGERPRINT"
  if [[ -f "$RUN_DIR/backend.pid" && ! -f "$RUN_DIR/backend.identity" ]]; then
    pid="$(cat "$RUN_DIR/backend.pid")" || return 1
    adopt_legacy_service "$RUN_DIR/backend.pid" backend "$pid" || true
  fi
  if group="$(verified_listener_group backend "$BACKEND_PORT")" && [[ -f "$RUN_DIR/backend.frontend-port" && "$(cat "$RUN_DIR/backend.frontend-port")" == "$config" ]]; then return 0; fi
  if bind_probe "$host" "$BACKEND_PORT"; then return 0; fi
  if [[ -n "$group" ]] && process_group_listens_on_port "$group" "$BACKEND_PORT" && port_listeners_owned_by_group "$group" "$BACKEND_PORT"; then
    return 0
  fi
  return 1
}

frontend_port_available() {
  local group="" host="$FRONTEND_HOST" config api_host="$HOST"
  case "$api_host" in *:*) [[ "$api_host" == \[*\] ]] || api_host="[$api_host]" ;; esac
  host="${host#[}"; host="${host%]}"
  local api_target="${VITE_API_TARGET:-http://$api_host:$BACKEND_PORT}" tls_fingerprint="disabled"
  if [[ -n "${VITE_HTTPS_KEY:-}" && -n "${VITE_HTTPS_CERT:-}" ]]; then tls_fingerprint="$VITE_HTTPS_KEY|$(openssl dgst -sha256 "$VITE_HTTPS_KEY" | awk '{print $NF}')|$VITE_HTTPS_CERT|$(openssl dgst -sha256 "$VITE_HTTPS_CERT" | awk '{print $NF}')"; fi
  config="$FRONTEND_HOST|$FRONTEND_PORT|$api_target|$PROXY_FINGERPRINT|$tls_fingerprint"
  if [[ -f "$RUN_DIR/frontend.pid" && ! -f "$RUN_DIR/frontend.identity" ]]; then
    local pid
    pid="$(cat "$RUN_DIR/frontend.pid")" || return 1
    adopt_legacy_service "$RUN_DIR/frontend.pid" frontend "$pid" || true
  fi
  if group="$(verified_listener_group frontend "$FRONTEND_PORT")" && [[ -f "$RUN_DIR/frontend.config" && "$(cat "$RUN_DIR/frontend.config")" == "$config" ]]; then return 0; fi
  if bind_probe "$host" "$FRONTEND_PORT" true; then return 0; fi
  if [[ -n "$group" ]] && process_group_listens_on_port "$group" "$FRONTEND_PORT" && port_listeners_owned_by_group "$group" "$FRONTEND_PORT"; then
    return 0
  fi
  return 1
}

start_services() {
  if ! backend_port_available; then
    echo "Backend address $HOST:$BACKEND_PORT is already in use; existing services were left running." >&2
    return 1
  fi
  if ! frontend_port_available; then
    echo "Frontend address $FRONTEND_HOST:$FRONTEND_PORT is already in use; existing services were left running." >&2
    return 1
  fi
  BACKEND_STARTED=0
  start_backend || return 1
  unset TWITTER_AGENT_OWNER_PASSWORD
  if ! start_frontend; then
    if [[ "$BACKEND_STARTED" == 1 ]]; then stop_tracked_service "$RUN_DIR/backend.pid" || return 1; fi
    return 1
  fi
  echo "Services are starting. Use ./stop.sh to stop them."
}
