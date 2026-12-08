#!/usr/bin/env bash
# Initialize an ephemeral MIT Kerberos KDC (EXAMPLE.TEST on port 88) inside the
# rootcoz-mock-servers container at startup.
#
# Trust boundary:
#   - Service keytab: $TLS_KEY_DIR/http.keytab (mode 0600, private to this container,
#                     NEVER placed in any shared volume).
#   - KDC database:   $TLS_KEY_DIR/kdc-db/ (mode 0700, private to this container).
#   - Shared files:   $TLS_SHARE_DIR/krb5/krb5.conf (0644) and client.keytab (0640,
#                     root:0, read-only in clients via rootcoz-mock-servers-tls).
set -euo pipefail

KEY_DIR="${TLS_KEY_DIR:-/run/mock-servers-tls}"
SHARE_DIR="${TLS_SHARE_DIR:-/share/tls}"
KDC_DB_DIR="${KEY_DIR}/kdc-db"
KRB5_SHARE_DIR="${SHARE_DIR}/krb5"
KRB5_CONF="${KRB5_SHARE_DIR}/krb5.conf"
KDC_CONF="${KEY_DIR}/kdc.conf"
CLIENT_KEYTAB="${KRB5_SHARE_DIR}/client.keytab"
HTTP_KEYTAB="${KEY_DIR}/http.keytab"
KDC_PID_FILE="${KEY_DIR}/krb5kdc.pid"

# Defense in depth: service keytab must never sit in the shared volume.
rm -f "${SHARE_DIR}/http.keytab" "${KRB5_SHARE_DIR}/http.keytab"

mkdir -p "$KEY_DIR" "$KRB5_SHARE_DIR"
chmod 700 "$KEY_DIR"

# Stop any prior krb5kdc process if entrypoint is re-run in the same container.
if [[ -f "$KDC_PID_FILE" ]]; then
  old_pid="$(cat "$KDC_PID_FILE" 2>/dev/null || true)"
  if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
    kill "$old_pid" 2>/dev/null || true
    sleep 0.2
  fi
  rm -f "$KDC_PID_FILE"
fi

cat >"$KRB5_CONF" <<'EOF'
[libdefaults]
    default_realm = EXAMPLE.TEST
    dns_lookup_realm = false
    dns_lookup_kdc = false
    rdns = false
    ticket_lifetime = 24h
    forwardable = true

[realms]
    EXAMPLE.TEST = {
        kdc = rootcoz-mock-servers:88
        admin_server = rootcoz-mock-servers
    }

[domain_realm]
    rootcoz-mock-servers = EXAMPLE.TEST
    .example.test = EXAMPLE.TEST
    example.test = EXAMPLE.TEST
EOF
chmod 644 "$KRB5_CONF"

cat >"$KDC_CONF" <<EOF
[kdcdefaults]
    kdc_ports = 88
    kdc_tcp_ports = 88

[realms]
    EXAMPLE.TEST = {
        database_name = ${KDC_DB_DIR}/principal
        admin_keytab = ${KDC_DB_DIR}/kadm5.keytab
        acl_file = ${KDC_DB_DIR}/kadm5.acl
        key_stash_file = ${KDC_DB_DIR}/.k5.EXAMPLE.TEST
        max_life = 24h 0m 0s
        max_renewable_life = 7d 0h 0m 0s
    }
EOF
chmod 600 "$KDC_CONF"

export KRB5_CONFIG="$KRB5_CONF"
export KRB5_KDC_PROFILE="$KDC_CONF"

# Always recreate ephemeral KDC DB and both keytabs together so kvnos match.
rm -rf "$KDC_DB_DIR" "$HTTP_KEYTAB" "$CLIENT_KEYTAB"
mkdir -p "$KDC_DB_DIR"
chmod 700 "$KDC_DB_DIR"
touch "${KDC_DB_DIR}/kadm5.acl"

kdb5_util create -r EXAMPLE.TEST -s -P e2e-kdc-master >/dev/null

kadmin.local -q "addprinc -randkey e2e-client@EXAMPLE.TEST" >/dev/null
kadmin.local -q "ktadd -k ${CLIENT_KEYTAB} e2e-client@EXAMPLE.TEST" >/dev/null
chown 0:0 "$CLIENT_KEYTAB"
chmod 640 "$CLIENT_KEYTAB"

kadmin.local -q "addprinc -randkey HTTP/rootcoz-mock-servers@EXAMPLE.TEST" >/dev/null
kadmin.local -q "ktadd -k ${HTTP_KEYTAB} HTTP/rootcoz-mock-servers@EXAMPLE.TEST" >/dev/null
chmod 600 "$HTTP_KEYTAB"

krb5kdc -P "$KDC_PID_FILE"

python - <<'PY'
import socket
import sys
import time

deadline = time.monotonic() + 10.0
while time.monotonic() < deadline:
    try:
        with socket.create_connection(("127.0.0.1", 88), timeout=0.5):
            sys.exit(0)
    except OSError:
        time.sleep(0.1)
print("[krb5] timed out waiting for krb5kdc on TCP :88", file=sys.stderr)
sys.exit(1)
PY

echo "[krb5] KDC EXAMPLE.TEST listening on :88 (client keytab: $CLIENT_KEYTAB, service keytab: $HTTP_KEYTAB [0600])"
