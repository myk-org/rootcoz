#!/usr/bin/env bash
# Generate container-private TLS + OIDC signing keys, shared CA/mTLS bundle, and
# ephemeral MIT Kerberos KDC (EXAMPLE.TEST on :88), then launch serve.py.
set -euo pipefail

KEY_DIR="${TLS_KEY_DIR:-/run/mock-servers-tls}"
SHARE_DIR="${TLS_SHARE_DIR:-/share/tls}"

/app/tls/build-tls.sh
/app/krb5/init-kdc.sh

export TLS_CERT_FILE="${SHARE_DIR}/cert.pem"
export TLS_KEY_FILE="${KEY_DIR}/key.pem"
export OIDC_SIGNING_KEY_FILE="${KEY_DIR}/oidc-signing.pem"
export KRB5_CONFIG="${SHARE_DIR}/krb5/krb5.conf"
export KRB5_KTNAME="${KEY_DIR}/http.keytab"

exec python /app/serve.py
