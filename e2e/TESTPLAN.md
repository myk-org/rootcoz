# RootCoz E2E Stack Test Plan (`e2e/`)

> **MANDATORY CONTRACT**
>
> 1. Whenever **any** file under `e2e/` is modified, **every section (`T1`–`T6`) in this plan MUST pass** before merging.
> 2. Whenever a new external integration, mock mount, endpoint, auth mode, or protocol is added to RootCoz or `e2e/mock-servers/`, **add its test case row here and in `e2e/mock-servers/tests/test_clients_live.py` in the same PR**.
> 3. Keep every file under `e2e/` 100% generic (zero internal, corporate, or personal references). Never echo `E2E_ADMIN_KEY`, `E2E_ENCRYPTION_KEY`, or generated user API keys.

---

## T1 — Static & Hygiene Gates

Command:

```bash
./e2e/run.sh check
```

| ID | Check | Command / Script | Pass Criteria |
|---|---|---|---|
| **T1.1** | `trust-boundary` | `e2e/mock-servers/checks/trust_boundary.py` | `0` generated TLS files on host under `e2e/mock-servers/tls/`; no `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE`/`NODE_EXTRA_CA_CERTS` in invoking shell; inside `rootcoz-mock-servers`, `/run/mock-servers-tls/{key.pem,http.keytab,oidc-signing.pem}` are mode `0600` and absent from `/share/tls/`, and shared client keys (`/share/tls/mtls/client-key.pem`, `/share/tls/krb5/client.keytab`) are mode `0640`; none of the private server files (nor `control.token`) exist under `/etc/rootcoz-mock-servers/` in the running RootCoz container. `./e2e/run.sh check` enforces `--require-live`. |
| **T1.2** | `vendor-hosts` | `e2e/mock-servers/checks/vendor_hosts.py` | `annotations.yaml` declares exactly `18` mounts and `6` inert alias defaults; no alias default equals a vendor host; zero non-comment wiring lines reference bare `github.com`. |
| **T1.3** | `alias-off-render` | `e2e/mock-servers/checks/alias_off_render.py` | Rendering `e2e/mock-servers/docker-compose.yaml` with all `MOCK_SERVERS_ALIAS_*` unset produces all `6` inert `mock-servers-off-*` aliases and `0` vendor hosts. |
| **T1.4** | `no-internal-refs` | `e2e/mock-servers/checks/no_internal_refs.py` | `0` forbidden pattern hits across every file under `e2e/` (including `e2e/TESTPLAN.md`, fixtures, checks, compose, skills, and scripts). |

---

## T2 — Lifecycle, Reuse & Zero-Leftover Teardown

| ID | Step | Exact Command | Pass Criteria |
|---|---|---|---|
| **T2.1** | Baseline clean tree | `git status --short > /tmp/e2e-status-before` | Baseline working tree snapshot recorded before boot. |
| **T2.2** | First boot | `./e2e/run.sh up --detach` | Starts single shared `rootcoz-mock-servers` + isolated `rootcoz-e2e-<worktree>-<hash>` + `sso-loopback-bridge`; RootCoz runs as dynamic `$(id -u):0` with named `/data` volume (`e2e-data`), read-only `../src` bind mount, image-baked frontend on `:8000`, loopback-only host ports (`127.0.0.1`), and `${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/<container>.env` created with mode `0600` (secrets never printed). |
| **T2.3** | Idempotent reuse | `id1=$(docker inspect -f '{{.Id}}' rootcoz-mock-servers) && ./e2e/run.sh up --detach && id2=$(docker inspect -f '{{.Id}}' rootcoz-mock-servers) && test "$id1" = "$id2"` | Re-running `up --detach` reuses the exact same `rootcoz-mock-servers` container ID without recreating it. |
| **T2.4** | Worktree-only teardown | `./e2e/run.sh down` | Removes `rootcoz-e2e-<worktree>-<hash>`, `sso-loopback-bridge`, its named volumes, and its state file in `${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/`; leaves shared `rootcoz-mock-servers` running (`docker inspect -f '{{.State.Running}}' rootcoz-mock-servers` = `true`). |
| **T2.5** | Full zero-leftover teardown | `./e2e/run.sh down --all` | Leaves `0` E2E containers (`rootcoz-mock-servers`, `rootcoz-e2e-*`, `sso-loopback-bridge`), `0` E2E volumes (`rootcoz-mock-servers-tls`, `*_e2e-data`), `0` `rootcoz-mock-servers-net` networks, `0` files in `${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/`, and byte-identical `git status --short` (`diff -u /tmp/e2e-status-before <(git status --short)` exits `0`). |

---

## T3 — Fail-Closed Default vs `--with-github`

| ID | Mode | Exact Commands | Pass Criteria |
|---|---|---|---|
| **T3.1** | Default (fail-closed) | `./e2e/run.sh up --detach && ./e2e/run.sh test` | `api.github.com` is **not** aliased to `rootcoz-mock-servers`; Layer 1 skips only `test_github_opt_in_mount` (`17 passed, 1 skipped, 0 failed`) and Layer 2 passes all full-stack tests (`8 passed, 0 failed`, skipping only the GitHub sub-checks). |
| **T3.2** | Opt-in `--with-github` | `./e2e/run.sh up --detach --with-github && ./e2e/run.sh test` | `api.github.com` resolves to `rootcoz-mock-servers`; Layer 1 passes all `18/18` mounts (`18 passed, 0 skipped, 0 failed`) and Layer 2 passes all full-stack tests including GitHub probe & `/api/releases/latest` (`8 passed, 0 skipped, 0 failed`). |

---

## T4 — Layer 1: All 18 Mock Mounts & Protocols

Command (after `./e2e/run.sh up --detach --with-github`):

```bash
./e2e/run.sh test               # runs BOTH Layer 1 (T4) and Layer 2 (T5)
./e2e/run.sh test --mock-only   # Layer 1 only
```

Runs `e2e/mock-servers/tests/test_clients_live.py` inside an ephemeral container on `rootcoz-mock-servers-net` with `rootcoz-mock-servers-tls` mounted read-only (no `verify=False`). Pass criterion: **18 passed, 0 skipped, 0 failed** (control-plane health/routes/guards + all 18 mounts + concurrent isolation).

| ID | Mount | Routing / Listener | Endpoints & Behaviors Asserted |
|---|---|---|---|
| **T4.1** | `jenkins` | `path_prefix` `/jenkins` (`:9911`) | Failed `#5`, passing `#9`, console-only `#12` (`testReport` `404`), gating `#11` (`build-info.json`, `run-info.json`), pipeline `#7` + child `#3`; `/whoAmI/api/json` (`anonymous: false`), `/crumbIssuer/api/json`; wrong credential `401`; injected fault `500`. |
| **T4.2** | `prow` | `path_prefix` `/prow` (`:9911`) | `GET /prow/api/jobs` returns Deck job list; namespace recording (`?ns=`) and fault injection. |
| **T4.3** | `gcs` | `host` `storage.googleapis.com` (`:443`) | Paginated listing (`GET /storage/v1/b/{bucket}/o`), pointer `.txt`, `prowjob.json`, `finished.json`, `build-log.txt`, `junit_01.xml`, `build-info.txt`; missing object `404`; injected fault `503`. |
| **T4.4** | `jira-basic-pat` | `path_prefix` `/jira` (`:9911`) | `/myself`, `/project`, `/project/search`, `/project/{key}/securitylevel`, JQL v2 (`/rest/api/2/search`) & v3 (`/rest/api/3/search/jql`), create issue `201` (`DEMO-9001+`), attachment missing XSRF header `403` & multipart with `X-Atlassian-Token: no-check` `200`, bad auth `401`. |
| **T4.5** | `jira-gateway` | `host` `api.atlassian.com` (`:443`) | Scoped `/ex/jira/{cloud_id}/...` with `ATST-` & `ATOA-` tokens, `/_edge/tenant_info`, and `/project/{key}/securitylevel`. |
| **T4.6** | `jira-token-mint` | `host` `auth.atlassian.com` (`:443`) | `POST /oauth/token` (`client_credentials`) mints namespace access token; invalid secret returns `401`. |
| **T4.7** | `reportportal` | `path_prefix` `/reportportal` (`:9911`) | `GET /api/v1/project/{project}`, `/settings`, `/launch`, `/item` (filtering by `filter.eq.launchId`, `filter.eq.status`, `filter.eq.type`), batch `PUT /api/v1/{project}/item`; bad auth `401`; injected fault `500`. |
| **T4.8** | `datadog-series` | `host` `api.datadoghq.eu` (`:443`) | `GET /api/v1/validate` (`valid: true`), `POST /api/v2/series` `202` + payload recorded; bad key `403`; injected fault `429`. |
| **T4.9** | `datadog-events` | `host` `event-management-intake.datadoghq.eu` (`:443`) | `POST /api/v2/events` `202` + payload recorded; injected fault `429`. |
| **T4.10** | `github` | `host` `api.github.com` (`:443`, `--with-github`) | `/user`, `/user/emails`, `/search/issues` + `X-RateLimit-*` headers (and rate-limit exhaustion fault), `/pulls/{n}` JSON & `Accept: application/vnd.github.v3.diff`, `/contents/.rootcoz/ROOTCOZ_ISSUE_PROMPT.md`, `/repos/myk-org/rootcoz/releases` + `/latest`, create issue `201`, bad token `403`, injected fault `500`. |
| **T4.11** | `github-oauth` | `path_prefix` `/github-oauth` (`:9911`, `:18085`) | `GET/POST /github-oauth/login/oauth/authorize` + `POST /github-oauth/login/oauth/access_token` code exchange yielding Bearer token accepted by `api.github.com` `/user` and `/user/emails`. |
| **T4.12** | `sidecar-fault` | `path_prefix` `/sidecar-fault` (`:9911`) | `/health` (+ fault), `/models`, `/models/refresh`, `/models/{provider}/status`, `/providers`, `/models/for-api-key`, `/sessions` CRUD, `GET /sessions/{id}/events` SSE streaming (`session`, `turn_start`, `text_delta`, `turn_end`) correlated by `turnId`, `POST /prompt` (+ fault/sequence), `POST /abort`, `GET/POST /transcripts/recording`, `POST /transcripts/recording/reset`. |
| **T4.13** | `greenwave` | `path_prefix` `/greenwave` (`:9911`, mTLS `:9912`, KDC `:88`) | `/about`, `/config`, `/waivers/` CRUD; Bearer, Basic, OIDC `client_credentials`, RFC 8693 `token-exchange`, authless `?ns=`; **real mTLS `:9912` (`CERT_REQUIRED`)** (rejected without client cert, `200` with `mtls/client-{cert,key}.pem`); **real MIT Kerberos KDC `EXAMPLE.TEST` `:88` + SPNEGO Negotiate** (including malformed-hostname rejection); `401` and injected `502`; API errors answer in WaiverDB's own `{"message": "<reason>"}` shape, including an injected `403` with a custom reason. |
| **T4.14** | `oidc` | `path_prefix` `/oidc` (plain HTTP `127.0.0.1:18085/oidc`, `:9911`) | Discovery (`/.well-known/openid-configuration`), RS256 JWKS (`/jwks.json`), `/authorize` PKCE S256 + `nonce` (`alice`/`bob`/`unverified`), `/token` RS256 signed JWT `id_token` + `refresh_token` + RFC 8693 `token-exchange`, `/logout` including non-localhost `http(s)` `post_logout_redirect_uri`. |
| **T4.15** | `openshift` | bare-origin `prefix: ""` (`127.0.0.1:18085`, `:9911`) | `GET /.well-known/oauth-authorization-server` (bare-origin `issuer`), `GET/POST /oauth/authorize` (form action `/oauth/authorize`, optional PKCE S256), `POST /oauth/token` (coexisting with `Host: auth.atlassian.com` token mint), `GET /apis/user.openshift.io/v1/users/~`, `GET /apis/user.openshift.io/v1/identities/{name}`. |
| **T4.16** | `git` | `path_prefix` `/git` (`:9911`) | Smart-HTTP `git-http-backend`: public `/git/demo-repo.git` containing `.rootcoz/{settings.json,ROOTCOZ_PROMPT.md,ROOTCOZ_HISTORY_PROMPT.md}`, private `/git/private-demo-repo.git` (`401` unauthenticated, `200` with namespace Basic/Bearer token), partial shallow clone `--filter=blob:none --depth 1`. |
| **T4.17** | `slack` & SMTP | `path_prefix` `/slack` (`:9911`) + TCP `:1025` | `POST /slack/webhook/{ns}` (`200 ok`, empty body `400`, payload recorded, fault `500`); `smtplib.SMTP` on `:1025` → `GET /__meta/emails?ns=<ns>` boundary-matched scoped lookup (prefix-collision isolated); `POST /__meta/reset?ns=<ns>` clears only matching emails; unscoped `GET /__meta/emails` and `POST /__meta/reset` return `400`. |
| **T4.18** | `gitlab` | `path_prefix` `/gitlab` (`:9911`) | `GET /gitlab/api/v4/user` (`200` synthetic user `mock-gitlab-user`) and `GET`/`POST /gitlab/api/v4/projects/:id/issues` (URL-encoded single-level and nested project paths, seeded + namespace-scoped created issues with monotonically increasing `iid` & `web_url`, `search` and `per_page` filtering, hashed `PRIVATE-TOKEN` recorded in `/__meta/requests`); missing or invalid `PRIVATE-TOKEN` returns `401` `{"message": "401 Unauthorized"}`; injected fault (`gitlab`) returns `500` across all routes and clears back to `200`/`201`. |

---

## T5 — Layer 2: Real Full-Stack RootCoz Verification

Automated by `e2e/tests/test_rootcoz_fullstack.py` and executed via `./e2e/run.sh test` (or `./e2e/run.sh test --fullstack-only`) against the live `rootcoz-e2e-<worktree>-<hash>` container booted with `./e2e/run.sh up --detach --with-github`. Connection details are loaded automatically (parsed as data, never `source`d) from `${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/rootcoz-e2e-<worktree>-<hash>.env` (never echo `E2E_ADMIN_KEY` or generated user API keys). Pass criterion: **9 passed, 0 skipped, 0 failed**.

| ID | Area | Action | Pass Criteria |
|---|---|---|---|
| **T5.1** | Dynamic throwaway users & RBAC | Using `E2E_ADMIN_KEY` solely for provisioning, create a throwaway `admin` and `viewer` via `POST /api/admin/users/create`; authenticate as each user (never reuse `E2E_ADMIN_KEY` for app assertions); delete both in `finally`. | Admin user succeeds on admin routes; viewer user receives `403` on admin endpoints (`GET /api/admin/users`, `PUT /api/admin/settings`, `POST /api/admin/users/create`, `POST /submit`). |
| **T5.2** | Admin connection probes | Configure mock-server settings via `PUT /api/admin/settings` and invoke all `POST /api/admin/settings/test/*` probes (Jenkins, Report Portal, Prow, Jira, Datadog, and GitHub when `--with-github` is active). | Every probe returns HTTP `200` with `{"ok": true, ...}` and records matching traffic in `GET /__meta/requests?ns=$MOCK_SERVERS_RUN_ID`. |
| **T5.3** | Jira security levels & releases | Save Jira Basic user credentials via `PUT /api/user/tokens`, call `POST /api/jira-security-levels` for project `DEMO`, and (with `--with-github`) call `GET /api/releases/latest`. | Security levels returns `200` with synthetic `Internal` & `Confidential` levels from mock Jira; `/api/releases/latest` returns `200` (`version == "0.1.0-e2e"`) from mock `api.github.com` (`myk-org/rootcoz`). |
| **T5.4** | Jenkins failed + pipeline/child ingest | Submit `demo-app-e2e-failed` `#5` and `demo-app-pipeline` `#7` (discovering child `demo-app-child` `#3`) via `POST /submit` against mock Jenkins. | Failed test report (`3` failed, `2` passed, `5` entries, `e2e` label) and child build (`demo-app-child` `#3`: `2` failed, `2` passed) ingest cleanly. |
| **T5.5** | Real RootCoz OpenShift & OIDC SSO flows | Configure `sso_openshift_issuer=http://localhost:18085` + `sso_openshift_api_url=http://localhost:18085` and the dynamically discovered OIDC provider `sso_*_issuer=http://localhost:18085/oidc` (from `GET /api/admin/settings`) via `PUT /api/admin/settings`; walk `GET /api/auth/sso/providers` → `GET /api/auth/sso/{provider}/login` → mock `/authorize?...&user=alice` → callback `303 /login#sso_ticket=...` → `POST /api/auth/sso/ticket` for both `openshift` and the OIDC provider. | Both providers appear in `/api/auth/sso/providers` (`browser_login: true`); both callbacks redirect to `/login#sso_ticket=...`; `POST /api/auth/sso/ticket` returns `200` with the matching `provider` and `suggested_username="alice"`. |
| **T5.6** | In-container `git clone` | Inside `rootcoz-e2e-<worktree>`, clone `https://rootcoz-mock-servers:9911/git/demo-repo.git` and authenticated `private-demo-repo.git` using container CA trust (`SSL_CERT_FILE`). | Both clones succeed with `.rootcoz/settings.json` present; unauthenticated clone of `private-demo-repo.git` fails with `401`. |
| **T5.7** | Alerting sinks (Slack + SMTP) | Trigger RootCoz `send_slack_alert()` against `https://rootcoz-mock-servers:9911/slack/webhook/$MOCK_SERVERS_RUN_ID` and send an SMTP alert to `rootcoz-mock-servers:1025`. | Slack payload appears in `GET /__meta/requests?ns=$MOCK_SERVERS_RUN_ID`; email appears in `GET /__meta/emails?ns=$MOCK_SERVERS_RUN_ID` and is removed by `POST /__meta/reset?ns=$MOCK_SERVERS_RUN_ID`. |
| **T5.8** | GitLab end-to-end flows | Configure `/gitlab` in Server Settings; verify deployment `gitlab_token` instance binding (refuses probe with zero outbound calls after URL-only change) and secret-inclusive settings export/import preservation of that binding; verify personal PAT `expected_gitlab_url` pre-probe and `409` guards, multi-field save preservation, and PAT instance-mismatch refusal; file a GitLab issue with a percent-encoded repo URL (`demo-group/demo%2Drepo`) and check `/api/reports/issues-created`; verify deployment-token refusal on issue creation; propose and file a GitLab chat issue containing a standalone `glpat-` token. | All probes/refusals emit zero mismatched outbound requests in `/__meta/requests`; secret-inclusive export/import preserves the deployment `gitlab_token` binding (mismatched probe still refuses with zero outbound requests until `gitlab_url` is restored); `409` prevents mismatched save; percent-encoded repo normalizes to `demo-group/demo-repo` (`201`, `gitlab_total >= 1`); deployment token is refused (`400`); chat propose+create returns `201` with `[REDACTED_GITLAB_TOKEN]`. |

---

## T6 — Concurrent Multi-Container Namespace & Fault Isolation

Covered by `test_multi_client_namespace_isolation` and `test_alerting_slack_webhook_and_smtp_sink` in `e2e/mock-servers/tests/test_clients_live.py` (run via `./e2e/run.sh test`).

| ID | Scenario | Pass Criteria |
|---|---|---|
| **T6.1** | Fault isolation across namespaces | Two concurrent clients (`ns_a`, `ns_b`) share one `rootcoz-mock-servers` container; arming a `500` fault on `ns_a` causes `ns_a` to receive `500` while `ns_b` simultaneously receives `200` with zero request-log or waiver-state leakage. |
| **T6.2** | SMTP email scoping across namespaces | Sending emails tagged with `ns_a` and `ns_b` to `:1025`: `GET /__meta/emails?ns=<ns_a>` returns only `ns_a`'s email, and `POST /__meta/reset?ns=<ns_a>` removes only `ns_a`'s email while leaving `ns_b`'s email intact. |

---

## Documented Architectural Exemption

- **Web Push (`src/rootcoz/notifications.py`, lines 170–200):** `_PublicHTTPSConnection` resolves DNS at connect time and refuses every private/non-public IP address as an SSRF guard. Because container-network mock servers bind private IPs, Web Push is intentionally unmocked in `e2e/mock-servers/` and remains verified via unit tests. Never weaken `_PublicHTTPSConnection` to reach a local mock.
