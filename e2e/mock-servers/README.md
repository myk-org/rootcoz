# `rootcoz-mock-servers`

Self-contained HTTPS mock servers for all 17 external integration mounts RootCoz talks to
(plus an in-memory SMTP sink on `:1025`): Jenkins (including pipeline + child-job
fixtures), Prow, GCS, Jira (Basic/PAT, Atlassian OAuth token mint, scoped gateway,
attachments, and project security levels), Report Portal, Datadog (series + events),
GitHub (opt-in REST + `/github-oauth` OAuth2 SSO), OpenShift OAuth SSO (bare-origin
`/.well-known/oauth-authorization-server`, `/oauth/*`, `/apis/user.openshift.io/v1/*`),
offline Git Smart-HTTP (`/git/demo-repo.git` and `/git/private-demo-repo.git`), Slack
webhook (`/slack/webhook`), Sidecar SSE streaming + admin/fault stub (`/sidecar-fault`),
Greenwave / WaiverDB (Bearer, Basic, real mTLS on `:9912`, and real MIT Kerberos SPNEGO on
`EXAMPLE.TEST` `:88`), and a lightweight RS256 OIDC / SSO IdP (`/oidc`, also served over
plain HTTP on `127.0.0.1:18085` alongside bare-origin OpenShift OAuth and `/github-oauth`).

## Quick Start

Zero host setup and zero leftover files in the git working tree:

```bash
# Start (or idempotently reuse) the single shared container
./e2e/mock-servers/run.sh up

# Optionally also alias api.github.com (off by default so real GitHub works)
./e2e/mock-servers/run.sh up --with-github

# Run all 4 static checks (trust boundary, vendor hosts, fail-closed render, no internal refs)
./e2e/mock-servers/run.sh check

# Run the live pytest verification suite inside an ephemeral container
./e2e/mock-servers/run.sh test

# Inspect status, active namespaces, and connected containers
./e2e/mock-servers/run.sh status

# Tear down container, shared TLS volume, and network
./e2e/mock-servers/run.sh down
```

## Attaching a RootCoz Compose Stack

Multiple RootCoz instances or test runners share the single `rootcoz-mock-servers`
container by choosing a distinct `MOCK_SERVERS_RUN_ID` matching `^e2e-[a-z0-9-]+$`:

```bash
MOCK_SERVERS_RUN_ID=e2e-my-run docker compose \
  -f docker-compose.yaml \
  -f e2e/mock-servers/docker-compose.overlay.yaml up -d
```

Each run's wire credential (`JENKINS_PASSWORD`, Jira token, Report Portal token,
Datadog API key, Greenwave Bearer/Basic/OIDC secret, or `?ns=` on authless Prow/GCS)
acts as its namespace key. Faults, created waivers, write caps, and request logs are
strictly isolated per namespace.

## Trust Boundary & Clean Working Tree

- Only `127.0.0.1:18085` is published on the host (plain HTTP OIDC/SSO issuer
  `http://localhost:18085/oidc` for local browser logins); all other traffic stays on
  `rootcoz-mock-servers-net` (`https://rootcoz-mock-servers:9911`, mTLS `:9912` with
  `ssl.CERT_REQUIRED`, `Host:`-routed `:443`, and MIT Kerberos KDC `EXAMPLE.TEST` `:88`).
- Crypto and Kerberos material is generated inside `rootcoz-mock-servers` on startup by
  `entrypoint.sh` via `tls/build-tls.sh` and `krb5/init-kdc.sh`:
  - Container-private (`0600`, never shared): `/run/mock-servers-tls/key.pem`,
    `/run/mock-servers-tls/http.keytab`, and `/run/mock-servers-tls/oidc-signing.pem`.
  - Shared read-only volume (`rootcoz-mock-servers-tls` -> `/share/tls/`): `cert.pem`,
    `ca-bundle.crt`, `mtls/client-{cert,key}.pem`, and `krb5/{krb5.conf,client.keytab}`.
- Jenkins `testReport.json` files are derived from `junit.xml` during `docker build`
  (`derive-testreport.py`) and never written to the host tree.
- `docker-compose.yaml` defaults every `MOCK_SERVERS_ALIAS_*` variable to an inert
  `mock-servers-off-*` placeholder so bypassing `run.sh` never shadows real external hosts.

## Control Plane (`https://rootcoz-mock-servers:9911/__meta/*`)

| Endpoint | Purpose |
|---|---|
| `GET /__meta/health` | Liveness, mount count, active namespace count |
| `GET /__meta/routes` | Live route table derived from FastAPI routers |
| `POST /__meta/reset[?ns=<ns>]` | Create or reset a run namespace (clears SMTP emails mentioning `<ns>`, or all SMTP emails when `ns` is omitted) |
| `POST /__meta/fail?ns=<ns>&route=<key>&mode=<status>` | Inject HTTP status, delay, redirect, `remaining` count, or response `sequence` |
| `GET /__meta/requests?ns=<ns>` | Recorded routes (credential headers hashed to `sha256:...`) and non-credential payloads |
| `GET /__meta/emails[?ns=<ns>]` | Emails received by the built-in asyncio SMTP sink on `:1025` (optionally filtered by `ns`) |

## Intentional Exemption: Web Push (`src/rootcoz/notifications.py`)

Web Push delivery (`src/rootcoz/notifications.py`, lines 170–200) is the one external
protocol intentionally **not** mocked here. `_PublicHTTPSConnection` validates DNS
resolution at connect time and refuses every non-public IP address as an SSRF defense, so
it blocks private container-network mock hosts by construction. Keep Web Push covered by
unit tests and never weaken `_PublicHTTPSConnection` to reach a local mock.
