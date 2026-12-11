# Configure Jenkins and build artifacts

Connecting Jenkins gives RootCoz more than a JUnit XML upload can. A connected Jenkins lets RootCoz read build metadata, console output, JUnit test reports, failed child jobs, and archived build artifacts such as logs, cluster dumps, and screenshots. Everything lands in a `build-artifacts/` directory inside the analysis workspace, so the AI inspects real failure evidence instead of stack traces alone. This page covers the service account, the least-privilege permission set, every Jenkins-related setting, artifact handling and limits, an end-to-end example, and troubleshooting.

## Prerequisites
- A running RootCoz server. See [Quickstart](quickstart.html) or [Deploying RootCoz](deploy-rootcoz.html).
- Jenkins admin access, to create a service account and inspect the authorization matrix.
- A job name and build number you want to analyze. See [Submitting Analyses](submit-analyses.html).

## Step-by-Step

1. **Create a dedicated Jenkins service account and API token.**

   Do not point RootCoz at a personal user account. Create or select a dedicated read-only service account, for example `rootcoz-reader`. A personal account ties CI access to one person's employment and one person's 2FA device; a service account you can audit and revoke on its own.

   Generate the API token:

   1. Sign in to Jenkins as the service account.
   2. Open **User -> Security -> API Token -> Add new Token**.
   3. Name it, for example `rootcoz`, and click **Generate**.
   4. Copy the token. Jenkins shows it only once.

   Store the API token in `JENKINS_PASSWORD`, not the account password. API tokens work when Jenkins uses SSO, LDAP, or 2FA, and you can revoke one token without touching the account. RootCoz's **Test Connection** check calls `GET /whoAmI/api/json` and requires a response where `anonymous` is `false`, which the API token satisfies.

2. **Grant the minimum Jenkins permissions.**

   RootCoz only reads. Two permissions cover everything it calls:

   | Permission | What RootCoz uses it for |
   | --- | --- |
   | `Overall / Read` | Reach Jenkins, verify identity via `GET /whoAmI/api/json`, and traverse to jobs. |
   | `Job / Read` | Read build metadata (`GET /job/<path>/<build>/api/json`), console output (`GET /job/<path>/<build>/consoleText`), JUnit test reports (`GET /job/<path>/<build>/testReport/api/json`), and archived artifacts (`GET <build_url>/artifact/<relativePath>`). In Jenkins, `Job / Read` already implies `Job / Discover`. |

   Do not grant any of these. RootCoz never triggers, cancels, or modifies Jenkins jobs and never reads live workspaces:

   - `Overall / Administer`
   - `Job / Build`, `Job / Cancel`, `Job / Configure`, `Job / Create`, `Job / Delete`, `Job / Workspace`
   - `Credentials / View` and every other `Credentials / *`
   - `Agent / *`
   - `Run / Update`, `Run / Delete`

3. **Get job names and folders right.**

   The job name is the slash-separated path without the `/job/` prefixes, for example `folder/my-job`, `org/team/my-job`, or `team-folder/my-multibranch/main`. RootCoz splits the path on `/` and builds `/job/<seg1>/job/<seg2>/<build_number>/`.

   Branch names containing slashes do not work in this form, because each segment becomes a `/job/` path step. Slash-free branch names such as `main`, `release-4.19`, or `PR-123` work directly.

   You can also paste a Jenkins build URL instead of typing the fields. Quick-fill (`Ctrl+V` / `Cmd+V`, or the `Quick-fill from Job URL` field in `New Analysis`) supports classic Jenkins URLs: standard, nested folders, top-level and folder views, context subpaths such as `/jenkins`, and build subpages such as `/console` or `/testReport`. It does not support Blue Ocean URLs (`/blue/...`), and it rejects percent-encoded slashes inside a single job segment. See [Submitting Analyses](submit-analyses.html).

   With Matrix-based or Role-Based Authorization Strategy, grant `Job / Read` on **every** enclosing folder, either by enabling inheritance or with a regex pattern such as `^my-team/.*`. Also grant `Job / Read` on downstream jobs your pipelines trigger: RootCoz follows `subBuilds` and `triggeredBuilds` and fetches failed child jobs too. A missing folder permission shows up as a 403 or a 404, because Jenkins hides jobs the caller cannot read.

4. **Map Jenkins settings to RootCoz.**

   All Jenkins settings live under **Server Settings -> CI Sources -> Jenkins** in the admin UI, except `get_job_artifacts` which lives under **Server Settings -> Analysis**. The Jenkins section is collapsed by default; expand it to edit the fields, then click **Test Connection** to verify the credentials against `/whoAmI/api/json`.

   | Environment variable | Field | UI location | Default | Per-request |
   | --- | --- | --- | --- | --- |
   | `JENKINS_URL` | `jenkins_url` | CI Sources -> Jenkins | empty | `--jenkins-url` |
   | `JENKINS_USER` | `jenkins_user` | CI Sources -> Jenkins | empty | `--jenkins-user` |
   | `JENKINS_PASSWORD` | `jenkins_password` | CI Sources -> Jenkins | empty | `--jenkins-password` |
   | `JENKINS_SSL_VERIFY` | `jenkins_ssl_verify` | CI Sources -> Jenkins | `true` | `--jenkins-ssl-verify` / `--no-jenkins-ssl-verify` |
   | `JENKINS_TIMEOUT` | `jenkins_timeout` | CI Sources -> Jenkins | `30` seconds per API request | `--jenkins-timeout` |
   | `JENKINS_ARTIFACTS_MAX_SIZE_MB` | `jenkins_artifacts_max_size_mb` | CI Sources -> Jenkins | `500` MB, valid range 1 to 2048 MB per artifact | `--jenkins-artifacts-max-size-mb` (capped at the server limit) |
   | `GET_JOB_ARTIFACTS` | `get_job_artifacts` | Analysis | `true`, shared with Prow | `--get-job-artifacts` / `--no-get-job-artifacts` |
   | `WAIT_FOR_COMPLETION` | `wait_for_completion` | CI Sources -> Jenkins | `true` | `--wait` / `--no-wait` |
   | `POLL_INTERVAL_MINUTES` | `poll_interval_minutes` | CI Sources -> Jenkins | `2` minutes | `--poll-interval` |
   | `MAX_WAIT_MINUTES` | `max_wait_minutes` | CI Sources -> Jenkins | `0` minutes, wait until the build finishes | `--max-wait` |

   `JENKINS_USER` and `JENKINS_PASSWORD` are sensitive fields: RootCoz encrypts them in the database and masks them in API responses. Store the API token in `JENKINS_PASSWORD`.

   Resolution order when the same setting is defined in more than one layer:

   1. The per-request value, from the UI form, a CLI flag, or the API body.
   2. The CLI server profile in `~/.config/rootcoz/config.toml`, which supports `jenkins_url`, `jenkins_user`, `jenkins_password`, `jenkins_ssl_verify`, `jenkins_timeout`, `wait_for_completion`, `poll_interval_minutes`, and `max_wait_minutes`.
   3. The Server Settings database row.
   4. The environment variable.

   One exception: a per-request `jenkins_artifacts_max_size_mb` can lower the limit for that run but never raise it above the server limit.

   **Cross-origin credential rule.** If a per-request `jenkins_url` points to a different origin than the configured server `JENKINS_URL`, where origin means scheme, host, or port, RootCoz strips the server's `JENKINS_USER` and `JENKINS_PASSWORD`. Credentials never leak to another host. Supply the credentials explicitly in the request for cross-origin runs. See [Configuration Reference](configuration-reference.html) for the raw settings and [Managing Users and Server Settings](manage-users-and-server-settings.html) for the UI.

5. **Keep `Fetch build artifacts` enabled.**

   `GET_JOB_ARTIFACTS` defaults to `true`, so artifact fetch works without extra setup once Jenkins itself is configured. The toggle in each surface:

   - **Web UI.** In `New Analysis` -> `Jenkins Job`, open the **Jenkins Artifacts** section. Keep **Fetch build artifacts** toggled on and optionally set **Max Size (MB)**. The same controls appear in the **Re-Analyze** dialog.
   - **Environment variables / Server Settings.** `GET_JOB_ARTIFACTS=true` and `JENKINS_ARTIFACTS_MAX_SIZE_MB=500`.
   - **CLI.** `--get-job-artifacts` / `--no-get-job-artifacts` and `--jenkins-artifacts-max-size-mb <MB>` on `rootcoz analyze` or `rootcoz submit`.
   - **API.** `"get_job_artifacts": true` and `"jenkins_artifacts_max_size_mb": 500` in the `POST /analyze` or `POST /submit` body.

6. **Archive failure diagnostics on the Jenkins side.**

   RootCoz can only download what Jenkins archived. In a Jenkinsfile, call `archiveArtifacts` alongside `junit` in the `post` block so Jenkins populates `build_info.artifacts`. In a freestyle job, use the **Archive the artifacts** post-build step. Without archiving, the build has no artifacts to fetch and the analysis works from console output and test reports only.

7. **Know how artifacts land in `build-artifacts/`.**

   RootCoz streams each listed artifact from `<build_url>/artifact/<relativePath>`, using the build URL Jenkins returns in `build_info["url"]`, with a 60-second HTTP timeout per artifact. Files land in `$TMPDIR/rootcoz/artifacts-<id>/`, and RootCoz links that directory into the analysis workspace and the job chat workspace as `build-artifacts/`.

   | Artifact type | Result |
   | --- | --- |
   | Plain file, for example `logs/app.log` | Kept at its Jenkins relative path: `build-artifacts/logs/app.log` |
   | Plain file, for example `screenshots/failure.png` | `build-artifacts/screenshots/failure.png` |
   | Archive, for example `must-gather.tar.gz` | Extracted into a sibling directory named after the archive without its extension: `build-artifacts/must-gather/` |

   Supported archive formats are `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz`, and `.zip`. Nested archives inside extracted directories are extracted recursively up to **5 levels deep**, and each archive file is deleted after a successful extraction. The AI reads the plain files directly with `read`, `ls`, `find`, and `grep`, and cites evidence as `[build-artifacts/...]: ...`.

   Limits and safety checks:

   - **Single-artifact cap.** `jenkins_artifacts_max_size_mb`, default `500` MB, server ceiling `2048` MB. Larger artifacts are skipped, not truncated.
   - **Cumulative extracted disk budget.** `10 x jenkins_artifacts_max_size_mb` per build, default `5000` MB, across all downloaded files and extracted archives. This is what stops decompression bombs. Once the budget is exhausted, remaining artifacts are skipped.
   - **Unsafe paths.** Leading `/`, `..` traversal, and symlinks escaping the extraction directory are skipped.
   - **Corrupt archives.** An archive that fails both tar and zip extraction is stored as a raw file if it is within budget.
   - **Jenkins Location requirement.** Jenkins returns the build URL from **Manage Jenkins -> System -> Jenkins Location -> Jenkins URL**. That URL must be reachable from RootCoz, or artifact downloads fail even when `JENKINS_URL` works. If Jenkins advertises `localhost` or an internal name there, fix the Jenkins Location before debugging RootCoz.
   - **Storage sizing.** Queued jobs waiting for an analysis slot have already downloaded their artifacts, so budget disk for the queue depth you expect. See [Deploying RootCoz](deploy-rootcoz.html) for ephemeral-storage sizing.

## Complete least-privilege example

This example wires up a nightly E2E job in the `team-ci` folder with artifacts, using only the two permissions RootCoz needs.

1. **Jenkins account.** Create `rootcoz-reader` and grant `Overall / Read` plus `Job / Read` on the folder `team-ci` and its child jobs, with folder inheritance on. Generate an API token for it as described above.

2. **Jenkinsfile.** Archive the failure diagnostics next to the JUnit report:

   ```groovy
   post {
     always {
       junit '**/junit-reports/*.xml'
       archiveArtifacts artifacts: 'logs/**,screenshots/**,diagnostics.tar.gz', allowEmptyArchive: true
     }
   }
   ```

3. **RootCoz configuration.** In `.env`:

   ```dotenv
   JENKINS_URL=https://jenkins.example.com
   JENKINS_USER=rootcoz-reader
   JENKINS_PASSWORD=11a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6f7
   JENKINS_SSL_VERIFY=true
   JENKINS_ARTIFACTS_MAX_SIZE_MB=500
   GET_JOB_ARTIFACTS=true
   ```

   Set the same fields under **Server Settings -> CI Sources -> Jenkins** if you prefer the UI over environment variables, then click **Test Connection**. A successful check proves the token authenticates and is not anonymous.

4. **Submit.** From the CLI:

   ```bash
   rootcoz analyze --source jenkins --job-name team-ci/nightly-e2e --build-number 42 --get-job-artifacts
   ```

   The equivalent API body:

   ```json
   {
     "type": "jenkins",
     "job_name": "team-ci/nightly-e2e",
     "build_number": 42,
     "get_job_artifacts": true
   }
   ```

   See [CLI Command Reference](cli-reference.html) for the full flag list.

## Troubleshooting

- **HTTP 401, `Jenkins authentication failed`, or Test Connection reports `anonymous access`.**
  The token or user name is wrong, or you stored the account password instead of the API token. Generate a fresh API token, store it in `JENKINS_PASSWORD`, and run **Test Connection** again. If the failure happens only on a run with a per-request Jenkins URL pointing at another host, that is the cross-origin rule: the server credentials are stripped for a different origin, so pass the credentials explicitly for that run.

- **HTTP 403 `Access denied to job`, or HTTP 404 on a job you know exists.**
  The account is missing `Job / Read`. A 404 means Jenkins hides the job entirely from callers who cannot read it, so treat it as a permission gap, not a typo. Check every enclosing folder for the permission, and check downstream child jobs: RootCoz follows `subBuilds` and `triggeredBuilds`, so a child job the account cannot read fails the fetch too.

- **Artifacts are missing or skipped.**
  Work down this list in order: the job never archived them (`archiveArtifacts` or **Archive the artifacts** is not configured, so `build_info.artifacts` is empty); `GET_JOB_ARTIFACTS=false` was set for the run; the **Jenkins Location -> Jenkins URL** is unreachable from RootCoz so the download fails even though `JENKINS_URL` works; the artifact is over `jenkins_artifacts_max_size_mb` or over the `10x` cumulative budget, so it was skipped; or a nested archive sat more than 5 levels deep, so its contents stayed packed.

- **`SSLError` or `CERTIFICATE_VERIFY_FAILED`.**
  RootCoz verifies TLS by default and your Jenkins uses a self-signed or private CA certificate. Prefer trusting the CA: point `REQUESTS_CA_BUNDLE` (used by Jenkins API and artifact calls) and `SSL_CERT_FILE` (used by the Jenkins health check) at your CA bundle. `JENKINS_SSL_VERIFY=false` or `--no-jenkins-ssl-verify` disables verification and should be used only on trusted internal networks, because it also opens the connection to interception.

- **HTTP 504 `Jenkins is unreachable or timed out`, or the fetch always times out.**
  `JENKINS_URL` is not reachable from the RootCoz server. Check DNS, firewalls, and proxies, and check that you included the context path if Jenkins serves under one, for example `https://ci.example.com/jenkins`. If Jenkins is reachable but slow, raise `JENKINS_TIMEOUT` above the default 30 seconds. Artifact downloads have a separate 60-second timeout per artifact, so a very slow artifact server can fail a download that the metadata calls survive.

## Related Pages

- [Quickstart](quickstart.html)
- [Deploying RootCoz](deploy-rootcoz.html)
- [Configuration Reference](configuration-reference.html)
- [Submitting Analyses](submit-analyses.html)
- [Managing Users and Server Settings](manage-users-and-server-settings.html)
- [CLI Command Reference](cli-reference.html)
