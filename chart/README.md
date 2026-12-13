# rootcoz Helm Chart

Bootstrap Helm chart for deploying [rootcoz](https://github.com/myk-org/rootcoz) on OpenShift or Kubernetes.

This chart installs rootcoz with routing, AI provider credentials, and admin bootstrap. Configure Jenkins, Jira, GitHub, Report Portal, and other settings via **Server Settings** in the UI after first login.

## Prerequisites

- Kubernetes 1.25+ or OpenShift 4.x
- Helm 3.x
- PersistentVolume provisioner (ReadWriteOnce)
- `kubectl` or `oc`
- [uv](https://docs.astral.sh/uv/) (for the interactive setup script)

## Quick Start (interactive)

```bash
uv run python scripts/helm-setup.py
```

The setup script prompts for an **output directory** (default ``~/.config/rootcoz/helm``, outside the git repo), cluster type, hostname, AI provider, credentials, and the bootstrap **admin API key** (first-login password for username `admin`). It writes:

- `values.generated.yaml` — non-sensitive settings
- `values.secrets.yaml` — API keys (mode 0600)

On re-run, existing files in that directory are loaded and offered as defaults (secrets: leave blank to keep). Writing under the git checkout is refused so secrets are not accidentally committed.

Then runs `helm upgrade --install`.

### Setup Script CLI Options

| Option | Default | Description |
|--------|---------|-------------|
| `--release` | prompt (`rootcoz`) | Helm release name |
| `--namespace` | prompt (`rootcoz`) | Kubernetes namespace |
| `--output-dir` | prompt (`~/.config/rootcoz/helm`) | Directory for values files (must be outside the git repo) |
| `--dry-run` | — | Pass `--dry-run` to Helm (no cluster changes) |
| `--skip-helm` | — | Only write values files, do not run Helm |

### Troubleshooting

**`Failed to parse ... values.secrets.yaml` / special characters (`#x001b`)**

Older runs could capture Insert-key escapes into secrets. New prompts sanitize input; on load, setup also strips escapes from on-disk YAML, rewrites the file when possible (secrets stay mode `0600`), warns on stderr, and re-prompts for blanked secrets.

- If the warning says **in memory only**, the file was not writable — fix permissions or delete the file, then re-run.
- If setup still cannot parse the file, delete the affected values file and re-run.

## Manual Install

### OpenShift (Route, default)

```bash
helm upgrade --install rootcoz ./chart \
  --namespace rootcoz --create-namespace \
  -f chart/examples/values-openshift.yaml \
  -f ~/.config/rootcoz/helm/values.secrets.yaml
```

Set AI credentials in your values files. Optionally set `route.host` for a custom hostname (if omitted or empty, OpenShift auto-generates one).

### Vanilla Kubernetes (Ingress + TLS)

```bash
helm upgrade --install rootcoz ./chart \
  --namespace rootcoz --create-namespace \
  -f chart/examples/values-kubernetes.yaml \
  -f ~/.config/rootcoz/helm/values.secrets.yaml
```

Disable Route and enable Ingress in values (`route.enabled=false`, `ingress.enabled=true`).

### ClusterIP only (port-forward)

```bash
helm upgrade --install rootcoz ./chart \
  --namespace rootcoz --create-namespace \
  -f chart/examples/values-clusterip.yaml \
  -f ~/.config/rootcoz/helm/values.secrets.yaml

kubectl port-forward svc/rootcoz 8000:8000 -n rootcoz
```

`SECURE_COOKIES` defaults to `false` when no Route or TLS Ingress is configured.

### Private image registry

If the cluster cannot pull from GHCR anonymously, create a pull secret and set:

```yaml
imagePullSecrets:
  - name: ghcr-pull-secret
```

### Build git SHA

The sidebar footer, `GET /api/version` and `rootcoz version` name the build as `ref@commit` (the ref is the tag the image was published under); the Process card on Admin → Server Status shows the commit alone, and the API and `--json` output also carry the build time. Only the image builder can supply them: pass `--build-arg GIT_COMMIT=$(git rev-parse HEAD) --build-arg GIT_REF=<tag> --build-arg BUILT_AT=$(date -u +%FT%TZ)` (`docker-compose.yaml` forwards `GIT_COMMIT`/`GIT_REF`/`BUILT_AT` environment variables to the build); this chart does not build images, so it cannot supply them and an image built without the args shows the bare version and `not visible in this container` on the Process card — honest, not a bug.

## Required Values

| Value | Env var | Notes |
|-------|---------|-------|
| `ai.provider` | `AI_PROVIDER` | Any sidecar provider ID: `gemini`, `claude`, or a custom provider registered via the agent dir |
| `ai.model` | `AI_MODEL` | Model name for the provider |
| Provider credential | see below | Required for AI analysis |

> **Note:** `ai.provider` and `ai.model` are enforced on initial install only. On upgrade, existing values are preserved if not overridden.

Provider credentials (typically in `~/.config/rootcoz/helm/values.secrets.yaml`):

| Provider | Values key | Env var |
|----------|------------|---------|
| Gemini | `ai.geminiApiKey` | `GEMINI_API_KEY` |
| Claude (API) | `ai.anthropicApiKey` | `ANTHROPIC_API_KEY` |
| Claude (Vertex) | `ai.vertex.serviceAccountKey` + `ai.vertex.projectId` | mounted SA JSON |
| Datadog (optional) | `datadog.apiKey` + `datadog.appKey` | `DATADOG_API_KEY` + `DATADOG_APP_KEY` |
| Custom (sidecar agent dir) | `sidecar.agentDir.modelsJson` etc. | `PI_SIDECAR_AGENT_DIR` + agent-dir mount |

### Sidecar custom providers (agent dir)

pi-sidecar >=4.9.0 can register custom pi providers from a persistent agent dir.
Set any of `sidecar.agentDir.modelsJson` / `authJson` / `settingsJson` (string or
YAML object) — the chart stores them in a Secret and copies them via an
initContainer into a writable emptyDir mounted at `/etc/pi-sidecar-agent` (pi
persists `models-store.json` next to `models.json`, so the agent dir must be
writable — a direct read-only Secret mount breaks provider availability with
EROFS), and sets `PI_SIDECAR_AGENT_DIR` accordingly. API keys
referenced as `"$VAR"` inside `models.json` come from `sidecar.agentDir.env`
(e.g. `env: { MYGATEWAY_API_KEY: "..." }`). Env keys use tombstone semantics:
omitting a key preserves its stored Secret value on upgrade (Helm `lookup`),
while setting it to `""` removes it. Keys matching chart-managed variable
names (`AI_PROVIDER`, `SECURE_COOKIES`, `ADMIN_KEY`, …) are rejected at render
time. Files are read once at sidecar start;
changes roll the Deployment via checksum annotations. Example:

```yaml
sidecar:
  agentDir:
    modelsJson:
      providers:
        mygateway:
          baseUrl: https://mygateway.example.com/v1
          api: openai-completions
          apiKey: $MYGATEWAY_API_KEY
          trustKeyScopedListing: true
          models:
            - id: mygateway/gpt-4o
              name: GPT-4o via MyGateway
    env:
      MYGATEWAY_API_KEY: "..."
```

Custom providers appear in the model catalog (`GET /api/ai-models`, or `rootcoz ai-models`)
and are selectable as `ai.provider` / `ai.model` like any built-in provider.

## Greenwave exporter auth files (Kerberos / mTLS)

The Greenwave exporter's auth mode (`greenwave_auth_mode`, Server Settings →
Results exporters → Greenwave, DB-only like `jira_auth_mode`) selects
`bearer | oidc | kerberos | mtls | basic | none | sso`. Two of those modes
need **files** that Server Settings cannot hold — it takes a path. The chart
mounts them:

```yaml
greenwave:
  keytabBase64: "" # base64 of a Kerberos keytab — RECOMMENDED for keytabs (see below)
  keytab: ""        # raw keytab content — text-safe content only
  clientCert: ""    # mTLS client certificate (PEM)
  clientKey: ""     # mTLS client private key (PEM)
  caBundle: ""      # custom CA bundle (PEM) for the Greenwave endpoint
  krb5Conf: ""      # raw krb5.conf contents — automatic KRB5_CONFIG, needed on k8s/OpenShift
  mountPath: /var/run/secrets/rootcoz/greenwave
```

All values are optional; unset values render nothing (no Secret, no volume).
Files land in one Secret (`<release>-greenwave-auth`) mounted read-only at
`greenwave.mountPath` with file names `keytab`, `client.crt`, `client.key`,
`ca.crt`, `krb5.conf`, mode `0440` (group-readable, never world-readable). The container
runs in GID 0 (OpenShift arbitrary-UID convention), so no `fsGroup` or
`runAsUser` override is needed — the same ownership model as the Cursor
auth secret. If you run with a custom `podSecurityContext` that changes the
pod's group, ensure the container user can still read the mounted files.

`greenwave.mountPath` is validated and normalized at render time: it must be a
non-root absolute path using only `[A-Za-z0-9._/-]` (no whitespace, `:`, or
`..` segments), has trailing slashes stripped for both the Secret `volumeMount`
and `KRB5_CONFIG`, and must not overlap (equal, sit under, or be an ancestor
of) reserved container, OS, or chart paths (`/app`, `/tmp`, `/etc`, `/usr`,
`/bin`, `/sbin`, `/lib`, `/lib64`, `/proc`, `/sys`, `/dev`, `/home`,
`/var/run/secrets/kubernetes.io`, `/gcloud-credentials`, `env.xdgDataHome`,
`env.xdgConfigHome`, `env.sidecarTranscriptsDir`, or the directory of
`env.metadataRulesFile`).

After install, set the **paths** in Server Settings → Results exporters → Greenwave:

| Server Setting | Value |
|----------------|-------|
| `greenwave_keytab_path` | `/var/run/secrets/rootcoz/greenwave/keytab` |
| `greenwave_client_cert` | `/var/run/secrets/rootcoz/greenwave/client.crt` |
| `greenwave_client_key` | `/var/run/secrets/rootcoz/greenwave/client.key` |
| `greenwave_ca_bundle` | `/var/run/secrets/rootcoz/greenwave/ca.crt` |

The auth mode itself is **not** a chart value — set `greenwave_auth_mode` in
Server Settings. Omitting a previously set file on upgrade preserves the
existing Secret value (Helm `lookup`), same as Vertex SA JSON and Cursor
`auth.json`.

### Keytabs are binary — use `keytabBase64`

A Kerberos keytab is binary and almost never valid UTF-8, so do **not** pass
it with `--set-file greenwave.keytab=./my.keytab` or as a raw YAML string —
helm stores/re-renders the mangled value, and a later
`helm upgrade --reuse-values` that does not re-pass the file writes the
mangled value over the good Secret, breaking every Kerberos push. Instead,
base64-encode it yourself; the chart writes it to the Secret `data:` key
as-is (it is already base64, so it is never re-encoded):

```bash
helm install rootcoz chart/ ... --set greenwave.keytabBase64=$(base64 -w0 my.keytab)
```

`greenwave.keytab` remains for text-safe content only, and the two are
mutually exclusive — setting both fails the render with a clear message.
The mTLS entries (`clientCert` / `clientKey` / `caBundle`) are PEM text, so
raw values or `--set-file` are fine there.

### Kerberos needs a `krb5.conf` — set `greenwave.krb5Conf`

A `krb5.conf` must be present for the Kerberos runtime: a pod has none of
its own, and without one the service realm can only be found through DNS SRV
records, which most WaiverDB realms do not publish. `greenwave.krb5Conf`
takes the raw file contents, writes them to the Secret as `krb5.conf`
(i.e. `<mountPath>/krb5.conf`) and the Deployment automatically exports
`KRB5_CONFIG=<mountPath>/krb5.conf`, so no extra wiring is needed:

```bash
helm install rootcoz chart/ ... \
  --set greenwave.keytabBase64=$(base64 -w0 my.keytab) \
  --set-file greenwave.krb5Conf=./krb5.conf
```

Setting `greenwave.krb5Conf` alone is enough to create and mount the auth
Secret (it rolls the Deployment through `checksum/greenwave-auth`). Leave it
empty to render nothing — no `KRB5_CONFIG` is set and the krb5 runtime falls
back to its built-in defaults (no default realm; realm discovery requires DNS
SRV records). For Kerberos on Kubernetes/OpenShift, set this value. Note that `GREENWAVE_CA_BUNDLE` is **not** Kerberos-only: it applies
to every auth mode that makes an HTTPS call (WaiverDB and the OIDC
token endpoint).

### Waiver writes need a WaiverDB permission

Mounting a credential is necessary but not sufficient for waivers: the
authenticated identity (the rootcoz service account, or the calling user in
`sso` mode) must also hold **write permission in WaiverDB for the target
gating testcase**. Without it, waiver submission fails with HTTP 403. This is
a WaiverDB-side permission, not a chart value — `greenwave_url` in Server
Settings selects the WaiverDB target, and `greenwave_api_token` supplies its
credential in `bearer` mode only (every other mode authenticates with the
selected auth strategy).

## Bootstrap Secrets

The interactive setup script **requires** an `admin.key` (bootstrap admin API key / first-login password). Manual installs may omit `admin.key` and `encryptionKey` — both are auto-generated on first install and preserved across upgrades (Helm `lookup`).

Retrieve an auto-generated admin API key after install (only needed when you did not set `admin.key`):

```bash
kubectl get secret rootcoz-secret -n rootcoz \
  -o jsonpath='{.data.ADMIN_KEY}' | base64 -d; echo
```

Login: username `admin`, password = API key above.

**Warning:** Do not delete the encryption secret (`rootcoz-encryption-key`) independently — the database becomes unreadable.

AI API keys, Vertex SA JSON, and sidecar agent-dir files supplied via values are stored in Kubernetes Secrets **and** in the Helm release Secret (`sh.helm.release.v1.*`). For stricter environments, inject credentials with External Secrets / Sealed Secrets and omit plaintext keys from Helm values where possible. On upgrade, omitting a previously set AI key / mount credential preserves the existing Secret via Helm `lookup`.

## Production Sizing

Default resources (`1 CPU / 4Gi / 12Gi ephemeral-storage` request, `2 CPU / 8Gi / 12Gi` limit) suit
evaluation clusters. For concurrent AI analysis workloads apply the shipped production profile — an
overlay, never a default:

```bash
helm upgrade --install rootcoz ./chart -n rootcoz \
  -f chart/examples/values-openshift.yaml \
  -f chart/examples/values-production.yaml \
  -f ~/.config/rootcoz/helm/values.secrets.yaml
```

`chart/examples/values-production.yaml` sets `4 CPU / 32Gi / 16Gi ephemeral-storage` on **both**
`requests` and `limits`. Where the numbers come from:

| Resource | Value | Basis |
|---|---|---|
| CPU | `4` | The live deployment's limit is `4000m` and CPU throttling stays under 1% of periods. |
| Memory | `32Gi` | Peak usage (analysis + graph indexing + sidecar) is ~6 GiB. 32Gi is headroom over the default `max_concurrent_analyses` of 10; the rule for sizing a smaller pod is **~1 GiB baseline + ~2 GiB per submitted analysis (fetch + wait + run)**, multiplied by the analysis cap — `10 × ~2 GiB ≈ 21 GiB` at the default. `max_concurrent_ai_calls` (3) is the width of one analysis, not this multiplier. |
| ephemeral-storage | `16Gi` | **A judgement, not a measurement**: 1 GiB graph-index budget (`max_workspace_graph_mb` default `1024`) per analysis workspace × `max_concurrent_analyses`, plus up to 10 concurrent repo clones of arbitrary size, plus Jenkins/Prow artifacts and the container writable layer. At the default cap of 10 the graph term alone is ~10 GiB. A job queueing for a slot is not bounded by the cap: it has already fetched its artifacts (up to `jenkins_artifacts_max_size_mb`, 500 MiB each), so add one artifact extract per job expected to queue. Must stay at or below the node's ephemeral allocatable. |

The overlay **replaces** the default `12Gi` (see [`/tmp` and ephemeral storage](#tmp-and-ephemeral-storage));
it does not add to it, so a `-f` profile is still one number on both keys.

The PVC size is deliberately *not* in the profile: the example is applied over a live release, where
changing `persistence.size` either no-ops or triggers a PVC resize. Database growth is ~83 KB per stored
result and is unbounded unless `results_retention_days` / `results_max_rows` are set (both default `0`).

**Why `requests == limits`:** the deployment is a single stateful replica, so predictable scheduling
beats burst. Guaranteed QoS is computed from cpu and memory only (ephemeral-storage does not
affect it) **and across init containers too** — the `copy-sidecar-agent` init container matches its own
requests and limits for exactly that reason, so enabling `sidecar.agentDir` cannot quietly downgrade a
Guaranteed pod to Burstable. Those init-container numbers are new (`10m/32Mi` on both sides, previously
`10m/16Mi` request against `100m/128Mi` limit), which is why that pod template rolls once on upgrade —
see [Rollout on upgrade](#rollout-on-upgrade). The third value is matched for a different reason —
the request drives scheduling and the limit drives kubelet eviction, so one number describes both
thresholds. The cost is a scheduling floor of 32Gi memory + 16Gi ephemeral: the node must have that
allocatable. The repo's dev deployment requests `16Gi` instead (`1000m` CPU) — Burstable, the fallback
for smaller nodes.

### Probes

Every probe timing field is a value under `probes:` — `startup`, `readiness` and `liveness`, each
with `periodSeconds`, `timeoutSeconds`, `failureThreshold` and `successThreshold`, plus
`initialDelaySeconds` on readiness and liveness. **Defaults live in `chart/values.yaml`, not here**;
only the two numbers below are restated because CI asserts them.

- **Readiness `timeoutSeconds: 5`.** `GET /health` answers in ~1 ms, so this timeout absorbs a
  *stalled event loop*, not a slow response: one analysis can hold the loop for a few seconds, and at
  the old 1 s a single stall counted a failure — three in a row (10 s period × 3) removed the pod
  from the Service and tore down every SSE stream (`/api/stream`, `/api/results/*/stream`,
  `/api/admin/logs/stream`) mid-analysis while the container kept running.
- **Liveness budget `timeoutSeconds: 30` × `failureThreshold: 5` ≈ 2.5 min** of unresponsiveness
  before SIGTERM (up to ~5 min if every attempt burns its timeout). **Do not widen it to hide a
  stall** — it fired correctly on 2026-11-04.

Every other timing field — startup `2/10/30`, readiness `5/10/3`, liveness `15/30/5`
(`periodSeconds`/`timeoutSeconds`/`failureThreshold`) — is in `chart/values.yaml`, along with each
probe's `successThreshold: 1`. **Readiness `successThreshold` is a real knob**: Kubernetes allows any
value ≥ 1 there, so raise it if you want a pod to prove itself over consecutive checks before it gets
traffic. Startup and liveness pin it to `1` — Kubernetes accepts no other value, and the schema
enforces that.

**Targets are not values.** Readiness and liveness are `GET /health` — a dict literal, no I/O.
Never point them at `/api/health`: it runs the DB, Jenkins, sidecar and Report Portal checks behind a
6 s internal timeout, so an upstream hiccup would become a restart storm. The startup probe is
`exec curl /api/health`, waiting for the backend *and* the sidecar before the other two start; its
comment in `chart/templates/deployment.yaml` says so.

Changing a probe value changes the pod template, so it **rolls the pod** — see
[Rollout on upgrade](#rollout-on-upgrade).

### `/tmp` and ephemeral storage

Clones and code-graph indexes live under `/tmp`, and `/tmp` is capped by default. The cap **is**
`resources.limits["ephemeral-storage"]` — the chart mounts a dedicated `/tmp` `emptyDir` whose
`sizeLimit` is that value, verbatim, and sets `TMPDIR=/tmp`. There is no second value to keep in sync.
The defaults in `chart/values.yaml` set `12Gi` on **both** `requests` and `limits`; an
`ephemeral-storage` **request** without a limit is also accepted and constrains scheduling but mounts
nothing.

Where `12Gi` comes from — **a judgement, not a measurement**, derived from the configured ceilings the
same way the production `16Gi` is:

| Term | Source | GiB |
|---|---|---|
| Code-graph indexes | `max_workspace_graph_mb` default `1024` × default concurrency `3` | 3.0 |
| Repo clones | `max_concurrent_repo_clones` default `10` × the largest measured snapshot (`kubev2v/forklift`, 557 MB) | 5.4 |
| CI artifacts | `jenkins_artifacts_max_size_mb` `500` + the Prow ceiling `50` | 0.5 |
| Writable layer and logs | pip/uv/node caches, scratch outside our own dirs | ~1.0 |
| **Worst case** | summed, rounded up to whole GiB | **12** |

The graph term is over the *deployment's* concurrency of three, not over `max_concurrent_analyses`:
the issue that introduced that cap (#544) fixes its default at 10, while these shipped defaults host
roughly three analyses. An operator who runs the default cap of 10 needs ~10 GiB of graph indexes and
~21 GiB of memory, which this chart's defaults do not cover — lower `max_concurrent_analyses` (≤ 3 here)
or apply `chart/examples/values-production.yaml` and raise `resources`.

Roughly ten GiB is all the inputs support — the 557 MB snapshot is one repository and the writable
layer is a guess — so the default is the sum rounded up. It is deliberately **below** the production
profile's `16Gi`: the scheduler counts the request, and a default pod must still schedule on the small
single-node clusters this profile exists for. Apply
`chart/examples/values-production.yaml` for AI-heavy production.

**Ownership vs. #402 C1.** This chart owns the `/tmp` cap: the number is
`resources.limits["ephemeral-storage"]` and there is no separate `workspace.sizeLimit` key. #402 C1
requires the capped `/tmp` `emptyDir` + `TMPDIR=/tmp` **by default**, and this default is what renders
it. The live deployment must carry the same number as the profile it runs (the production example uses
`16Gi`). Two values for one threshold is exactly the drift the single-source rule above prevents.

**A replaced pod already discards the temp root.** Because the `/tmp` `emptyDir` is per pod, replacing
the pod takes every clone, graph, artifact extract and chat workspace with it — the startup reclaim is
therefore not what bounds `/tmp` here. It matters where a temp root outlives the container: a host
install, a bind-mounted `/tmp`, or a process restart inside the same pod. What that sweep reclaims and
what it deliberately keeps is in
[the deployment guide](https://github.com/myk-org/rootcoz/blob/main/docs/deploy-rootcoz.md), which also
carries the single-replica requirement it relies on.

**The live deployment does not carry it yet.** `.dev/openshift/deployment.yaml` sets no
`ephemeral-storage` at all, so the live `/tmp` is still the unbounded writable layer. Matching it to
this default needs the keys on both sides:

```yaml
resources:
  requests:
    ephemeral-storage: 12Gi
  limits:
    ephemeral-storage: 12Gi
```

**Removing the cap needs both keys.** Clearing only the limit keeps the `12Gi` request (Kubernetes
copies a limit into the request, and the request string is still rendered): the pod keeps a 12 Gi floor
with no cap and no volume. Clear `resources.requests.ephemeral-storage` **and**
`resources.limits.ephemeral-storage` to drop the `/tmp` `emptyDir`, the `sizeLimit` and `TMPDIR` — `/tmp`
then lives on the writable layer again, uncapped, and `xdgConfigHome` keeps working because the
entrypoint creates it on the container filesystem.

Behaviour and failure mode: exceeding the container's ephemeral-storage limit **or** the `emptyDir`
`sizeLimit` is a **kubelet eviction, not a throttle** — the whole pod goes down mid-analysis. In flight,
analyses in that process are lost (results are written on completion), pi-sidecar transcripts end
mid-file, and the pod returns through the `Recreate` strategy; there is no second replica to absorb
the work. The SQLite database survives: it lives on the PVC at `/data`, and SQLite WAL recovery
handles the interrupted write.

A limit is still the right choice over no limit: with no cap the failure is node `DiskPressure`,
which evicts *every* pod on the node, including unrelated workloads. The `/tmp` cap is a bound on
`/tmp` specifically — a runaway clone or extract dir fails at a known number instead of filling the
node. Which of the two thresholds reports first is not deterministic and does not need to be: the
response to both is to raise the number.

Media unchanged by this: `/data` (PVC) and `PI_SIDECAR_TRANSCRIPTS_DIR` stay on the data volume.

**`XDG_CONFIG_HOME` on the volume.** The chart sets `env.xdgConfigHome` (`/tmp/config`) and
`entrypoint.sh` creates that directory at start; if it cannot, the container exits 1 with a message
naming the path, the uid and the gid, so the pod crash-loops visibly instead of failing on the first
config write. That path is inside the `/tmp` `emptyDir`, whose root ownership is the cluster's business
(`runAsNonRoot` with no `runAsUser`/`fsGroup`), so the check is deliberate: `tox -e chart` runs the
shipped entrypoint and asserts both outcomes. If a restricted SCC ever owns `/tmp` as `root:root`, the
fix is `env.xdgConfigHome: /data/config` — the data volume the container already writes — not a
permission workaround. Setting `env.xdgConfigHome: ""` skips the block and sends config back to
`~/.config`, which is exactly what is not writable under an arbitrary UID.

### Rollout on upgrade

The default pod template is **no longer byte-identical**: the defaults now set
`ephemeral-storage: 12Gi` on both keys, which mounts the `/tmp` `emptyDir` and raises the scheduling
floor by 12 Gi. **Every install rolls once on upgrade** — one replica, `Recreate` — so an analysis
running at that moment is marked failed for a server restart (`failure_reason: "server_restart"`) and
has to be re-submitted (results are written on completion; SQLite recovers via WAL). A node that
cannot host the extra 12 Gi leaves the pod Pending; the opt-out is clearing both keys, as described
above.

The same rollout carries the shutdown budget: `terminationGracePeriodSeconds` went from `30` to `60`
— 15 s for uvicorn to close connections, 40 s for cancelled tasks to unwind, 5 s to exit — and the
restart mark the app writes before that unwind is what keeps a SIGTERM from looking like a crash on
the next boot (the `failure_reason: "server_restart"` above).

Installs that set `sidecar.agentDir` add one more, older reason to roll: the `copy-sidecar-agent` init
container's request and limit are equal (`10m/32Mi`, where they were `10m/16Mi` request against
`100m/128Mi` limit), and without that equality a Guaranteed pod would be Burstable.

### Extended resources

`resources.requests` / `resources.limits` accept qualified extended resources (`nvidia.com/gpu`,
`amd.com/gpu`) and `hugepages-*` in addition to `cpu`, `memory` and `ephemeral-storage`. Unknown
*unqualified* keys are rejected by the schema, so `resources.limit.cpu=4` (a typo) fails at render
instead of producing a pod the API server refuses.

**Units:** the schema accepts the Kubernetes [Quantity
grammar](https://kubernetes.io/docs/reference/kubernetes-api/definitions/quantity-resource/) for
`cpu`, `memory` and `ephemeral-storage`: `4Gi`, `512Mi`, `.5Gi`, `500m`, `2.5`, `1e3`, plus a bare
number. A unit-less value — a bare number (`memory: 4`) or a numeric string (`"4"`) — is **bytes**
for `memory` and `ephemeral-storage`, so `memory: 4` is 4 bytes and an OOM-kill on start: always give
memory and storage a unit. Anything the grammar does not accept, such as
`--set resources.limits.cpu=not-a-quantity` or `4GiB`, is schema-rejected at render instead of
reaching the API server. Setting a key to `""` omits **that key** from the render — an empty quantity
is invalid, so the chart drops it instead of emitting one.

**A cleared request is not "no floor".** Dropping the request key does not stop the **limit** from
becoming the effective request: Kubernetes defaults a missing request to the matching limit, so
`--set resources.requests.memory=""` on the default profile (`limits.memory: 8Gi`) still schedules for
`8Gi`. Only a namespace `LimitRange` defaulting the request supplies a different number, and the chart
renders nothing that would. A genuine no-floor pod needs **both** sides cleared
(`resources.requests.memory=""` and `resources.limits.memory=""`); clearing the request alone just
removes the explicit value.

Full sizing guidance for operators: [Deploying rootcoz → Sizing](../docs/deploy-rootcoz.md#sizing).

**Out of scope, recorded so nobody "fixes" one side blindly:** `chart/README.md` (this section) and
`.dev/openshift/deployment.yaml` disagree on the *request* — Guaranteed `32Gi` here versus a Burstable
`16Gi` request on the live deployment. The live manifest is not chart-managed and changing a live
deployment's requests is a rollout decision.

## Constraints

- **Single replica only** — SQLite on ReadWriteOnce PVC; not configurable
- **Recreate strategy** — prevents two pods mounting the same PVC
- **Route XOR Ingress** — cannot enable both; both may be disabled

## Upgrade

```bash
helm upgrade rootcoz ./chart -n rootcoz \
  -f ~/.config/rootcoz/helm/values.generated.yaml \
  -f ~/.config/rootcoz/helm/values.secrets.yaml
```

AI credential keys in values apply on upgrade. Auto-generated `ADMIN_KEY` and `ROOTCOZ_ENCRYPTION_KEY` are never rotated by Helm upgrade. Vertex SA JSON is also preserved via `lookup` when omitted from values. Deployment pod-template checksums track values changes (salted with the release revision). Out-of-band Secret edits (e.g. via External Secrets) require `kubectl rollout restart`.

To rotate encryption key: delete the secret manually, then reinstall (destroys encrypted DB credentials — re-issue API keys).

## Uninstall

```bash
helm uninstall <release> -n <namespace>
```

The PVC is retained (`helm.sh/resource-policy: keep`) to prevent accidental data loss.

**Full cleanup** (removes PVC data and namespace):

```bash
helm uninstall <release> -n <namespace>
kubectl delete pvc <release>-data -n <namespace>
kubectl delete namespace <namespace>
```

## Optional Features

### OpenShift ImageStream

```yaml
imageStream:
  enabled: true
  name: rootcoz
```

When enabled, the deployment pulls from the internal registry ImageStream instead of GHCR directly.

### Health alert CronJob

An optional CronJob scrapes `/metrics` on a schedule and posts one Slack message combining every failing check: unhealthy (`rootcoz_health_up`), the share of **server errors (5xx)** above the threshold, a **client-error (4xx) storm** above its own higher threshold, and `/data` usage above the warning or critical threshold. The script lives in `chart/files/health-alert.sh` and is mounted from a ConfigMap, so the tested file is the deployed file.

Server errors and client errors are judged from two different series, both already exported by `/metrics` over the same rolling window: `rootcoz_errors_by_class{status_class="5xx"}` and `{status_class="4xx"}`, over `rootcoz_requests_total`. A class with no sample in the window counts as zero. A client-error share pages only from `clientErrorMinRequests` requests **and** above `clientErrorPercent`, a bar a mistyped login never clears — but it is still a page, so an unauthenticated client that sends enough 4xx responses can raise one. Set `clientErrorPercent: 100` to turn the storm off entirely (the in-app monitor above never pages on 4xx at all).

| Condition | Pages? | Line |
| --- | --- | --- |
| `rootcoz_health_up` is `0` | yes, 🔴 | `health: unhealthy` |
| 5xx share above `serverErrorPercent`, window non-empty | yes, 🔴 | `server errors 5xx 3/20 (15.00%) above 5% threshold` |
| 4xx share above `clientErrorPercent` with at least `clientErrorMinRequests` requests | yes, ⚠️ | `client error storm 4xx 30/40 (75.00%) above 25% threshold — client errors, not an outage` |
| 4xx present but at or below the storm threshold | no | `ℹ️ client errors 4xx 2/20 (10.00%) at or below the 25% storm threshold`, only alongside another reason to page |
| 4xx in a window below `clientErrorMinRequests` | no — the share is unjudgeable, so nothing is claimed about it | — |
| disk ratio at or above `diskWarnPercent` / `diskCritPercent` | yes, 🔴 | `disk 5.4G / 6.0G (90%)` |
| the body cannot answer "share of requests" | yes, 🔴 configuration line; health and disk keep working | `… has no rootcoz_errors_total …`, `… has a non-numeric rootcoz_errors_by_class or rootcoz_errors_total count …`, `… rootcoz_errors_by_class does not add up to rootcoz_errors_total …`, or `… has no usable rootcoz_requests_total …` |

The 5xx check has no request floor: one failed request is an incident, and the job samples once per schedule instead of holding a condition. The 4xx storm does have one, because a share of five requests is meaningless — one mistyped login is 20 % of five requests, and 100 % of one.

It is the alternative for deployments that do not enable rootcoz's own in-process health monitor (`ENABLE_HEALTH_MONITOR`, under `Notifications` in Server Settings). The job reads `/metrics` from outside the application and cannot see its settings, so nothing coordinates the two: **leave `alerts.enabled` at `false` when the in-app monitor is on**, otherwise both report the same condition.

```yaml
alerts:
  enabled: true
  name: rootcoz-prod-health-alerts  # reuse the existing name you adopt (see Naming)
  envLabel: prod
  schedule: "*/5 * * * *"
  serverErrorPercent: 5
  clientErrorPercent: 25
  clientErrorMinRequests: 10
  diskWarnPercent: 75
  diskCritPercent: 90
```

| Value | Default | Meaning |
| --- | --- | --- |
| `alerts.enabled` | `false` | Render the CronJob and its script ConfigMap |
| `alerts.name` | `""` | CronJob name, truncated to 52 chars; empty means `<fullname>-<hash>-health-alerts` |
| `alerts.schedule` | `*/5 * * * *` | Cron expression |
| `alerts.envLabel` | `""` | Message prefix; empty means `<fullname>` |
| `alerts.metricsUrl` | `""` | Metrics URL; empty means `http://<fullname>:8000/metrics` |
| `alerts.image` | `curlimages/curl:8.12.1` | Must provide `sh`, `awk` and `curl`; pin by digest for production |
| `alerts.slackSecretName` | `""` | Secret holding the webhook; empty means the release credentials Secret |
| `alerts.slackSecretKey` | `SLACK_WEBHOOK_URL` | Key inside that Secret |
| `alerts.serverErrorPercent` | `5` | Page above this share of **server errors (5xx)** in the rolling window; empty means `5` |
| `alerts.clientErrorPercent` | `25` | A 4xx share above this is a storm (⚠️, `not an outage`); `100` turns the storm off |
| `alerts.clientErrorMinRequests` | `10` | A 4xx share is judged only from this many requests in the window |
| `alerts.errorRatePercent` | `null` | **Deprecated**: honoured as `serverErrorPercent` while that is unset. Use `serverErrorPercent` |
| `alerts.diskWarnPercent` | `75` | `/data` warning threshold |
| `alerts.diskCritPercent` | `90` | `/data` critical threshold |

Things to know before turning it on:

- **The webhook comes from the Secret, not from Server Settings.** `SLACK_WEBHOOK_URL` saved in the UI drives only the in-process alerts; the CronJob cannot read the database. Without the Secret key the job still schedules and prints the message into the job log — it never crash-loops, and it never posts.
- **Naming.** The live `rootcoz-prod-health-alerts` / `rootcoz-dev-health-alerts` CronJobs predate this chart. Leaving `alerts.name` empty creates `<fullname>-<hash>-health-alerts` as a second CronJob. Setting `alerts.name` to an existing name is **not** adoption: Helm only takes over an object that carries its ownership metadata, so `helm upgrade` fails with `invalid ownership metadata` if the CronJob exists without it. Adopt it by adding that metadata first (or delete the CronJob and let the chart recreate it):

  ```bash
  kubectl -n rootcoz label cronjob rootcoz-prod-health-alerts app.kubernetes.io/managed-by=Helm
  kubectl -n rootcoz annotate cronjob rootcoz-prod-health-alerts \
    meta.helm.sh/release-name=rootcoz meta.helm.sh/release-namespace=rootcoz
  ```

  Both names are bounded — CronJob 52 characters (the Job controller appends an 11-character suffix), script ConfigMap 63 — and carry an 8-character hash of the fullname, so a long release name cannot produce an object the API server rejects and two releases sharing a long prefix cannot collide.
- **The image is pulled with `imagePullSecrets`.** The CronJob pod uses the same `imagePullSecrets` as the application Deployment, so a mirrored alert image in a private registry pulls with the credentials already configured for the app.
- **A wrong URL fails loudly.** A non-empty response that is not rootcoz metrics (a login page, a proxy error page) is reported as `metrics endpoint returned no rootcoz metrics` instead of silencing every check.
- **`errorRatePercent` is deprecated, not ignored.** It is honoured as `serverErrorPercent` while that is unset, and `helm install`/`upgrade` prints a warning in NOTES. A carried-over value is re-interpreted: it used to be the blended 4xx+5xx rate and now gates server errors only, so **if you raised it to damp noise, re-check it** — and set `clientErrorPercent` explicitly if you do not want the new 4xx storm threshold. When both keys are set, `serverErrorPercent` wins.
- **The disk check is the newest part.** When `/metrics` has no `rootcoz_data_used_ratio` (a failing filesystem probe) the disk check is skipped silently and the health and error checks still run. The gauges measure the filesystem holding the data directory, so they work unchanged for a PVC, a Docker volume, a bind mount or a plain directory. A body whose **class counts** cannot be read (a fork, or a renamed series) is different: it gets a 🔴 configuration line naming the series at fault, and the health and disk checks keep working — the job never exits early.
- The job needs no cluster permissions: the pod sets `automountServiceAccountToken: false` and only curls the application Service.

### Transcript retention

The pi-sidecar prunes recorded session transcripts with two budgets it reads at process start, so a change needs a pod restart:

| Value | Env var | Default | Meaning |
| --- | --- | --- | --- |
| `env.sidecarTranscriptsMaxAgeDays` | `PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS` | `""` | Delete transcripts older than this many days (`0`–`999999`); `0` disables age pruning |
| `env.sidecarTranscriptsMaxSizeMb` | `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB` | `""` | Keep the transcripts directory under this total size in MB (`0`–`999999999`); `0` disables size pruning |

Both default to `""`, which **renders no env var at all** — so a chart upgrade never rolls the pod and never starts pruning files that already exist. An explicit `0` is a value, not a default: it disables that budget in the sidecar and renders `"0"`. Recording is the separate `env.recordTranscripts` toggle, and the directory is `env.sidecarTranscriptsDir`. The same budgets are editable in Server Settings → `Sidecar` after login (saved to `/data/pi-sidecar/env`, applied at the next restart); the chart values exist for a deployment that should bound its transcript disk from the first boot, before anyone signs in.

The env names are reserved **only while their chart value is set**. With the default empty value a `sidecar.agentDir.env` entry may still carry the budget, and a value an earlier release preserved in the credentials Secret keeps reaching the pod — an upgrade never silently stops pruning. Setting the new chart value takes the name over (an `sidecar.agentDir.env` entry for it then fails validation with `collides with a chart-managed environment variable`), so migrating is: read the value from your `sidecar.agentDir.env` (or from the release Secret), set `env.sidecarTranscriptsMaxAgeDays`/`env.sidecarTranscriptsMaxSizeMb` instead, and drop the old entry in the same `helm upgrade`. Background: [Configuration Reference — Transcript retention](https://myk-org.github.io/rootcoz/configuration-reference.html#transcript-retention).

## Validation

```bash
helm lint chart/
uvx --with tox-uv tox -e chart
helm test rootcoz -n rootcoz   # requires running release
```

The `chart` tox env lints the chart, renders every recipe and fixture, renders
`chart/examples/values-production.yaml` and asserts its resources plus the quoted `/tmp` `sizeLimit`
(and that the `/tmp` mount never reaches the init container), and that the overlay renders no `12Gi`.
The default render — `chart/` with only `ai.provider`, `ai.model` and the required secrets, no overlay —
has a **baseline assertion**: its container `resources` block must equal the chart defaults
(`requests` `1`/`4Gi`/`12Gi`, `limits` `2`/`8Gi`/`12Gi`), and it must carry `ephemeral-storage: 12Gi`
twice, exactly one `sizeLimit: "12Gi"`, one `mountPath: /tmp` and one `TMPDIR`, plus a
`XDG_CONFIG_HOME` value read out of `chart/values.yaml` (never hard-coded), so a values or template
change that alters the default pod template fails CI instead of silently rolling every install. The
same render is where the shutdown budget is asserted: `terminationGracePeriodSeconds` must be `60`, and
greater than uvicorn's `--timeout-graceful-shutdown` plus the app's `SHUTDOWN_DRAIN_SECONDS` — both
numbers are read from `entrypoint.sh` and `src/rootcoz/main.py`, so a lowered grace period or a longer
drain fails the test. The same env runs the shipped `entrypoint.sh --xdg-check` twice: an uncreatable
`XDG_CONFIG_HOME` (a path whose parent is a regular file) must exit 1 with a message naming the path,
uid and gid, and a creatable one must be created and writable — the arbitrary-UID question the
manifests cannot answer.
The env also asserts the schema negatives (`resources.limit.cpu`,
`resources.requests.cpuu`, a bad `memory` unit `4GiB`), the quantity positives (numeric `cpu`/`memory`
and `ephemeral-storage`, `.5Gi`, `1e3`, `4m`, an explicit string quantity, extended resources —
`nvidia.com/gpu`, `hugepages-2Mi`, a mixed-case name `example.com/GPU_2`, and the rejection of a
malformed one), and that a bad cpu quantity (`not-a-quantity` on both `requests` and `limits`) is
rejected. Two negatives cover wrong **types** rather than wrong keys or strings: a list where a
quantity goes (`resources.limits.memory=[1]`), and a non-string value in `podAnnotations` /
`podLabels` / `nodeSelector`, which are string→string maps. Further checks cover the pod-integrity
rules: `--set resources.requests.memory=""` renders no `memory`
request (empty means omit), and with the sidecar agent dir configured the init container's `requests`
equal its `limits`, so a Guaranteed app container keeps Guaranteed QoS for the whole pod. The probe
values are asserted too: the default render must carry readiness `timeoutSeconds: 5` and the liveness
`30` × `5` budget, every timing field is proved wired by rendering a distinct number per probe and
comparing each block verbatim (a literal drifting back into the template fails), readiness and
liveness must GET `/health` with no `api/health` between them, the startup probe must keep its
exec `/api/health` wait, and the schema rejects `probes.readiness.timeoutSeconds=5s`, a typo'd
`probes.readines.` key, liveness `successThreshold: 2` and readiness `successThreshold: 0`,
while a raised readiness `successThreshold` (the wiring entry renders `25`) is accepted.

The transcript retention values are covered end to end: the default render must carry neither
`PI_SIDECAR_TRANSCRIPTS_MAX_*` env var, an explicit value must render quoted (`"30"`, `"512"`, and
`0` as `"0"` rather than being dropped as falsy), a `-f` values file carrying the YAML integer
`1048576` must render `value: "1048576"` (proving `int64` formatting, not Go's `1.048576e+06`
scientific notation), a negative age, an above-ceiling age and a non-numeric size must fail
validation, and the reservation of the two env names follows their chart value: empty leaves them
to `sidecar.agentDir.env` (the upgrade path, rendered into the credentials Secret), while a set
value rejects that override as a collision.

## Limitations

- `helm template` offline renders empty auto-generated secrets (`lookup` requires a live cluster)
- Provider-conditional required fields are validated at runtime, not by JSON Schema alone
