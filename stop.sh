#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
RUN_DIR="$ROOT_DIR/.run"
mkdir -p "$RUN_DIR"
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  if command -v flock >/dev/null 2>&1; then
    exec flock -o -w 30 "$RUN_DIR/services.lock" bash -c 'source "$1"; stop_services' _ "$ROOT_DIR/stop.sh"
  elif command -v lockf >/dev/null 2>&1; then
    exec lockf -t 30 "$RUN_DIR/services.lock" bash -c 'source "$1"; stop_services' _ "$ROOT_DIR/stop.sh"
  else
    echo "Install flock (Linux) or lockf (macOS) to manage service concurrency." >&2
    exit 1
  fi
fi

identity_prefix() { awk -F '|' '{ print $1 "|" $2 }' <<< "$1"; }
process_start_identity() {
  local pid="$1" started pgid state
  if ! kill -0 "$pid" 2>/dev/null; then
    state=""
    state="$(ps -p "$pid" -o stat= 2>/dev/null)" || { [[ -n "$state" ]] && return 2; return 0; }
    [[ -n "$state" ]] && return 2
    return 0
  fi
  state="$(ps -p "$pid" -o stat= 2>/dev/null)" || { kill -0 "$pid" 2>/dev/null && return 2; return 0; }
  [[ -n "$state" ]] || return 0
  [[ "$state" == Z* ]] && return 0
  started="$(TZ=UTC ps -p "$pid" -o lstart= 2>/dev/null | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
  if [[ -z "$started" ]]; then kill -0 "$pid" 2>/dev/null && return 2; return 0; fi
  pgid="$(ps -p "$pid" -o pgid= 2>/dev/null | tr -d ' ')"
  if [[ -z "$pgid" ]]; then kill -0 "$pid" 2>/dev/null && return 2; return 0; fi
  printf '%s|%s\n' "$started" "$pgid"
}
process_cwd() {
  local pid="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1
  elif [[ -r "/proc/$pid/cwd" ]]; then
    readlink "/proc/$pid/cwd"
  else
    return 2
  fi
}
group_has_live_members() {
  local listing
  listing="$(ps -axo pid=,pgid=,stat= 2>/dev/null)" || return 2
  awk -v target="$1" '$2 == target && $3 !~ /^Z/ { found=1 } END { exit !found }' <<< "$listing"
}
group_matches_service() {
  local pgid="$1" name="$2" pid command cwd state listing
  listing="$(ps -axo pid=,pgid=,stat= 2>/dev/null)" || return 2
  while read -r pid state; do
    [[ -n "$pid" ]] || continue
    [[ "$state" == Z* ]] && continue
    command="$(ps -p "$pid" -o command= 2>/dev/null)" || { kill -0 "$pid" 2>/dev/null && return 2; continue; }
    cwd="$(process_cwd "$pid")" || return 2
    case "$name:$command:$cwd" in
      backend:*uvicorn*"app.main:app"*:"$ROOT_DIR") return 0 ;;
      frontend:*npm\ exec\ vite*:"$ROOT_DIR/frontend"|frontend:*node_modules/.bin/vite*:"$ROOT_DIR/frontend") return 0 ;;
    esac
  done < <(awk -v target="$pgid" '$2 == target { print $1, $3 }' <<< "$listing")
  return 1
}
legacy_service_matches() {
  local name="$1" pid="$2" command cwd
  command="$(ps -p "$pid" -o command= 2>/dev/null)" || { kill -0 "$pid" 2>/dev/null && return 2; return 1; }
  cwd="$(process_cwd "$pid")" || return 2
  case "$name:$command:$cwd" in
    backend:*uvicorn*"app.main:app"*:"$ROOT_DIR") return 0 ;;
    frontend:*vite*:"$ROOT_DIR/frontend") return 0 ;;
  esac
  return 1
}
stop_service() {
  local name="$1"
  local pid_file="$RUN_DIR/$name.pid" identity_file="$RUN_DIR/$name.identity"
  local pid expected current pgid leader_matches=0 group_matches=0 group_status
  if [[ ! -e "$pid_file" && ! -L "$pid_file" ]]; then
    echo "$name is not running: no pid file."
    return 0
  fi
  [[ -f "$pid_file" ]] || { echo "Invalid $name PID file; keeping tracking files." >&2; return 1; }
  pid="$(cat "$pid_file")" || { echo "Could not read $name PID file." >&2; return 1; }
  [[ "$pid" =~ ^[0-9]+$ ]] || { echo "Invalid $name PID file; keeping tracking files." >&2; return 1; }
  if [[ -e "$identity_file" && ! -f "$identity_file" ]]; then echo "Invalid $name identity file; keeping tracking files." >&2; return 1; fi
  if [[ -e "$identity_file" ]]; then expected="$(cat "$identity_file")" || { echo "Could not read $name identity file; keeping tracking files." >&2; return 1; }
  else expected=""
  fi
  current="$(process_start_identity "$pid")" || { echo "Could not verify $name process $pid." >&2; return 1; }
  if [[ -z "$expected" && -n "$current" ]] && legacy_service_matches "$name" "$pid"; then
    expected="$current"
    printf '%s\n' "$expected" > "$identity_file" || { echo "Could not save $name process identity; keeping tracking files." >&2; return 1; }
  fi
  if [[ -z "$expected" ]]; then
    if [[ -z "$current" ]]; then
      if [[ "$name" == backend ]]; then rm -f "$RUN_DIR/backend.frontend-port" || return 1; fi
      rm -f "$pid_file" || return 1
      echo "$name was not running."
      return 0
    fi
    echo "Cannot safely stop unverified $name process $pid; keeping its tracking files." >&2
    return 1
  fi
  expected="$(identity_prefix "$expected")"
  pgid="${expected##*|}"
  [[ "$pgid" =~ ^[0-9]+$ ]] && (( pgid > 0 )) || { echo "Invalid $name process group identity; keeping tracking files." >&2; return 1; }
  if [[ "$current" == "$expected" ]]; then leader_matches=1; fi
  if [[ -n "$current" && "$leader_matches" != 1 ]]; then
    if group_has_live_members "$pgid"; then group_status=0; else group_status=$?; fi
    [[ "$group_status" != 2 ]] || { echo "Could not inspect $name process group $pgid." >&2; return 1; }
    if [[ "$group_status" == 1 ]]; then
      if [[ "$name" == backend ]]; then rm -f "$RUN_DIR/backend.frontend-port" || return 1; fi
      rm -f "$pid_file" "$identity_file" "$RUN_DIR/$name.config" || return 1
      echo "$name was not running."
      return 0
    fi
    if group_matches_service "$pgid" "$name"; then
      echo "Cannot safely stop $name: PID $pid was reused while its original group may still be running; tracking files were kept." >&2
      return 1
    else group_status=$?; [[ "$group_status" != 2 ]] || { echo "Could not inspect $name process group $pgid." >&2; return 1; }
      if [[ "$name" == backend ]]; then rm -f "$RUN_DIR/backend.frontend-port" || return 1; fi
      rm -f "$pid_file" "$identity_file" "$RUN_DIR/$name.config" || return 1
      echo "$name tracking was stale; left the replacement process untouched."
      return 0
    fi
  fi
  if [[ -z "$current" || "$leader_matches" == 1 ]]; then
    if group_has_live_members "$pgid"; then group_status=0; else group_status=$?; fi
    if [[ "$group_status" == 0 ]]; then
      if group_matches_service "$pgid" "$name"; then group_matches=1
      else group_status=$?; [[ "$group_status" != 2 ]] || { echo "Could not inspect $name process group $pgid." >&2; return 1; }
      fi
    elif [[ "$group_status" == 2 ]]; then echo "Could not inspect $name process group $pgid." >&2; return 1; fi
  fi
  if [[ "$leader_matches" != 1 && "$group_matches" != 1 ]]; then
    if [[ "$leader_matches" != 1 ]]; then
      if group_has_live_members "$pgid"; then group_status=0; else group_status=$?; fi
      if [[ "$group_status" == 2 ]]; then echo "Could not inspect $name process group $pgid." >&2; return 1; fi
      if [[ "$group_status" == 1 ]]; then
        if [[ "$name" == backend ]] && ! rm -f "$RUN_DIR/backend.frontend-port"; then echo "Could not clear backend port tracking file." >&2; return 1; fi
        if ! rm -f "$pid_file" "$identity_file" "$RUN_DIR/$name.config"; then echo "Could not clear $name tracking files." >&2; return 1; fi
        echo "$name was not running."
        return 0
      fi
      echo "Could not verify surviving $name process group $pgid; keeping tracking files." >&2
      return 1
    fi
    echo "Cannot safely stop unverified $name process group $pgid; keeping its tracking files." >&2
    return 1
  fi

  local still_running=0 member identity index member_group
  local -a member_pids=() member_identities=()
  local listing
  listing="$(ps -axo pid=,pgid= 2>/dev/null)" || { echo "Could not inspect $name process group $pgid." >&2; return 1; }
  while read -r member member_group; do
    [[ "$member_group" == "$pgid" ]] || continue
    if [[ "$pgid" != "$pid" && "$member" != "$pid" ]]; then continue; fi
    identity="$(process_start_identity "$member")" || { echo "Could not inspect member $member of $name group." >&2; return 1; }
    [[ -n "$identity" ]] || continue
    member_pids+=("$member")
    member_identities+=("$identity")
  done <<< "$listing"
  if ((${#member_pids[@]} == 0)); then
    if [[ "$name" == backend ]] && ! rm -f "$RUN_DIR/backend.frontend-port"; then return 1; fi
    rm -f "$pid_file" "$identity_file" "$RUN_DIR/$name.config" || return 1
    echo "$name was not running."
    return 0
  fi
  current="$(process_start_identity "$pid")" || { echo "Could not revalidate $name leader before SIGTERM." >&2; return 1; }
  if [[ "$current" == "$expected" && "$pgid" == "$pid" ]]; then kill -- "-$pgid" 2>/dev/null || true
  elif [[ "$current" == "$expected" ]]; then kill -- "$pid" 2>/dev/null || true
  elif [[ -z "$current" && "$group_matches" == 1 && "$pgid" == "$pid" ]]; then kill -- "-$pgid" 2>/dev/null || true
  else echo "Cannot safely signal $name PID $pid; keeping tracking files." >&2; return 1
  fi
  for _ in {1..20}; do
    still_running=0
    for ((index=0; index<${#member_pids[@]}; index++)); do
      current="$(process_start_identity "${member_pids[index]}")" || { echo "Could not verify $name process ${member_pids[index]}." >&2; return 1; }
      [[ "$current" == "${member_identities[index]}" ]] && still_running=1
    done
    [[ "$still_running" == 1 ]] || break
    sleep 0.2
  done
  if [[ "$still_running" == 1 ]]; then
    for ((index=0; index<${#member_pids[@]}; index++)); do
      current="$(process_start_identity "${member_pids[index]}")" || { echo "Could not revalidate $name before SIGKILL." >&2; return 1; }
      if [[ "$current" == "${member_identities[index]}" ]]; then kill -9 "${member_pids[index]}" 2>/dev/null || true; fi
    done
  fi
  if [[ "$pgid" == "$pid" ]] && group_has_live_members "$pgid"; then echo "$name process group still has live members; keeping tracking files." >&2; return 1
  else group_status=$?; [[ "$group_status" == 1 ]] || { echo "Could not inspect $name process group; keeping tracking files." >&2; return 1; }
  fi
  for _ in {1..30}; do
    still_running=0
    for ((index=0; index<${#member_pids[@]}; index++)); do
      current="$(process_start_identity "${member_pids[index]}")" || { echo "Could not verify $name process ${member_pids[index]}." >&2; return 1; }
      [[ "$current" == "${member_identities[index]}" ]] && still_running=1
    done
    [[ "$still_running" == 1 ]] || break
    sleep 0.2
  done
  if [[ "$still_running" == 1 ]]; then
    echo "$name did not exit; keeping its tracking files." >&2
    return 1
  fi
  if [[ "$name" == backend ]] && ! rm -f "$RUN_DIR/backend.frontend-port"; then echo "Could not clear backend port tracking file." >&2; return 1; fi
  if ! rm -f "$pid_file" "$identity_file" "$RUN_DIR/$name.config"; then
    echo "Could not clear $name tracking files." >&2
    return 1
  fi
  echo "$name stopped."
}

stop_services() {
  local status=0
  stop_service frontend || status=1
  stop_service backend || status=1
  return "$status"
}
