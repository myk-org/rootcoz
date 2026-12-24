# Run End-to-End Tests with Mock Servers

RootCoz ships a 1-command E2E stack (`e2e/run.sh` + `e2e/docker-compose.yaml`), a standalone, zero-leftover mock-servers container under `e2e/mock-servers/`, and a reusable E2E agent skill at `e2e/skills/SKILL.md`. Together they let any contributor run real API, CLI, and browser end-to-end tests against a local RootCoz container without connecting to external CI, issue tracker, or gating services.

## What `rootcoz-mock-servers` Provides

One shared container (`rootcoz-mock-servers`) answers for 18 external integration mounts (plus an in-memory SMTP sink on `:1025`) over one shared Docker network (`rootcoz-mock-servers-net`):

- **Jenkins** (`/jenkins`): passing, failing, console-only, gating, and pipeline + child-job (`demo-app-pipeline` `#7` -> `demo-app-child` `#3`) builds with JUnit XML and derived `testReport.json`
- **Jira** (`/jira`, plus host-routed `api.atlassian.com` and `auth.atlassian.com`): Basic/PAT, OAuth/ATST token mint, JQL search, issue read/create, attachment uploads, and project security levels
- **Report Portal** (`/reportportal`): project info, settings, launches, items (filtering by `launchId`, `status`, and `type`), and batch updates
- **Datadog** (host-routed `api.datadoghq.eu` and `event-management-intake.datadoghq.eu`): validation, series, and events
- **Prow and GCS** (`/prow` and host-routed `storage.googleapis.com`): Deck jobs probe, GCS listing, and presubmit artifacts
- **Greenwave / WaiverDB** (`/greenwave`, mTLS `:9912`, and Kerberos `/greenwave/kerberos`): `/api/v1.0/about`, `/config`, filterable `/waivers/`, single-waiver lookup, waiver creation, real mTLS client-cert enforcement (`:9912`, `mtls/client-{cert,key}.pem`), real MIT Kerberos KDC (`EXAMPLE.TEST` `:88`, `krb5/{krb5.conf,client.keytab}`) with SPNEGO Negotiate verification, and OIDC/SSO token minting
- **RS256 OIDC / SSO IdP** (`/oidc`, plain HTTP on `127.0.0.1:18085/oidc`): discovery, RS256 JWKS, PKCE S256 + nonce authorization (`alice`, `bob`, `unverified`), `authorization_code` / `refresh_token` / RFC 8693 `token-exchange`, and logout; `e2e/docker-compose.yaml` includes `sso-loopback-bridge` so both the host browser and RootCoz reach `http://localhost:18085/oidc`
- **OpenShift OAuth SSO** (bare-origin on `127.0.0.1:18085` and `:9911`): `/.well-known/oauth-authorization-server`, `/oauth/authorize`, `/oauth/token` (with optional PKCE S256), `/apis/user.openshift.io/v1/users/~`, and `/apis/user.openshift.io/v1/identities/{name}`
- **GitHub REST & OAuth SSO** (host-routed `api.github.com`, opt-in via `--with-github`, plus `/github-oauth`): `/user`, `/user/emails`, search with `X-RateLimit-*` headers, issues, fork creation and readiness (including `merge-upstream`), branch and commit creation (Git Data API refs, trees, and commits), pull request listing and creation plus pull request JSON and unified diffs (`Accept: application/vnd.github.v3.diff`), repo contents (including `.rootcoz/ROOTCOZ_PR_PROMPT.md` for the PR/MR prompt flow), releases (including `myk-org/rootcoz` for offline `/api/releases/latest`), and OAuth code exchange
- **GitLab** (`/gitlab`): PAT-authenticated `/api/v4/user`, project lookup, fork listing and creation, branch lookups, raw-file fetches (Repository Files API), commit creation, issue listing with `state`/`search` filtering and issue creation, and merge request listing and creation — the full surface PR/MR creation exercises
- **Offline Git Smart-HTTP** (`/git`): build-time bare repositories (`demo-repo.git` public and `private-demo-repo.git` Basic/Bearer-authenticated) served via `git-http-backend` CGI with `.rootcoz/settings.json`, prompts, and pytest files
- **Alerting Sinks** (`/slack` + TCP SMTP `:1025`): Slack incoming webhook (`/slack/webhook`, `/slack/webhook/{ns}`) and a pure-Python asyncio SMTP server whose received emails are inspected at `GET /__meta/emails?ns=<ns>`
- **Sidecar SSE streaming & fault injector** (`/sidecar-fault`): SSE turn event streaming (`GET /sessions/{id}/events` emitting `session`, `turn_start`, `text_delta`, `turn_end`), session `abort`, `models/refresh`, `models/{provider}/status`, `transcripts/recording` toggle/reset, and on-demand fault injection

**Intentional Exemption — Web Push (`src/rootcoz/notifications.py`):** Web Push delivery (`_PublicHTTPSConnection`, lines 170–200) resolves DNS at connect time and blocks all private/non-public IPs as an SSRF defense. Because private mock-server addresses are refused by construction, Web Push is intentionally unmocked in `e2e/mock-servers/`.

Multiple RootCoz containers (for example a main checkout and several git worktrees) share the single `rootcoz-mock-servers` container concurrently. Each run isolates its state, recorded requests, and fault switches through a per-run namespace (`MOCK_SERVERS_RUN_ID=e2e-<run-id>`).

## Quick Start (1 command)

Bring up the whole stack for the current git worktree:

```bash
./e2e/run.sh up --detach
```

This starts (or reuses) the shared `rootcoz-mock-servers` container and an isolated RootCoz container named after the worktree directory and path hash (`rootcoz-e2e-<worktree>-<hash>`), then resets that run's mock-server namespace and prints the loopback-bound UI/API URL.

No manual preparation is required and nothing is written into your working tree:
- The database lives in the per-project named Docker volume `e2e-data`; `src/` is mounted read-only and the built React UI is served directly from the image on `:8000` (zero writes into the checkout).
- A free host port (bound to `127.0.0.1`), an ephemeral `E2E_ADMIN_KEY`, and a Fernet `ROOTCOZ_ENCRYPTION_KEY` are generated per worktree and stored in `${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/rootcoz-e2e-<worktree>-<hash>.env` (mode 600). The admin key is never printed — read it from that file when a script needs it.
- Demo metadata rules are mounted read-only from `e2e/metadata-rules.yaml`, and Jenkins/Prow/Report Portal point at the mock servers by default (override with `--env-file <file>` or in Server Settings).

Lifecycle and verification:

```bash
./e2e/run.sh status                 # URLs of this container + shared mock-servers status
./e2e/run.sh check                  # the 4 static checks, including this running container
./e2e/run.sh test                   # both Layer 1 (mock-servers) and Layer 2 (full-stack RootCoz) suites
./e2e/run.sh test --mock-only       # Layer 1 only (e2e/mock-servers/tests/test_clients_live.py)
./e2e/run.sh test --fullstack-only  # Layer 2 only (e2e/tests/test_rootcoz_fullstack.py)
./e2e/run.sh up --watch             # stay attached (streams logs) instead of --detach
./e2e/run.sh down                   # remove this worktree's container + its /data volume
./e2e/run.sh down --all             # ... and stop the shared rootcoz-mock-servers too
```

## Quick Start (mock servers only)

The RootCoz container can also attach to the shared mock servers on its own. Start the single shared container (idempotent — reuses an already-running healthy container):

```bash
./e2e/mock-servers/run.sh up
```

The same zero-leftover rules apply:
- Jenkins `testReport.json` files are derived inside the Docker image at build time.
- TLS material is generated inside the container at startup: `key.pem` stays private at `/run/mock-servers-tls/key.pem`, while only public `cert.pem` and `ca-bundle.crt` are published to the named Docker volume `rootcoz-mock-servers-tls`.

Attach any RootCoz Docker Compose stack using the reusable overlay:

```bash
docker compose -f docker-compose.yaml -f e2e/mock-servers/docker-compose.overlay.yaml up -d
```

Check status, run static safety checks, or run the full live client verification suite across all 18 mounts (including mTLS, Kerberos SPNEGO, RS256 OIDC, OpenShift/GitHub OAuth, offline Git smart-HTTP, Sidecar SSE, Slack/SMTP alerting, and pipeline child-job):

```bash
./e2e/mock-servers/run.sh status
./e2e/run.sh check
./e2e/mock-servers/run.sh test
```

See `e2e/TESTPLAN.md` for the full executable verification matrix (`T1`–`T6`) that every change under `e2e/` must pass before merging.

Stop and clean up the container, TLS volume, and network (leaving zero leftover files in the repository):

```bash
./e2e/mock-servers/run.sh down
```

## Using the Built-In E2E Skill (`e2e/skills/SKILL.md`)

The repository includes an E2E verification skill at `e2e/skills/SKILL.md` that encodes the 3-surface test contract (API, CLI, and real browser UI), dynamic throwaway user provisioning via `POST /api/admin/users/create` (no hardcoded API keys), free-model-only rules, and how to use and extend `e2e/mock-servers/`.

To enable it in your AI coding harness, symlink `e2e/skills` into your harness's skills directory from the repository root:

```bash
# Pi (~/.pi/agent/skills/)
mkdir -p ~/.pi/agent/skills
ln -s "$PWD/e2e/skills" ~/.pi/agent/skills/rootcoz-e2e

# Claude Code (~/.claude/skills/)
mkdir -p ~/.claude/skills
ln -s "$PWD/e2e/skills" ~/.claude/skills/rootcoz-e2e

# Cross-agent skills folder (~/.agents/skills/)
mkdir -p ~/.agents/skills
ln -s "$PWD/e2e/skills" ~/.agents/skills/rootcoz-e2e
```

If you maintain private/local workflow extensions in your own gitignored skill file, reference `e2e/skills/SKILL.md` on the first line so your local overlay inherits the shared E2E rules without duplicating them.
