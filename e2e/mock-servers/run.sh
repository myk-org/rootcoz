#!/usr/bin/env bash
# Zero-prep lifecycle runner for the single shared rootcoz-mock-servers container.
#
# Commands:
#   up [--rebuild] [--with-github] [--force]  Start (or idempotently reuse) rootcoz-mock-servers
#   down [--force]                            Stop & remove container, TLS volume, and network
#   status                                    Show container health, mounts, namespaces, peers
#   check                                     Run all 4 static checks
#   test [pytest args...]                     Ensure mock-servers is up and run live pytest suite
set -euo pipefail

MOCK_SERVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$MOCK_SERVERS_DIR/../.." && pwd)"
COMPOSE_FILE="$MOCK_SERVERS_DIR/docker-compose.yaml"
ANNOTATIONS="$MOCK_SERVERS_DIR/annotations.yaml"
CONTAINER="rootcoz-mock-servers"
NETWORK="rootcoz-mock-servers-net"
TLS_VOLUME="rootcoz-mock-servers-tls"
IMAGE="rootcoz-mock-servers:dev"
LOCK_DIR="${XDG_RUNTIME_DIR:-${HOME}/.cache}/rootcoz-e2e"
LOCK_FILE="$LOCK_DIR/mock-servers.lock"

ensure_lock_dir() {
  if [[ -L "$LOCK_DIR" ]]; then
    echo "[mock-servers] ERROR: refusing symlink lock directory: $LOCK_DIR" >&2
    return 1
  fi
  mkdir -p "$LOCK_DIR"
  if [[ ! -d "$LOCK_DIR" || -L "$LOCK_DIR" || ! -O "$LOCK_DIR" ]]; then
    echo "[mock-servers] ERROR: lock directory must be a non-symlink directory owned by current user: $LOCK_DIR" >&2
    return 1
  fi
  chmod 700 "$LOCK_DIR"
}

acquire_lock() {
  ensure_lock_dir
  while :; do
    if [[ -L "$LOCK_FILE" ]]; then
      echo "[mock-servers] ERROR: refusing symlink lock file: $LOCK_FILE" >&2
      return 1
    fi
    exec 9>"$LOCK_FILE"
    flock -x 9
    if python3 -c 'import os, sys; a = os.stat(sys.argv[1]); b = os.fstat(9); sys.exit(0 if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino) else 1)' "$LOCK_FILE" 2>/dev/null; then
      return 0
    fi
    exec 9>&-
  done
}

run_py() {
  if command -v uv >/dev/null 2>&1 && [[ -f "$REPO_ROOT/pyproject.toml" ]]; then
    uv run --project "$REPO_ROOT" python "$@"
  else
    python3 "$@"
  fi
}

compose() {
  local compose_file="$COMPOSE_FILE"
  (
    unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_PROFILES COMPOSE_ENV_FILES
    docker compose -p "$CONTAINER" -f "$compose_file" "$@"
  )
}

container_running() {
  [[ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)" == "true" ]]
}

container_health() {
  docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER" 2>/dev/null || echo "missing"
}

has_github_alias() {
  docker inspect --format '{{range .NetworkSettings.Networks}}{{range .Aliases}}{{.}} {{end}}{{end}}' "$CONTAINER" 2>/dev/null \
    | grep -qw 'api.github.com'
}

active_peers() {
  # Names of containers on $NETWORK other than $CONTAINER itself.
  if ! docker network inspect "$NETWORK" >/dev/null 2>&1; then
    return 0
  fi
  local raw name peers=()
  raw="$(docker network inspect --format '{{range .Containers}}{{.Name}} {{end}}' "$NETWORK" 2>/dev/null || true)"
  for name in $raw; do
    [[ "$name" == "$CONTAINER" ]] && continue
    peers+=("$name")
  done
  echo "${peers[*]:-}"
}

export_aliases() {
  local with_github="$1"
  local aliases_out
  aliases_out="$(
    run_py - "$ANNOTATIONS" "$with_github" <<'PY'
import sys
import yaml

with open(sys.argv[1], encoding="utf-8") as fh:
    data = yaml.safe_load(fh)
with_github = sys.argv[2] == "1"
defaults = data["aliases"]
for mount in data["mounts"]:
    var = mount.get("alias_var")
    if not var:
        continue
    if mount.get("active_when") == "--with-github" and not with_github:
        print(f"{var}={defaults[var]}")
    else:
        print(f"{var}={mount['host']}")
PY
  )" || {
    echo "[mock-servers] ERROR: failed to resolve vendor aliases from $ANNOTATIONS" >&2
    return 1
  }
  if [[ -z "${aliases_out// /}" ]]; then
    echo "[mock-servers] ERROR: no vendor aliases resolved from $ANNOTATIONS" >&2
    return 1
  fi
  local var val
  while IFS='=' read -r var val; do
    [[ -n "$var" ]] || continue
    export "$var=$val"
  done <<<"$aliases_out"
}

wait_healthy() {
  local deadline=$((SECONDS + 60))
  while (( SECONDS < deadline )); do
    local status
    status="$(container_health)"
    if [[ "$status" == "healthy" ]]; then
      return 0
    fi
    if [[ "$status" == "unhealthy" ]]; then
      echo "[mock-servers] container became unhealthy" >&2
      docker logs --tail 50 "$CONTAINER" >&2 || true
      return 1
    fi
    sleep 1
  done
  echo "[mock-servers] timed out waiting for $CONTAINER to become healthy (state=$(container_health))" >&2
  docker logs --tail 50 "$CONTAINER" >&2 || true
  return 1
}

cmd_up() {
  local rebuild=0
  local with_github=0
  local force=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --rebuild) rebuild=1 ;;
      --with-github) with_github=1 ;;
      --force) force=1 ;;
      -h|--help)
        echo "Usage: $0 up [--rebuild] [--with-github] [--force]"
        return 0
        ;;
      *)
        echo "[mock-servers] unknown option for up: $1" >&2
        return 2
        ;;
    esac
    shift
  done

  (
    acquire_lock

    if ! docker network inspect "$NETWORK" >/dev/null 2>&1; then
      docker network create "$NETWORK" >/dev/null
      echo "[mock-servers] created network $NETWORK"
    fi

    local need_recreate="$rebuild"
    if [[ "$need_recreate" -eq 0 ]] && container_running && [[ "$(container_health)" == "healthy" ]]; then
      if [[ "$with_github" -eq 1 ]] && ! has_github_alias; then
        need_recreate=1
      elif [[ "$with_github" -eq 0 ]] && has_github_alias; then
        need_recreate=1
      else
        echo "[mock-servers] reusing healthy $CONTAINER"
      fi
    else
      need_recreate=1
    fi

    if [[ "$need_recreate" -eq 1 ]]; then
      if container_running && [[ "$force" -eq 0 ]]; then
        local peers
        peers="$(active_peers)"
        if [[ -n "$peers" ]]; then
          echo "[mock-servers] ERROR: refusing to recreate $CONTAINER while peer container(s) are attached to $NETWORK: $peers" >&2
          echo "[mock-servers] stop those stacks first or re-run with --force" >&2
          return 1
        fi
      fi
      export_aliases "$with_github"
      local up_args=(-d --build --force-recreate)
      compose up "${up_args[@]}"
      wait_healthy
    fi

    local health_json
    health_json="$(docker exec "$CONTAINER" curl -fsS --cacert /share/tls/ca-bundle.crt https://localhost:9911/__meta/health)"
    echo "[mock-servers] ready: $health_json"
    echo "[mock-servers] base URL (on $NETWORK): https://${CONTAINER}:9911"
    echo "[mock-servers] attach a RootCoz stack with:"
    echo "  MOCK_SERVERS_RUN_ID=e2e-local docker compose -f docker-compose.yaml -f e2e/mock-servers/docker-compose.overlay.yaml up -d"
  )
}

cmd_down() {
  local force=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --force) force=1 ;;
      -h|--help)
        echo "Usage: $0 down [--force]"
        return 0
        ;;
      *)
        echo "[mock-servers] unknown option for down: $1" >&2
        return 2
        ;;
    esac
    shift
  done

  (
    acquire_lock

    if docker inspect "$CONTAINER" >/dev/null 2>&1; then
      local peers
      peers="$(active_peers)"
      if [[ -n "$peers" && "$force" -eq 0 ]]; then
        echo "[mock-servers] ERROR: refusing to stop $CONTAINER while peer container(s) are attached to $NETWORK: $peers" >&2
        echo "[mock-servers] stop those stacks first or re-run with --force" >&2
        return 1
      fi
      compose down --remove-orphans >/dev/null 2>&1 || docker rm -f "$CONTAINER" >/dev/null
      echo "[mock-servers] removed container $CONTAINER"
    else
      echo "[mock-servers] container $CONTAINER not present"
    fi

    if docker volume inspect "$TLS_VOLUME" >/dev/null 2>&1; then
      if docker volume rm "$TLS_VOLUME" >/dev/null 2>&1; then
        echo "[mock-servers] removed volume $TLS_VOLUME"
      else
        echo "[mock-servers] volume $TLS_VOLUME is still in use by another container; left intact"
      fi
    fi

    local leftover_peers=""
    if docker network inspect "$NETWORK" >/dev/null 2>&1; then
      leftover_peers="$(docker network inspect --format '{{range .Containers}}{{.Name}} {{end}}' "$NETWORK" 2>/dev/null || true)"
      if [[ -n "${leftover_peers// /}" ]]; then
        echo "[mock-servers] network $NETWORK still has attached container(s): ${leftover_peers% }; left intact"
      else
        docker network rm "$NETWORK" >/dev/null
        echo "[mock-servers] removed network $NETWORK"
      fi
    fi

    if [[ -z "${leftover_peers// /}" ]]; then
      rm -f "$LOCK_FILE"
    fi
  )
}

cmd_status() {
  if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
    echo "[mock-servers] container: absent"
  else
    local running health
    running="$(docker inspect --format '{{.State.Running}}' "$CONTAINER")"
    health="$(container_health)"
    echo "[mock-servers] container: $CONTAINER (running=$running, health=$health)"
    if [[ "$running" == "true" ]]; then
      local payload
      if payload="$(docker exec "$CONTAINER" curl -fsS --cacert /share/tls/ca-bundle.crt https://localhost:9911/__meta/health 2>/dev/null)"; then
        echo "[mock-servers] health: $payload"
      fi
    fi
  fi

  if docker network inspect "$NETWORK" >/dev/null 2>&1; then
    local peers
    peers="$(docker network inspect --format '{{range .Containers}}{{.Name}} {{end}}' "$NETWORK")"
    echo "[mock-servers] network $NETWORK peers: ${peers:-<none>}"
  else
    echo "[mock-servers] network $NETWORK: absent"
  fi
}

cmd_check() {
  local rc=0
  for script in \
    "$MOCK_SERVERS_DIR/checks/trust_boundary.py" \
    "$MOCK_SERVERS_DIR/checks/vendor_hosts.py" \
    "$MOCK_SERVERS_DIR/checks/alias_off_render.py" \
    "$MOCK_SERVERS_DIR/checks/no_internal_refs.py"; do
    run_py "$script" || rc=1
  done
  return "$rc"
}

cmd_test() {
  if ! (container_running && [[ "$(container_health)" == "healthy" ]]); then
    cmd_up
  fi
  docker run --rm \
    --network "$NETWORK" \
    -e SSL_CERT_FILE=/etc/rootcoz-mock-servers/ca-bundle.crt \
    -e REQUESTS_CA_BUNDLE=/etc/rootcoz-mock-servers/ca-bundle.crt \
    -e KRB5_CONFIG=/etc/rootcoz-mock-servers/krb5/krb5.conf \
    -v "${TLS_VOLUME}:/etc/rootcoz-mock-servers:ro" \
    -v "${MOCK_SERVERS_DIR}/tests:/tests:ro" \
    "$IMAGE" \
    pytest -c /tests/pytest.ini -p no:cacheprovider /tests -v "$@"
}

usage() {
  cat <<'EOF'
Usage: ./e2e/mock-servers/run.sh <command> [args]

Commands:
  up [--rebuild] [--with-github] [--force]
                                  Build/start or reuse healthy rootcoz-mock-servers
  down [--force]                  Remove container, shared TLS volume, and network
  status                          Inspect container health, mounts, namespaces, peers
  check                           Run all 4 static checks
  test [pytest args...]           Run live pytest suite in an ephemeral container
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
  -h|--help|"") usage ;;
  *)
    echo "[mock-servers] unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
