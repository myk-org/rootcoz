#!/usr/bin/env bash
# Generate TLS material inside the rootcoz-mock-servers container at startup.
#
# Trust boundary:
#   - Private key:  $TLS_KEY_DIR/key.pem  (default /run/mock-servers-tls/key.pem, mode 0600,
#                   private to this container and NEVER placed in any shared volume).
#   - Shared files: $TLS_SHARE_DIR/cert.pem and $TLS_SHARE_DIR/ca-bundle.crt
#                   (default /share/tls/, backed by the rootcoz-mock-servers-tls volume).
#                   ca-bundle.crt appends cert.pem to certifi's public roots so httpx
#                   (SSL_CERT_FILE), requests (REQUESTS_CA_BUNDLE), and Node
#                   (NODE_EXTRA_CA_CERTS) trust both public CAs and the mock servers.
set -euo pipefail

ANNOTATIONS="${MOCK_SERVERS_ANNOTATIONS:-/app/annotations.yaml}"
KEY_DIR="${TLS_KEY_DIR:-/run/mock-servers-tls}"
SHARE_DIR="${TLS_SHARE_DIR:-/share/tls}"

KEY="${KEY_DIR}/key.pem"
CERT="${SHARE_DIR}/cert.pem"
BUNDLE="${SHARE_DIR}/ca-bundle.crt"
MTLS_DIR="${SHARE_DIR}/mtls"
CLIENT_CERT="${MTLS_DIR}/client-cert.pem"
CLIENT_KEY="${MTLS_DIR}/client-key.pem"
OIDC_KEY="${KEY_DIR}/oidc-signing.pem"

# Defense in depth: container-private keys must never sit in the shared volume.
rm -f "${SHARE_DIR}/key.pem" "${SHARE_DIR}/oidc-signing.pem" "${SHARE_DIR}/http.keytab"

mapfile -t SANS < <(python - "$ANNOTATIONS" <<'YAML'
import sys
import yaml

with open(sys.argv[1], encoding="utf-8") as fh:
    annotations = yaml.safe_load(fh)
hosts = [annotations["container"], "localhost"]
hosts += [m["host"] for m in annotations["mounts"] if m["routing"] == "host"]
for host in dict.fromkeys(hosts):
    print(host)
YAML
)
[[ ${#SANS[@]} -ge 2 ]] || { echo "[tls] no SANs read from $ANNOTATIONS" >&2; exit 1; }

cert_matches_key() {
  local key_pub cert_pub
  key_pub="$(openssl pkey -in "$KEY" -pubout 2>/dev/null || true)"
  cert_pub="$(openssl x509 -in "$CERT" -pubkey -noout 2>/dev/null || true)"
  [[ -n "$key_pub" && "$key_pub" == "$cert_pub" ]]
}

san_covered() {
  [[ -s "$KEY" && -s "$CERT" ]] || return 1
  cert_matches_key || return 1
  local present eku host
  present="$(openssl x509 -noout -ext subjectAltName -in "$CERT" 2>/dev/null || true)"
  for host in "${SANS[@]}"; do
    [[ "$present" == *"DNS:$host"* ]] || return 1
  done
  eku="$(openssl x509 -noout -ext extendedKeyUsage -in "$CERT" 2>/dev/null || true)"
  [[ "$eku" == *"TLS Web Server Authentication"* && "$eku" == *"TLS Web Client Authentication"* ]]
}

mkdir -p "$KEY_DIR" "$SHARE_DIR"
chmod 700 "$KEY_DIR"

if san_covered; then
  echo "[tls] reusing $CERT (covers ${#SANS[@]} SANs)"
else
  alt="$(printf 'DNS:%s,' "${SANS[@]}")"
  tmp_key="${KEY}.tmp.$$"
  tmp_cert="${CERT}.tmp.$$"
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$tmp_key" 2>/dev/null
  chmod 600 "$tmp_key"
  openssl req -x509 -new -sha256 -days 3650 -key "$tmp_key" -out "$tmp_cert" \
    -subj "/CN=rootcoz-mock-servers" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign" \
    -addext "extendedKeyUsage=serverAuth,clientAuth" \
    -addext "subjectAltName=${alt%,}"
  chmod 644 "$tmp_cert"
  mv -f "$tmp_key" "$KEY"
  mv -f "$tmp_cert" "$CERT"
  echo "[tls] wrote $CERT (${#SANS[@]} SANs: ${SANS[*]})"
fi

chmod 600 "$KEY"

# Generate client mTLS certificate + key signed by our CA ($CERT + $KEY).
mkdir -p "$MTLS_DIR"
client_cert_valid() {
  [[ -s "$CLIENT_KEY" && -s "$CLIENT_CERT" ]] || return 1
  openssl verify -purpose sslclient -CAfile "$CERT" "$CLIENT_CERT" >/dev/null 2>&1 || return 1
  local kpub cpub
  kpub="$(openssl pkey -in "$CLIENT_KEY" -pubout 2>/dev/null || true)"
  cpub="$(openssl x509 -in "$CLIENT_CERT" -pubkey -noout 2>/dev/null || true)"
  [[ -n "$kpub" && "$kpub" == "$cpub" ]]
}

if client_cert_valid; then
  echo "[tls] reusing $CLIENT_CERT"
else
  tmp_ckey="${CLIENT_KEY}.tmp.$$"
  tmp_ccsr="${KEY_DIR}/client.csr.tmp.$$"
  tmp_ccert="${CLIENT_CERT}.tmp.$$"
  tmp_cext="${KEY_DIR}/client-ext.cnf.tmp.$$"
  cat >"$tmp_cext" <<'EXT'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
EXT
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$tmp_ckey" 2>/dev/null
  # Mode 0640 (root:0) so RootCoz client containers (running in GID 0) can present the
  # mTLS client key without exposing it world-readable.
  chown 0:0 "$tmp_ckey"
  chmod 640 "$tmp_ckey"
  openssl req -new -key "$tmp_ckey" -subj "/CN=rootcoz-e2e-client" -out "$tmp_ccsr" 2>/dev/null
  openssl x509 -req -sha256 -days 3650 -in "$tmp_ccsr" \
    -CA "$CERT" -CAkey "$KEY" -CAserial "${KEY_DIR}/ca.srl" -CAcreateserial \
    -extfile "$tmp_cext" -out "$tmp_ccert" 2>/dev/null
  chmod 644 "$tmp_ccert"
  mv -f "$tmp_ckey" "$CLIENT_KEY"
  mv -f "$tmp_ccert" "$CLIENT_CERT"
  rm -f "$tmp_ccsr" "$tmp_cext"
  echo "[tls] wrote $CLIENT_CERT + $CLIENT_KEY (CN=rootcoz-e2e-client, clientAuth)"
fi
chown 0:0 "$CLIENT_KEY"
chmod 640 "$CLIENT_KEY"
chmod 644 "$CLIENT_CERT"

# Generate container-private 2048-bit RSA signing key for RS256 OIDC JWTs.
if [[ -s "$OIDC_KEY" ]]; then
  echo "[tls] reusing $OIDC_KEY"
else
  tmp_okey="${OIDC_KEY}.tmp.$$"
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$tmp_okey" 2>/dev/null
  chmod 600 "$tmp_okey"
  mv -f "$tmp_okey" "$OIDC_KEY"
  echo "[tls] wrote $OIDC_KEY (0600, RS256 OIDC signing key)"
fi
chmod 600 "$OIDC_KEY"

certifi_pem="$(python -c 'import certifi; print(certifi.where())')"
[[ -n "$certifi_pem" && -f "$certifi_pem" ]] || { echo "[tls] certifi cacert.pem not found" >&2; exit 1; }

tmp_bundle="${BUNDLE}.tmp.$$"
{ cat "$certifi_pem"; printf '\n'; cat "$CERT"; } > "$tmp_bundle"
chmod 644 "$tmp_bundle"
mv -f "$tmp_bundle" "$BUNDLE"
echo "[tls] wrote $BUNDLE ($(wc -c < "$BUNDLE") bytes: certifi + cert.pem)"
