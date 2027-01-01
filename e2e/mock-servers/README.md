# `rootcoz-mock-servers`

Self-contained HTTPS mock servers for all 18 external integration mounts RootCoz talks to
(plus an in-memory SMTP sink on `:1025`): Jenkins (including pipeline + child-job
fixtures), Prow, GCS, Jira (Basic/PAT, Atlassian OAuth token mint, scoped gateway,
attachments, and project security levels), Report Portal, Datadog (series + events),
GitHub (opt-in REST + `/github-oauth` OAuth2 SSO), GitLab (`/gitlab/api/v4/user` and `/gitlab/api/v4/projects/:id/issues`), OpenShift OAuth SSO (bare-origin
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

# Tear down container, shared TLS volume, and network (refuses if peer stacks are attached unless --force)
./e2e/mock-servers/run.sh down [--force]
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
    `ca-bundle.crt`, `mtls/client-cert.pem` (`0644`), `mtls/client-key.pem` (`0640`, `root:0`),
    `krb5/krb5.conf` (`0644`), and `krb5/client.keytab` (`0640`, `root:0`).
- Jenkins `testReport.json` files are derived from `junit.xml` during `docker build`
  (`derive-testreport.py`) and never written to the host tree.
- `docker-compose.yaml` defaults every `MOCK_SERVERS_ALIAS_*` variable to an inert
  `mock-servers-off-*` placeholder so bypassing `run.sh` never shadows real external hosts.

## Control Plane (`https://rootcoz-mock-servers:9911/__meta/*`)

The control plane is accepted **only** on internal HTTPS port `9911` (requests arriving on
the browser-facing `:18085` HTTP port or other listeners are rejected with HTTP `403`).

| Endpoint | Purpose |
|---|---|
| `GET /__meta/health` | Liveness, mount count, active namespace count |
| `GET /__meta/routes` | Live route table derived from FastAPI routers |
| `POST /__meta/reset?ns=<ns>` | Create or reset a run namespace and clear SMTP emails matching `<ns>` (`ns` required) |
| `DELETE /__meta/ns?ns=<ns>` | Retire a namespace and clear its SMTP emails (`ns` required) |
| `POST /__meta/fail?ns=<ns>&route=<key>&mode=<status>` | Inject HTTP status, delay, redirect, `remaining` count, or response `sequence` |
| `GET /__meta/requests?ns=<ns>` | Recorded routes (bounded ring buffer, credential headers hashed to `sha256:...`) and non-credential payloads |
| `GET /__meta/emails?ns=<ns>` | Emails received by the built-in asyncio SMTP sink on `:1025` matching `<ns>` (`ns` required) |

## Intentional Design Decisions & Exemptions

- **`api.github.com` opt-in (`--with-github`) & outbound network:** By design, default runs
  keep `api.github.com` unaliased (fail-closed, verified by `checks/alias_off_render.py`)
  and keep `rootcoz-mock-servers-net` egress-capable so contributors can optionally run
  with real AI provider keys via `--env-file`. Pass `--with-github` to mock `api.github.com`
  locally.
- **GitHub OAuth SSO (`/github-oauth`):** RootCoz's `GitHubProvider` intentionally hardcodes
  the public GitHub OAuth endpoints (and host-aliasing the bare web domain is disallowed so
  browser/git traffic is never hijacked). The `/github-oauth` mount exercises the OAuth2
  contract directly in Layer 1 tests.
- **Web Push (`src/rootcoz/notifications.py`, lines 170–200):** `_PublicHTTPSConnection`
  validates DNS resolution at connect time and refuses every non-public IP address as an
  SSRF defense, so it blocks private container-network mock hosts by construction. Keep Web
  Push covered by unit tests and never weaken `_PublicHTTPSConnection` to reach a local mock.
