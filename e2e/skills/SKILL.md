---
name: e2e-tests
description: Run real end-to-end verification against a running RootCoz container (API, CLI, and real browser UI) using the shared e2e/mock-servers container for external integrations, dynamically created throwaway test users, and zero-cost AI models.
---

# RootCoz End-to-End Verification

Real end-to-end verification tests the **running product** — HTTP API, `rootcoz` CLI, and React UI in a real headless browser — never mocks, `jsdom`, or unit tests alone.

## Core Rules

1. **Real product across all three surfaces (API, CLI, UI):**
   Every user-visible behavior touched by a change must be verified on all three surfaces unless a surface genuinely does not exist for that change (state any exemption explicitly):
   - **API:** exact method + URL, request body/params, HTTP status, and response payload assertions.
   - **CLI:** exact `rootcoz …` command, stdout/stderr, and exit code (including non-zero refusal exit codes).
   - **UI:** real headless browser (Chromium/Playwright) driving the real app at `1280×800` and `1440×900` in both **dark** and **light** themes — assert `scrollWidth <= innerWidth`, zero console/page/genuine network errors (ignore expected SSE `net::ERR_ABORTED`), and visually inspect captured PNG screenshots.
   - **Refusal and negative paths are mandatory** on every surface (`401`/`403`/`409`/`422`, upstream error handling, RBAC visibility).

2. **Use `e2e/mock-servers/` (`rootcoz-mock-servers`) for all external integrations — zero real external writes:**
   Never write to real Jenkins, Jira, Report Portal, Datadog, Prow/GCS, Greenwave/WaiverDB, or external repositories during E2E runs.
   - Bring up everything with one command — an isolated `rootcoz-e2e-<worktree>-<hash>` container plus the shared `rootcoz-mock-servers` container — both idempotent, zero host leftovers:
     ```bash
     ./e2e/run.sh up --detach
     ```
     It writes the ephemeral `E2E_ADMIN_KEY` and the loopback-only host ports to `${XDG_RUNTIME_DIR:-$HOME/.cache}/rootcoz-e2e/rootcoz-e2e-<worktree>-<hash>.env` (mode 600, outside the repo). Never echo that key: read it from the state file in your test script instead.
   - Or drive the single shared mock-servers container on its own (the RootCoz container then attaches through `e2e/mock-servers/docker-compose.overlay.yaml`):
     ```bash
     ./e2e/mock-servers/run.sh up
     ```
   - The overlay mounts `rootcoz-mock-servers-tls:/etc/rootcoz-mock-servers:ro` containing public `cert.pem`, `ca-bundle.crt`, `mtls/client-{cert,key}.pem` (for real mTLS on `:9912`), and `krb5/{krb5.conf,client.keytab}` (for real MIT Kerberos `EXAMPLE.TEST` SPNEGO on `/greenwave/kerberos`); server `key.pem`, `http.keytab`, and `oidc-signing.pem` stay private (`0600`) inside `rootcoz-mock-servers`.
   - Built-in RS256 OIDC/SSO IdP is served at `http://localhost:18085/oidc` (bridged into the RootCoz container via `sso-loopback-bridge` in `e2e/docker-compose.yaml`) with synthetic users `alice`, `bob`, and `unverified`. Jenkins pipeline + child-job discovery is available via `demo-app-pipeline` `#7` -> `demo-app-child` `#3`.
   - Multiple RootCoz containers can share the single `rootcoz-mock-servers` container simultaneously with per-run namespace isolation (`MOCK_SERVERS_RUN_ID=e2e-<run-id>`).
   - **No silent skips:** if a feature adds a new external integration or endpoint not yet served by `e2e/mock-servers/`, extend `e2e/mock-servers/` first (route, generic fixture, `annotations.yaml`, `tests/test_clients_live.py`, `e2e/TESTPLAN.md`, `./e2e/run.sh check`) and run the E2E row against it. Any edit under `e2e/` must pass `./e2e/run.sh test` (which runs both Layer 1 mock-server verification and Layer 2 full-stack RootCoz verification in `e2e/tests/test_rootcoz_fullstack.py`; use `--mock-only` or `--fullstack-only` to target one layer) and every section of `e2e/TESTPLAN.md` before merging.
   - Clean up when finished: `./e2e/run.sh down` removes only this worktree's container and its named `/data` volume, `./e2e/run.sh down --all` also stops the shared `rootcoz-mock-servers`. Both leave zero untracked files in the repo.

3. **Create throwaway test users dynamically per run — NEVER hardcode API keys:**
   Use the local instance's bootstrap `ADMIN_KEY` (read from your runtime env, never logged or printed) **only** to provision the exact throwaway user accounts the test plan needs via `POST /api/admin/users/create` (for example `admin`, `operator`, `reviewer`, `viewer`, and any `can_view_reports` / `can_use_server_providers` flags under test).
   - Authenticate every test row as a real user (`POST /api/auth/login` or CLI) using the **least privileged role** the row requires — never prove user behavior or RBAC gates with the bootstrap `ADMIN_KEY`.
   - Keep returned API keys strictly in memory during the run (never write them to files, logs, docs, PRs, or screenshots) and delete every throwaway user in a `finally` block when the run finishes.

4. **Free / zero-cost AI models only:**
   Any AI call (analysis, chat, peer debate) must use a zero-cost model configured on the server (`GET /api/ai-models` / `GET /api/admin/free-models`). Confirm in container logs that zero paid AI calls occurred. Do not fake normal AI inference — use the `sidecar-fault` mount only for testing AI error/fault-handling paths.

5. **Clean up test data:**
   Delete temporary jobs, throwaway users, and reset any temporary server settings or injected mock-server faults (`POST /__meta/reset?ns=<run>`) in a `finally` block.

## Procedure

1. **Confirm runtime health:**
   - Verify RootCoz `GET /health` and `GET /api/health` return `200`, and `rootcoz-mock-servers` `GET https://rootcoz-mock-servers:9911/__meta/health` returns `200` (from inside the RootCoz container using `--cacert /etc/rootcoz-mock-servers/ca-bundle.crt`).
   - `./e2e/run.sh up --detach` already printed the UI/API/sidecar URLs, the container name, and `MOCK_SERVERS_RUN_ID`; `./e2e/run.sh status` reprints them.
   - Reset your run's namespace: `POST https://rootcoz-mock-servers:9911/__meta/reset?ns=$MOCK_SERVERS_RUN_ID`.
2. **Write a falsifiable E2E plan before running:**
   - Read the diff (`git diff origin/main...HEAD`) and list every changed user-visible surface.
   - Write concrete rows (`ID | Surface | Claim | Action | Expected Result | Verdict`) covering positive, negative/refusal, persistence (reload/re-fetch), and fault-injection cases.
3. **Provision throwaway users** for the exact roles/flags required by the plan via `POST /api/admin/users/create`.
4. **Execute every row** top to bottom against the live container (API, CLI, and real headless browser).
5. **Verify mock-server traffic:** inspect `GET https://rootcoz-mock-servers:9911/__meta/requests?ns=$MOCK_SERVERS_RUN_ID` to confirm the expected external endpoints and payloads were actually hit (not short-circuited).
6. **Clean up** throwaway users, temporary jobs, settings overrides, and injected faults in `finally`.
7. **Report concrete evidence** per row (`pass` / `fail`): exact HTTP method/URL/status/body snippet (credentials redacted as `***`), CLI command/exit code/output, screenshot paths inspected, console/network error counts, and mock-server request confirmation.

## Checklist When Adding a New Mock Server Mount

Before relying on a new mount in `e2e/mock-servers/`:
1. Answers the real client's exact paths, methods, headers, and auth contract (wrong credential → `401`/`403`).
2. Reachable via `https://rootcoz-mock-servers:9911/<prefix>` or a fail-closed `MOCK_SERVERS_ALIAS_*` host alias in `docker-compose.yaml`.
3. Validates TLS through `/etc/rootcoz-mock-servers/ca-bundle.crt` (no `--insecure` / `verify=False`).
4. Records requests (`/__meta/requests?ns=<run>`) and supports on-demand fault injection (`/__meta/fail`).
5. Uses 100% generic fixtures (zero internal hostnames, corporate names, or secrets).
6. Add its test case row to `e2e/TESTPLAN.md` and pass `./e2e/mock-servers/run.sh check` (all 4 static checks), `./e2e/mock-servers/run.sh test`, and every section of `e2e/TESTPLAN.md`.
