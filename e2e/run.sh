#!/usr/bin/env bash
# One-command E2E stack for this git worktree.
#
# Brings up the shared `rootcoz-mock-servers` container (reused when already up) plus
# an isolated RootCoz container named after this worktree, with zero host leftovers:
# the database lives in a named Docker volume and every generated secret/port lives
# in ${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/<container>.env (mode 600) — never
# in the repository tree.
#
# Commands:
#   up [--detach] [--watch] [--rebuild] [--with-github] [--env-file <file>]
#   down [--all]
#   status
#   check
#   test [--mock-only|--fullstack-only] [pytest args...]
set -euo pipefail

E2E_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$E2E_DIR/.." && pwd)"
COMPOSE_FILE="$E2E_DIR/docker-compose.yaml"
MOCK_SERVERS_RUN="$E2E_DIR/mock-servers/run.sh"

SLUG="$(basename "$REPO_ROOT" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9-' '-' | sed 's/^-//;s/-$//')"
REPO_HASH="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:6])' "$REPO_ROOT")"
CONTAINER="rootcoz-e2e-${SLUG}-${REPO_HASH}"
STATE_DIR="${XDG_RUNTIME_DIR:-${HOME}/.cache}/rootcoz-e2e"
STATE_FILE="$STATE_DIR/${CONTAINER}.env"
STATE_LOCK="$STATE_DIR/${CONTAINER}.lock"
MOCK_SERVERS="rootcoz-mock-servers"
CA_BUNDLE="/etc/rootcoz-mock-servers/ca-bundle.crt"
# Host ports this stack must never grab (dev server, mock-servers peers, dashboards, OIDC).
RESERVED_PORTS="8700 5173 9100 8085 18085"

log() { echo "[e2e] $*"; }
die() {
  echo "[e2e] ERROR: $*" >&2
  exit 1
}

# --- state file & safe env parsing ------------------------------------------

ensure_state_dir() {
  if [[ -L "$STATE_DIR" ]]; then
    die "refusing symlink state directory: $STATE_DIR"
  fi
  mkdir -p "$STATE_DIR"
  if [[ ! -d "$STATE_DIR" || -L "$STATE_DIR" || ! -O "$STATE_DIR" ]]; then
    die "state directory must be a non-symlink directory owned by current user: $STATE_DIR"
  fi
  chmod 700 "$STATE_DIR"
}

verify_state_file() {
  if [[ -e "$STATE_FILE" || -L "$STATE_FILE" ]]; then
    if [[ ! -f "$STATE_FILE" || -L "$STATE_FILE" || ! -O "$STATE_FILE" ]]; then
      die "refusing untrusted state file (must be a regular file owned by current user): $STATE_FILE"
    fi
  fi
}

load_env_file() {
  # Safely parse KEY=VALUE lines as data (never `source` or `eval`).
  # mode="state": load generated E2E state keys.
  # mode="passthrough": load only allowlisted user passthrough keys so Compose
  # project/ports/secrets and host shell variables cannot be overridden.
  local file="$1"
  local mode="${2:-passthrough}"
  [[ -f "$file" && ! -L "$file" ]] || die "env file must be a regular non-symlink file: $file"
  local parsed
  parsed="$(
    python3 - "$file" "$mode" <<'PY'
import base64
import re
import sys

path, mode = sys.argv[1], sys.argv[2]
PASSTHROUGH_ALLOWED = {
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "AI_PROVIDER",
    "AI_MODEL",
    "E2E_LOG_LEVEL",
}
STATE_ALLOWED = {
    "E2E_PROJECT_NAME",
    "E2E_CONTAINER_NAME",
    "E2E_UID",
    "E2E_API_PORT",
    "E2E_SIDECAR_PORT",
    "E2E_ADMIN_KEY",
    "E2E_ENCRYPTION_KEY",
    "MOCK_SERVERS_RUN_ID",
    "E2E_LOG_LEVEL",
}
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
allowed = STATE_ALLOWED if mode == "state" else PASSTHROUGH_ALLOWED

with open(path, encoding="utf-8") as fh:
    for lineno, raw in enumerate(fh, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            print(
                f"[e2e] ERROR: {path}:{lineno}: expected KEY=VALUE",
                file=sys.stderr,
            )
            sys.exit(1)
        key, value = line.split("=", 1)
        key = key.strip()
        if not KEY_RE.match(key):
            print(
                f"[e2e] ERROR: {path}:{lineno}: invalid variable name {key!r}",
                file=sys.stderr,
            )
            sys.exit(1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key not in allowed:
            if mode == "passthrough":
                print(
                    f"[e2e] WARNING: ignoring disallowed key {key!r} in {path}:{lineno} "
                    f"(allowed: {', '.join(sorted(allowed))})",
                    file=sys.stderr,
                )
            continue
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        print(f"{key}={encoded}")
PY
  )" || die "failed to parse env file: $file"
  local key b64 val
  while IFS='=' read -r key b64; do
    [[ -n "$key" ]] || continue
    val="$(printf '%s' "$b64" | base64 -d)"
    export "$key=$val"
  done <<<"$parsed"
}

read_state() {
  # read_state <KEY> — empty when the key or file is absent.
  [[ -f "$STATE_FILE" && ! -L "$STATE_FILE" && -O "$STATE_FILE" ]] || return 0
  sed -n "s/^$1=//p" "$STATE_FILE" | tail -n1
}

port_busy() {
  python3 - "$1" <<'PY'
import socket
import sys

sock = socket.socket()
try:
    sock.bind(("127.0.0.1", int(sys.argv[1])))
except OSError:
    sys.exit(0)  # busy
finally:
    sock.close()
sys.exit(1)
PY
}

alloc_ports() {
  # Two distinct free ports (API/UI + sidecar), none of them reserved.
  python3 - "$@" <<'PY'
import socket
import sys

taken = {int(p) for p in sys.argv[1:]}
picked = []
while len(picked) < 2:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    if port not in taken:
        taken.add(port)
        picked.append(port)
print(*picked)
PY
}

write_state_atomic() {
  local api_port="$1" sidecar_port="$2"
  local admin_key="$3" enc_key="$4" run_id="$5"
  local tmp
  tmp="$(mktemp "$STATE_DIR/.${CONTAINER}.env.XXXXXX")"
  chmod 600 "$tmp"
  cat >"$tmp" <<EOF
# Generated by e2e/run.sh for $CONTAINER — ephemeral, never commit.
# Read E2E_ADMIN_KEY from this file; it is not printed to stdout.
E2E_PROJECT_NAME=$CONTAINER
E2E_CONTAINER_NAME=$CONTAINER
E2E_UID=$(id -u)
E2E_API_PORT=$api_port
E2E_SIDECAR_PORT=$sidecar_port
E2E_ADMIN_KEY=$admin_key
E2E_ENCRYPTION_KEY=$enc_key
MOCK_SERVERS_RUN_ID=$run_id
E2E_LOG_LEVEL=${E2E_LOG_LEVEL:-INFO}
EOF
  mv -f "$tmp" "$STATE_FILE"
  chmod 600 "$STATE_FILE"
}

ensure_state() {
  ensure_state_dir
  (
    flock -x 9
    verify_state_file

    local admin_key="" enc_key="" run_id=""
    local api_port="" sidecar_port=""
    if [[ -f "$STATE_FILE" ]]; then
      admin_key="$(read_state E2E_ADMIN_KEY)"
      enc_key="$(read_state E2E_ENCRYPTION_KEY)"
      run_id="$(read_state MOCK_SERVERS_RUN_ID)"
      api_port="$(read_state E2E_API_PORT)"
      sidecar_port="$(read_state E2E_SIDECAR_PORT)"
    fi

    local have_secrets=0
    if [[ -n "$admin_key" && -n "$enc_key" && -n "$run_id" ]]; then
      have_secrets=1
    fi

    local ports_ok=0
    if [[ -n "$api_port" && -n "$sidecar_port" ]]; then
      if container_running; then
        ports_ok=1
      else
        ports_ok=1
        local p
        for p in "$api_port" "$sidecar_port"; do
          if port_busy "$p"; then
            log "port $p is busy — reallocating ports (preserving existing secrets)"
            ports_ok=0
            break
          fi
        done
      fi
    fi

    if [[ "$have_secrets" -eq 1 && "$ports_ok" -eq 1 ]]; then
      log "reusing state file $STATE_FILE"
      return 0
    fi

    local -a ports
    # shellcheck disable=SC2086  # RESERVED_PORTS is a deliberate word list
    read -r -a ports <<<"$(alloc_ports $RESERVED_PORTS)"
    if [[ "$have_secrets" -eq 0 ]]; then
      run_id="e2e-$(date +%s)-$$"
      admin_key="e2e-admin-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
      enc_key="$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
    fi
    write_state_atomic "${ports[0]}" "${ports[1]}" "$admin_key" "$enc_key" "$run_id"
    log "wrote state file $STATE_FILE (mode 600)"
  ) 9>"$STATE_LOCK"
}

# --- compose ----------------------------------------------------------------

compose() {
  docker compose -f "$COMPOSE_FILE" --env-file "$1" "${@:2}"
}

env_file_for_teardown() {
  # `down` must still work after the state file was removed or never created.
  if [[ -f "$STATE_FILE" && ! -L "$STATE_FILE" && -O "$STATE_FILE" ]]; then
    echo "$STATE_FILE"
    return 0
  fi
  local tmp
  tmp="$(mktemp "${TMPDIR:-/tmp}/rootcoz-e2e-down.XXXXXX")"
  cat >"$tmp" <<EOF
E2E_PROJECT_NAME=$CONTAINER
E2E_CONTAINER_NAME=$CONTAINER
E2E_ADMIN_KEY=unused
E2E_ENCRYPTION_KEY=unused
EOF
  echo "$tmp"
}

container_running() {
  [[ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)" == "true" ]]
}

# --- commands ---------------------------------------------------------------

cmd_up() {
  local detach=1 extra=() env_passthrough=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --detach) detach=1 ;;
      --watch) detach=0 ;;
      --rebuild) extra+=(--rebuild) ;;
      --with-github) extra+=(--with-github) ;;
      --env-file)
        [[ $# -ge 2 ]] || die "--env-file needs a path"
        env_passthrough="$2"
        shift
        ;;
      -h | --help)
        echo "Usage: $0 up [--detach] [--watch] [--rebuild] [--with-github] [--env-file <file>]"
        return 0
        ;;
      *) die "unknown option for up: $1" ;;
    esac
    shift
  done

  # 1. Shared mock servers first: started if missing, reused when already healthy.
  "$MOCK_SERVERS_RUN" up "${extra[@]}"

  # 2. Ephemeral ports + secrets, stored outside the repository.
  ensure_state

  # 3. Host UID so /data stays writable; optional AI env passthrough (parsed as data).
  E2E_UID="$(id -u)"
  export E2E_UID
  if [[ -n "$env_passthrough" ]]; then
    [[ -f "$env_passthrough" ]] || die "env file not found: $env_passthrough"
    load_env_file "$env_passthrough" passthrough
    log "loaded optional env file $env_passthrough"
  fi

  # 4. Start this worktree's isolated RootCoz container.
  log "starting $CONTAINER"
  compose "$STATE_FILE" up -d --build --wait

  local run_id
  run_id="$(read_state MOCK_SERVERS_RUN_ID)"

  # 5. Reset this run's mock-server namespace (requests, faults, created objects).
  docker exec "$CONTAINER" curl -fsS --cacert "$CA_BUNDLE" -X POST \
    "https://$MOCK_SERVERS:9911/__meta/reset?ns=$run_id" >/dev/null
  log "reset mock-servers namespace $run_id"

  # 6. Parseable summary — the admin key is never echoed, only its file.
  local api_port sidecar_port
  api_port="$(read_state E2E_API_PORT)"
  sidecar_port="$(read_state E2E_SIDECAR_PORT)"
  cat <<EOF

RootCoz E2E stack is up.
  UI / API URL:          http://localhost:$api_port
  Sidecar URL:           http://localhost:$sidecar_port
  Container name:        $CONTAINER
  MOCK_SERVERS_RUN_ID:   $run_id
  State file (mode 600, contains E2E_ADMIN_KEY): $STATE_FILE

Tear down: ./e2e/run.sh down        (leaves shared $MOCK_SERVERS running)
           ./e2e/run.sh down --all  (also stops $MOCK_SERVERS)
EOF

  if [[ "$detach" -eq 0 ]]; then
    log "watching logs (Ctrl-C leaves the container running)"
    compose "$STATE_FILE" logs -f
  fi
}

cmd_down() {
  local all=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --all) all=1 ;;
      -h | --help)
        echo "Usage: $0 down [--all]"
        return 0
        ;;
      *) die "unknown option for down: $1" ;;
    esac
    shift
  done

  local env_file tmp_file=""
  env_file="$(env_file_for_teardown)"
  [[ "$env_file" == "$STATE_FILE" ]] || tmp_file="$env_file"

  log "removing $CONTAINER and its volumes"
  compose "$env_file" down -v --remove-orphans
  [[ -z "$tmp_file" ]] || rm -f "$tmp_file"
  if [[ -d "$STATE_DIR" && ! -L "$STATE_DIR" && -O "$STATE_DIR" ]]; then
    (
      flock -x 9
      rm -f "$STATE_FILE"
    ) 9>"$STATE_LOCK"
    rm -f "$STATE_LOCK"
  fi
  log "removed state file $STATE_FILE"

  if [[ "$all" -eq 1 ]]; then
    "$MOCK_SERVERS_RUN" down
  else
    log "left shared $MOCK_SERVERS running (use --all to stop it)"
  fi
}

cmd_status() {
  if container_running; then
    echo "[e2e] container: $CONTAINER (running=true, health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER"))"
    echo "[e2e] UI/API URL:  http://localhost:$(read_state E2E_API_PORT)"
    echo "[e2e] Sidecar URL: http://localhost:$(read_state E2E_SIDECAR_PORT)"
    echo "[e2e] MOCK_SERVERS_RUN_ID: $(read_state MOCK_SERVERS_RUN_ID)"
    if [[ -f "$STATE_FILE" ]]; then
      echo "[e2e] state file: $STATE_FILE"
    fi
  else
    echo "[e2e] container: $CONTAINER (absent)"
  fi
  "$MOCK_SERVERS_RUN" status
}

cmd_check() {
  TRUST_BOUNDARY_REQUIRE_LIVE=1 ROOTCOZ_CONTAINER_NAME="$CONTAINER" "$MOCK_SERVERS_RUN" check
}

run_fullstack_tests() {
  if ! container_running; then
    die "$CONTAINER is not running. Start the stack first with: ./e2e/run.sh up --detach"
  fi
  verify_state_file
  if [[ ! -f "$STATE_FILE" ]]; then
    die "state file not found: $STATE_FILE. Start the stack first with: ./e2e/run.sh up --detach"
  fi
  log "running Layer 2 full-stack suite against $CONTAINER"
  (
    load_env_file "$STATE_FILE" state
    uv run --project "$REPO_ROOT" pytest \
      -c "$E2E_DIR/tests/pytest.ini" \
      "$E2E_DIR/tests/test_rootcoz_fullstack.py" \
      -v "$@"
  )
}

cmd_test() {
  local run_mock=1 run_fullstack=1
  local -a pytest_args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --mock-only)
        run_mock=1
        run_fullstack=0
        ;;
      --fullstack-only)
        run_mock=0
        run_fullstack=1
        ;;
      -h | --help)
        echo "Usage: $0 test [--mock-only | --fullstack-only] [pytest args...]"
        return 0
        ;;
      *)
        pytest_args+=("$1")
        ;;
    esac
    shift
  done

  if [[ "$run_mock" -eq 1 ]]; then
    log "running Layer 1 mock-servers suite"
    "$MOCK_SERVERS_RUN" test "${pytest_args[@]}"
  fi
  if [[ "$run_fullstack" -eq 1 ]]; then
    run_fullstack_tests "${pytest_args[@]}"
  fi
}

usage() {
  cat <<'EOF'
Usage: ./e2e/run.sh <command> [args]

Commands:
  up [--detach] [--watch] [--rebuild] [--with-github] [--env-file <file>]
                        Start shared rootcoz-mock-servers (reused when healthy) and
                        this worktree's isolated RootCoz E2E container
  down [--all]          Remove this worktree's container + /data volume (+ all mock servers)
  status                Show this container's URLs plus shared mock-servers status
  check                 Run the 4 static checks (covers this running container)
  test [--mock-only|--fullstack-only] [pytest args...]
                        Run Layer 1 (mock-servers) and Layer 2 (full-stack RootCoz) suites
EOF
}

cmd="${1:-}"
shift || true

case "$cmd" in
  up) cmd_up "$@" ;;
  down) cmd_down "$@" ;;
  status) cmd_status "$@" ;;
  check) cmd_check "$@" ;;
  test) cmd_test "$@" ;;
  -h | --help | "") usage ;;
  *)
    echo "[e2e] unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
