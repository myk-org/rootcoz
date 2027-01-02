# Managing Your Account and Notifications

This page covers everything you control about your own RootCoz identity: registering, the API key you log in with, the personal tracker tokens and AI keys stored against your account, and how you get told when someone mentions you in a comment. Its last section covers the server-wide alert delivery an administrator configures, because that is the other half of "how you get told".

## Prerequisites

- A running RootCoz server. See [Quickstart](quickstart.html) or [Deploying RootCoz](deploy-rootcoz.html) for details.
- For the tracker tokens, a GitHub personal access token with the `repo` scope, or a Jira Cloud API token (plus your Atlassian account email) or a Jira Server/Data Center personal access token. Optionally, a GitLab personal access token with the `api` scope (GitLab's counterpart of GitHub's `repo` scope, so issues are created under your identity) when the server has a GitLab instance configured. Optionally, an Atlassian service-account credential in the service-account field — an ATOA-prefixed OAuth 2.0 client secret (exchanged for short-lived access tokens automatically; the server must have the credential's client ID configured as `atlassian_oauth_client_id`) or an ATST-prefixed scoped token (sent as Bearer directly against the scoped Atlassian gateway, no exchange). Either takes precedence over the regular Jira credentials; both are created by an admin in Atlassian Administration → Directory → Service accounts.
- For browser push notifications, a browser that supports Web Push (Chrome, Edge, Firefox, or Safari on a supported platform) and permission to show notifications.
- For the built-in health monitor (server-wide, admin only), at least one alert channel configured on the server: `SLACK_WEBHOOK_URL`, or `SMTP_HOST` + `ALERT_EMAIL_TO`. See [Configuration Reference](configuration-reference.html).

## Quick Example

1. Open `http://localhost:8000` and click `Register`.
2. Enter a username, click `Register`, then copy the API key from the `Registration Complete` screen.
3. Open `Settings`, paste a `GitHub Token`, and click `Save`.
4. Under `Push Notifications`, click `Enable` to receive browser notifications when you are mentioned.

The registration key is the only credential that signs you in; the tracker token is what lets RootCoz create GitHub or Jira issues under your name.

## Step-by-Step

1. **Register an account.**

   Registration takes a username and nothing else — there is no password. Usernames are lowercased before storage, so `JDoe` and `jdoe` are the same account.

   | Rule | Behaviour |
   | --- | --- |
   | Reserved names | Any username starting with `rootcoz` is rejected. This protects the reserved AI identity `rootcoz-ai`, which RootCoz uses for its own comments and chat. |
   | Allowed users | If the server sets `allowed_users`, registration fails with `Registration is restricted. Contact an admin.` unless your username is on the list. |
   | New role | The account gets `DEFAULT_USER_ROLE` (`reviewer` unless the server changes it). |
   | Approval | With `REQUIRE_APPROVAL=true` the account is created as `pending` and cannot log in until an admin approves it. |

   You can optionally supply `GitHub Token`, `Jira Email`, and `Jira Token` on the registration form. They are saved with the account and reused on the `Settings` page. `GitLab Token` is configured on the `Settings` page after signing in, where the server's `GITLAB_URL` is loaded and pinned.

2. **Save the API key.**

   Registration returns the key once, on the `Registration Complete` screen, under the warning `Save this API key — you won't see it again!`. Click `Copy`, store it in a password manager, then click `I've saved my key — Continue`.

   | Detail | Value |
   | --- | --- |
   | Key format | `rootcoz_` followed by a random token |
   | Storage on the server | Only an HMAC-SHA256 hash, so the raw key cannot be recovered |
   | Reused for | Logging in and as the API credential for the CLI |

   > **Warning:** The key is displayed exactly once. If you lose it, an admin has to generate a new one for you. See [Managing Users and Server Settings](manage-users-and-server-settings.html) for details.

3. **Log in and manage sessions.**

   `Log in` takes the same username plus the API key. On success RootCoz sets an HTTP-only `rootcoz_session` cookie; `Log out` deletes the session server-side and clears the cookie.

   | Session behaviour | Detail |
   | --- | --- |
   | Lifetime | `SESSION_TTL_HOURS`, default 720 hours (30 days) |
   | Cookie flags | `httponly`, `samesite=lax`, and `secure` when the server sets `secure_cookies` |
   | Key rotation | Invalidates every session for that username, then issues a fresh session so you stay signed in |
   | `can_view_reports` | Re-read from the users table on each request, so an admin grant takes effect without signing in again |

   Behind a trusted identity proxy the server can also accept an `X-Forwarded-User` header instead of a key; that behaviour is controlled by the `trust_proxy_headers` server setting.

4. **Keep your profile and tracker tokens current.**

   `Settings` shows your username as read-only, followed by an `API Key` section, `Tracker Tokens`, and `Push Notifications`.

   | Field | What it is used for |
   | --- | --- |
   | `GitHub Token` | Personal access token with `repo` scope. Required to create GitHub issues — they are always filed with this, never with the server's `GITHUB_TOKEN`, and without it issue creation is refused with `400`. A token matching the server's deployment `GITHUB_TOKEN` is refused with `400` on issue and feedback creation too: supply a personal token. It is **not** what enriches comment badges or fetches release metadata: `enrich_comments` and `GET /api/releases/latest` read the server's `GITHUB_TOKEN` from Server Settings, so status badges and release lookups resolve against the server-wide credential, not yours. |
   | `GitLab Token` | Personal access token with `api` scope (the GitLab counterpart of the GitHub `repo` scope) for the GitLab instance the server configures. Validation and the **Test connection** button probe the server's `GITLAB_URL` honouring `GITLAB_SSL_VERIFY` — the token is never replaced by, and never falls back to, the server's own `GITLAB_TOKEN`: without a saved token the test reports no saved credential instead of probing with the deployment token. |
   | `Jira Email` | Your Atlassian account email, required for Jira Cloud API-token auth. |
   | `Jira Token` | Jira Cloud API token, or a personal access token on Jira Server/Data Center. Required to create Jira tickets — they are always filed with your token (or your service-account token), never with the server's Jira credential, and without one ticket creation is refused with `400`. A token identical to the server's own deployment credential cannot be told apart from it, so it is refused too: supply a personal token. |
   | `Jira Service Account Token` | An Atlassian service-account credential — an `ATOA`-prefixed OAuth 2.0 client secret or an `ATST`-prefixed scoped token. It takes precedence over `Jira Email` + `Jira Token`, and the project search, duplicate search and ticket creation all use it. |

   Validation happens through `POST /api/validate-token`, and a failed validation leaves the stored value unchanged. The two entry points differ, though. The Settings form (`ProfileForm.handleSubmit`) validates any non-empty GitHub, GitLab, or Jira token that is not already known-good and **aborts the save** if the check fails, so a bad token typed there is never stored. Introducing a new `GitLab Token` in `ProfileForm` also waits for a loaded, non-empty server `GITLAB_URL` and pins `expected_gitlab_url` on both validation and save, aborting with a `409` conflict message if `GITLAB_URL` changed while the page was open. The registration flow does not validate: `RegisterPage` collects GitHub and Jira tokens only and sends whatever you typed straight to `PUT /api/user/tokens`, which stores it as supplied. A mistyped or already-revoked token entered at registration therefore persists and only fails later, when a tracker action tries to use it. They are stored only on the server, encrypted at rest — the browser keeps no copy. A second browser picks them up automatically because every tracker action reads the stored credential at the moment of the call, so a token rotated in one browser takes effect in the other immediately.

   > **Testing what is saved:** the tracker section has a **Test connection** button for GitHub, GitLab, and Jira. It tests the credential **saved on the server**, not what is currently in the fields — save your changes first, and while a field is edited the button says so instead of testing a value the server has never seen. The result is a banner with the same success/failure styling and `details` as Server Settings. Underneath it is `POST /api/user/tokens/test/{integration}`, which reads your stored row only (the request carries no credential and no username, so it can only ever test your own) and always answers `200` with `ok`, a `message` and optional `details` — a rejected token is a result, not an error. It never returns or logs a token value. A failure that comes from the server's own Jira configuration instead of your credential says so without naming settings you cannot change. From a terminal: `rootcoz user tokens test github` (or `gitlab`/`jira`) prints the same result and exits non-zero when `ok` is `false`.

   > **Clearing a token:** clear the field and save. An empty field in the body of `PUT /api/user/tokens` clears that one credential on the server; the fields you do not send keep their stored values, so clearing your GitHub token leaves your Jira credentials alone. Sending `null` for a field clears it the same way an empty string does, and a request that omits every field changes nothing and reports `"saved": false`. There is no separate `DELETE` route — an empty or `null` field is the clear. If a saved GitLab token cannot be read (for example after rotating `ROOTCOZ_ENCRYPTION_KEY`), Settings displays a warning with a **Clear unreadable token** button (sending a single-field clear), while an ordinary **Save** with the field left empty preserves the unreadable token until cleared or replaced.

   > **Tip:** Without a tracker token you can still preview generated issue content, but you cannot submit it. See [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html) for details.

   > **Tip:** A token that cannot reach the target is reported as a credential problem, not a server failure: GitHub answers `404` for a repository the token cannot see, and RootCoz passes that on as a repository-access error pointing back here. A Jira project the token cannot see fails the same way, refused as a project-access error that names both a wrong project key and a token without access — because Jira's `404` does not say which it is. Both mean the token needs access to that repository or project — not that RootCoz is down.

5. **Rotate your own API key.**

   In `Settings`, under `API Key`, click `Rotate API Key`. The old key stops working immediately, all your other sessions are signed out, and the new key is shown once with a `Copy` button.

   Two things to know before you rotate:

   - The bootstrap `admin` account cannot rotate through this page. Its key is the `ADMIN_KEY` environment or server setting.
   - Any script or CLI config using the old key breaks until you update it. See [CLI Command Reference](cli-reference.html) for details.

6. **Store your own AI provider keys (reviewer and above).**

   If your role is not `viewer`, `Settings` also shows an `AI provider keys` card. Pick a provider, pick the model to verify against (type the model ID by hand if it is not in the list), paste the key, and save.

   | Outcome | What happens |
   | --- | --- |
   | `accepted` | Key stored for that provider; existing keys are never shown again |
   | `rejected` | Existing credential left unchanged; check the key and the selected model |
   | `inconclusive` | Provider could not be reached; retry when it is available |

   Use `Replace` to swap a key for a provider that already has one, or `Remove key` to delete it — removing a key also revokes the AI sessions that used it. Keys are limited to 8–1024 characters and are stored encrypted on the server.

   > **Note:** The `Use server credentials` toggle on `New Analysis` is a separate, admin-controlled permission. Without that grant you must bring your own provider key. See [Managing Users and Server Settings](manage-users-and-server-settings.html) for details.

7. **Get notified when you are mentioned.**

   Mentions are plain `@username` text in job comments. RootCoz scans each new comment for `@username` tokens, ignoring anything that looks like an email address, and the mentioned user gets an unread badge in the sidebar.

   | Where | What it does |
   | --- | --- |
   | `Mentions` page | Lists every comment that mentions you, newest first, with an unread count and `Mark all as read`. Opening a mention marks it read and jumps to the exact comment on the report. |
   | Sidebar badge | Live unread count, pushed over the `/api/navbar/stream` SSE channel. |
   | `Push Notifications` toggle | Browser notifications titled `Mentioned by @author`. The notification link is built as `/results/{job_id}`, so a tap opens the report for that job. Use the `Mentions` page or the sidebar badge until that is corrected. |

   Enabling push notifications asks the browser for permission and registers the device with the server. Push endpoints must be public `https://` URLs without embedded credentials (private, loopback, link-local, and local/internal hosts are rejected at registration and connect time). Delivery is best effort with a 10-second timeout and automatic redirects disabled: a subscription the push service reports as gone is deleted automatically, and at most 10 subscriptions are kept per user.

   > **Note:** Push notifications need VAPID keys. RootCoz generates a key pair automatically when none are configured, so the toggle normally works out of the box. An administrator can also set them under `Web Push` in Server Settings. See [Managing Users and Server Settings](manage-users-and-server-settings.html) for details.

## Built-in health monitor

RootCoz can watch its own health in process and tell you when something starts — or stops — being wrong. It is off by default and an administrator turns it on under `Notifications` in Server Settings with `enable_health_monitor`.

| Condition | Fires when | Needs |
| --- | --- | --- |
| Health down | the server has been `unhealthy` for the configured duration (default 5 min) | nothing beyond the server |
| Error rate | the 5xx share of the 5-minute window has been above the threshold (default 10 %) for the configured duration (default 10 min) | at least 10 requests in that window |
| Analysis stuck | an analysis has been **running** longer than the threshold (default 2 h) | a `running` analysis |

What it deliberately does not do:

- A `degraded` server (a failing Jenkins, ReportPortal or audit probe, or an undecodable row) never fires Health down — only `unhealthy` does, matching `rootcoz_health_up`.
- Error rate counts **server errors (5xx)** only, so a client sending 404s cannot make it fire. With fewer than 10 requests in the window, or with an empty window, the reading is unjudgeable: it neither fires, clears, nor accrues hold time.
- Analysis stuck measures a `running` analysis from its analysis start. A job `waiting` on its Jenkins build is not stuck: those builds legitimately take hours.

Notifications are sent **only on a transition** — one message when a condition starts (`🔴 rootcoz health has been unhealthy for 5m (checks: database)`, `🔴 rootcoz server error rate 14% above the 10% threshold for 10m`, `🔴 an analysis has been running for 2h 1m (threshold 2h)`) and one when it recovers (`✅ rootcoz health recovered after 7m`, `✅ rootcoz server error rate back below the 10% threshold after 12m`, `✅ no analysis has been running longer than the 2h threshold any more`). Nothing repeats while a condition stays true.

Where to see it:

- **Server Status page** — the `Health monitor` card shows `Enabled` or `Disabled`, the interval, how long ago it last sampled, and each condition as `OK` or `Firing` with its held time (the age, for the stuck condition) against its threshold.
- **`rootcoz admin server-status`** — the same state on the command line.

How to enable it:

1. Configure at least one channel (`SLACK_WEBHOOK_URL`, or `SMTP_HOST` + `ALERT_EMAIL_TO`). Without a channel the monitor samples and every notification is silently a no-op.
2. Open Server Settings → `Notifications`, set `Enable health monitor` on, and save. It applies within about 5 seconds — no restart.
3. **Confirm the channel actually delivers.** Nothing in the product reports delivery (`dispatch_alert` discards each sender's result), so the only proof is a real message: set a short interval and a short duration, make the condition true, and look for one message in Slack or the mailbox. `last sample …s ago` on the card proves the monitor is *sampling* — never that a POST succeeded.

Enabling, disabling and a changed interval take effect without a restart; a new interval applies after the next sampling deadline. State is in memory, so a restart re-arms every duration, and toggling the monitor off and on never announces a recovery for an alert it dropped.

The instantaneous in-process 5xx trigger (a >50 % 5xx share in one window) and the chart's `alerts.enabled` CronJob both keep working alongside the monitor. If you enable the in-app monitor, leave `alerts.enabled` at `false`: the two cannot see each other, so running both means hearing about the same condition twice.

## Advanced Usage

- **Check who can be mentioned.** The mention picker on a comment lists existing usernames. Mention detection is word-boundary aware, so `@jdoe` does not match `@jdoe_extra`.
- **Self-mentions are not pushed.** If you mention yourself in a comment, no browser notification is sent to you.
- **Mention endpoints.** `GET /api/users/mentions` supports `offset`, `limit`, and `unread_only`. `POST /api/users/mentions/read` marks a specific list of comment IDs, and `POST /api/users/mentions/read-all` clears the badge. See [API Endpoint Reference](api-reference.html) for details.
- **Public auth endpoints.** `/api/auth/needs-key` reports whether the current browser already has a key, and `/api/auth/pending-status` returns the waiting message shown to pending accounts. Neither requires a session.
- **Custom pending message.** Administrators can set `admin_wait_approve_msg`; if present, it appears on the pending page and on a blocked login attempt.
- **Which credential wins.** A request may carry several credentials at once, and the order is fixed: a **session cookie** first, then a **`Bearer` token** (an API key, or an SSO session token — the two are accepted on the same field, which is why a token from `rootcoz auth sso` works anywhere a key does), then the **trusted-proxy header** when `TRUST_PROXY_HEADERS` is on. Two rules refine that order rather than repeating it: a Bearer token replaces a **non-admin** session (CLI and AI callers send both, and the key names whose authority the request carries), while an **admin session is final**, so a browser signed in as an administrator is never downgraded by a token a page happens to send; and the proxy header is only consulted when nothing else resolved. A Bearer token that does *not* authenticate changes nothing: the session identity the cookie established stands, so a stale or wrong token in a request is ignored rather than fatal. The same precedence decides which account an action is attributed to in the audit trail.

## Troubleshooting

- Registration fails with `Usernames starting with 'rootcoz' are reserved for system use`.  
  Pick a username that does not start with `rootcoz`. The `rootcoz-ai` identity is reserved for the AI.

- Registration fails with `Registration is restricted. Contact an admin.`  
  The server has an allow list configured. Ask an admin to add your username, or have them create the account for you.

- Registration succeeds but `Log in` says `Your account is awaiting admin approval.`  
  `REQUIRE_APPROVAL` is on. An admin has to approve you from the Users page. See [Managing Users and Server Settings](manage-users-and-server-settings.html) for details.

- Login says `Invalid username or API key.`  
  The username must match the registered one (case-insensitive), or you are using a key that was rotated. If the admin rotated `ROOTCOZ_ENCRYPTION_KEY`, every stored key hash is invalidated and all users must be given new keys.

- `Rotate API Key` is missing, or returns `Bootstrap admin cannot rotate key via this endpoint.`  
  You are signed in as the bootstrap `admin`. That key is managed through the `ADMIN_KEY` setting, not the UI.

- Push notifications show `Push notifications are not configured on server.`  
  Web Push is off. An admin must configure both `VAPID_PUBLIC_KEY` and `VAPID_PRIVATE_KEY`, either under `Web Push` in Server Settings or in the environment. Keys are resolved in the order Server Settings, then environment, then an auto-generated key file, so a key saved in Server Settings is the one used for signing. Setting only one of the pair is treated as unset.

- Push notifications show `Notifications blocked.`  
  Your browser denied permission for this site. Re-enable notifications in the browser's site settings, then click `Enable` again.

- A stored GitHub or Jira token disappeared after a server restart.  
  Tokens are encrypted with `ROOTCOZ_ENCRYPTION_KEY`. If that key changed, previously stored tokens can no longer be decrypted — enter them again.

- Your CLI or a script suddenly returns `401`.  
  Your key was rotated or an admin rotated it for you, which signs out every session for that user. Use the newest key.

## Related Pages

- [Managing Users and Server Settings](manage-users-and-server-settings.html)
- [Quickstart](quickstart.html)
- [Collaborating on Results](collaborate-on-results.html)
- [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html)
- [API Endpoint Reference](api-reference.html)