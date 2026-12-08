#!/usr/bin/env bash
# Zero-prep lifecycle runner for the single shared rootcoz-mock-servers container.
#
# Commands:
#   up [--rebuild] [--with-github]  Start (or idempotently reuse) rootcoz-mock-servers
#   down                            Stop & remove container, TLS volume, and network
#   status                          Show container health, mounts, namespaces, peers
#   check                           Run all 4 static checks
#   test [pytest args...]           Ensure mock-servers is up and run live pytest suite
set -euo pipefail

MOCK_SERVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$MOCK_SERVERS_DIR/../.." && pwd)"
COMPOSE_FILE="$MOCK_SERVERS_DIR/docker-compose.yaml"
ANNOTATIONS="$MOCK_SERVERS_DIR/annotations.yaml"
CONTAINER="rootcoz-mock-servers"
NETWORK="rootcoz-mock-servers-net"
TLS_VOLUME="rootcoz-mock-servers-tls"
IMAGE="rootcoz-mock-servers:dev"

run_py() {
  if command -v uv >/dev/null 2>&1 && [[ -f "$REPO_ROOT/pyproject.toml" ]]; then
    uv run --project "$REPO_ROOT" python "$@"
  else
    python3 "$@"
  fi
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

export_aliases() {
  local with_github="$1"
  while IFS='=' read -r var val; do
    [[ -n "$var" ]] || continue
    export "$var=$val"
  done < <(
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
  )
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
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --rebuild) rebuild=1 ;;
      --with-github) with_github=1 ;;
      -h|--help)
        echo "Usage: $0 up [--rebuild] [--with-github]"
        return 0
        ;;
      *)
        echo "[mock-servers] unknown option for up: $1" >&2
        return 2
        ;;
    esac
    shift
  done

  if ! docker network inspect "$NETWORK" >/dev/null 2>&1; then
    docker network create "$NETWORK" >/dev/null
    echo "[mock-servers] created network $NETWORK"
  fi

  local need_recreate="$rebuild"
  if [[ "$need_recreate" -eq 0 ]] && container_running && [[ "$(container_health)" == "healthy" ]]; then
    if [[ "$with_github" -eq 1 ]] && ! has_github_alias; then
      need_recreate=1
    else
      echo "[mock-servers] reusing healthy $CONTAINER"
    fi
  else
    need_recreate=1
  fi

  if [[ "$need_recreate" -eq 1 ]]; then
    export_aliases "$with_github"
    local up_args=(-d)
    if [[ "$rebuild" -eq 1 ]]; then
      up_args+=(--build --force-recreate)
    else
      up_args+=(--build)
    fi
    docker compose -f "$COMPOSE_FILE" up "${up_args[@]}"
    wait_healthy
  fi

  local health_json
  health_json="$(docker exec "$CONTAINER" curl -fsS --cacert /share/tls/ca-bundle.crt https://localhost:9911/__meta/health)"
  echo "[mock-servers] ready: $health_json"
  echo "[mock-servers] base URL (on $NETWORK): https://${CONTAINER}:9911"
  echo "[mock-servers] attach a RootCoz stack with:"
  echo "  MOCK_SERVERS_RUN_ID=e2e-local docker compose -f docker-compose.yaml -f e2e/mock-servers/docker-compose.overlay.yaml up -d"
}

cmd_down() {
  if docker inspect "$CONTAINER" >/dev/null 2>&1; then
    docker compose -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1 || docker rm -f "$CONTAINER" >/dev/null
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

  if docker network inspect "$NETWORK" >/dev/null 2>&1; then
    local peers
    peers="$(docker network inspect --format '{{range .Containers}}{{.Name}} {{end}}' "$NETWORK" 2>/dev/null || true)"
    if [[ -n "${peers// /}" ]]; then
      echo "[mock-servers] network $NETWORK still has attached container(s): ${peers% }; left intact"
    else
      docker network rm "$NETWORK" >/dev/null
      echo "[mock-servers] removed network $NETWORK"
    fi
  fi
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
  cmd_up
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
  up [--rebuild] [--with-github]  Build/start or reuse healthy rootcoz-mock-servers
  down                            Remove container, shared TLS volume, and network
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
