# Orchestrator-driven service control — worker FastAPI contract

## Context

The Genesis orchestrator today reads from each worker over its existing FastAPI
surface (`:20985` by default) — `/v1/services`, `/v1/host`, `/v1/metrics`,
`/v1/paths`. There is no path for the orchestrator to install a service on a
worker, start/stop it, or push a configuration object the service should adopt
on start. Every write the orchestrator performs today goes through Ansible +
SSH (source deploy, lifecycle start/stop of the worker tmux session).

This document specifies the new POST endpoints the orchestrator needs so it
can drive a service on a worker, in particular the **bifrost** LLM gateway —
install it on a designated worker, start it with a `config.json` the
orchestrator composes from the rest of the fleet's llama-swap endpoints, and
refresh / restart it as the fleet changes. The same endpoints are general —
any docker or uv-tool declarative service is a candidate for orchestrator
control.

The endpoints land on the existing FastAPI process. No new port, no separate
control surface.

## Auth

**v1: no application-level auth.** Tailscale is the network gate, same as the
existing GET endpoints (ADR-033 in this repo). Bearer-token auth, when it
lands, will apply uniformly to both read and write endpoints — out of scope
for this change.

## Endpoints

### `GET /v1/services/{name}/artefacts/{artefact}`

Serve a document the service plugin generates (ADR-043). Read-only; the
orchestrator fetches it, the worker never pushes it.

- **Path params** `{name}` — service name (e.g. `llama_swap`); `{artefact}` —
  artefact name (e.g. `models.json`).
- **Query params** — passed through to the plugin verbatim. The framework never
  interprets them; the plugin decides what they mean.
- **Response 200** — the artefact document (JSON). The shape is
  plugin-defined; there is no shared response model.
- **Response 4xx / 5xx**:
  - `404` — `{name}` is not registered on this worker.
  - `404` — the service serves no artefact named `{artefact}`.
  - `500` — the plugin failed to build the artefact; the message is in
    `detail`.

**Behavior**

- The framework resolves `{name}` to a registered service and asks it for the
  artefact. A service that generates nothing answers 404.
- The llama-swap plugin serves `models.json`: the pi-agent config it builds
  from the same evaluation output that drives its `config.yaml`. The optional
  `provider` query parameter selects the *gateway-addressed* shape — the
  provider key is that name verbatim and every model id and name is prefixed
  with it (`p3/qwen-27B`). Without the parameter the export is the standalone
  shape: the worker's own hostname as a slugged provider key and bare model
  ids.

**Example: llama-swap's pi config**

```
GET /v1/services/llama_swap/artefacts/models.json?provider=p3
```

```json
{
  "providers": {
    "p3": {
      "baseUrl": "http://p3:8080/v1",
      "api": "openai-completions",
      "apiKey": "local",
      "compat": {
        "supportsDeveloperRole": false,
        "supportsReasoningEffort": false,
        "maxTokensField": "max_tokens"
      },
      "models": [
        {
          "id": "p3/qwen-27B",
          "name": "p3/qwen-27B",
          "input": ["text"],
          "contextWindow": 40960,
          "maxTokens": 16384,
          "reasoning": true,
          "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        }
      ]
    }
  }
}
```

The per-model metadata is the node's own — the orchestrator copies it verbatim
and never re-derives it.

### `POST /v1/services/{name}/install`

Install the service's primary installable if not already present. Idempotent.

- **Path param** `{name}` — service name (e.g. `bifrost`, `crawl4ai`).
- **Request body** — empty.
- **Response 200**:
  ```json
  {"installed": true, "version": "<version string or null>"}
  ```
- **Response 4xx / 5xx**:
  - `404` — `{name}` is not registered on this worker.
  - `409` — service has `can_install=False`, or its `installs()` list is empty
    (no primary installable).
  - `503` — installation already in progress from another request; caller
    should retry.

**Behavior**

- Already installed → no-op; return current state.
- Not installed → run the service's `primary_installable()`. May take minutes
  (docker image pull, etc.); the response blocks until complete.
- Service does not need to be stopped for install. The
  `uninstall_installable` guard (refuses if running) does not apply here.

### `POST /v1/services/{name}/start`

Start the service, materialising an optional configuration object before start.
Idempotent with respect to running state: if running, stop-then-start with the
new config; if not running, start; if not installed, install first.

- **Path param** `{name}`.
- **Request body** (optional):
  ```json
  {"config": <any JSON object>}
  ```
  - Omitted or `null` → start with the service's existing on-disk configuration
    (no materialisation).
  - Present → worker is responsible for materialising `config` into the format
    and on-disk location the service expects. The orchestrator does not know
    the layout; the worker dispatches per-service on `{name}`.

- **Response 200** — same shape as the existing `StartResult`:
  ```json
  {"ok": true, "message": "...", "pid": 1234}
  ```

- **Response 4xx / 5xx**:
  - `404` — service not registered.
  - `409` — service exists but is not startable in the current state for
    reasons other than "not installed" (e.g. binary missing for a non-install
    path). The orchestrator should surface `detail` to the user.
  - `500` — start failed after materialisation. The on-disk config has been
    written and the service is stopped. Caller surfaces this and does not
    retry blindly.

**Behavior**

- Not installed → install first (delegates to the install path; may take
  minutes).
- Running → stop, then start with the new config.
- Not running → start.
- Materialisation happens before stop so the freshly-started process picks up
  the new config on next launch.
- The orchestrator considers a successful response as authoritative; it does
  not poll `/v1/services/{name}/status` immediately after, though the gateway
  page may show a brief "starting…" state from a follow-up poll.

### `POST /v1/services/{name}/stop`

Stop the service if running. Idempotent.

- **Path param** `{name}`.
- **Request body** — empty.
- **Response 200** — same shape as `StopResult`:
  ```json
  {"ok": true, "message": "..."}
  ```
- **Response 4xx**:
  - `404` — service not registered.

**Behavior**

- Graceful stop using the service's existing lifecycle.
- Not running → no-op; returns `ok=true`.

### `POST /v1/services/{name}/restart`

Convenience for stop + start with optional config. Equivalent in outcome to
the orchestrator issuing stop then start, but avoids a brief window where the
service is stopped and the next start has not yet happened.

- **Path param** `{name}`.
- **Request body** — same as start (`{"config": ...}` optional).
- **Response 200** — same shape as start.
- **Behavior** — implementation can be a single atomic operation, or a stop
  followed by a start; either is acceptable. Same error semantics as start.

## Error body shape

All error responses use FastAPI's default `{"detail": "..."}` body. The
orchestrator surfaces `detail` to the user verbatim in failure toasts.

## Validation expectations

- `{name}` must match a registered service. Unknown names → 404.
- The service's capability flags (see `ServiceCapabilities` in
  `contracts/service.py`) gate which endpoints it accepts:
  - `can_install=False` → POST `/install` returns 409.
  - A service without `installs()` (no primary installable) → POST `/install`
    returns 409.
- Config object shape is **service-defined**. The orchestrator passes through
  whatever it built. The worker dispatches based on `{name}` to figure out
  where to write it. Worker authors add per-service materialisation logic;
  this contract does not constrain it.
- `{artefact}` must be an artefact the service serves. A service that serves
  no such artefact → 404 (the same status as an unknown service name, with a
  distinct `detail`).

## Example: bifrost start body

The orchestrator builds a config object with one entry per detected llama-swap
server, keyed by worker hostname:

```json
{
  "config": {
    "providers": {
      "openai": {
        "keys": [{"name": "openai-key", "value": "env.OPENAI_API_KEY", "models": ["*"], "weight": 1.0}]
      },
      "yoga": {
        "keys": [{"name": "yoga-key", "value": "dummy", "models": ["*"], "weight": 1.0}],
        "network_config": {
          "base_url": "http://yoga.local:8080",
          "default_request_timeout_in_seconds": 60
        },
        "custom_provider_config": {
          "base_provider_type": "openai",
          "allowed_requests": {
            "chat_completion": true,
            "chat_completion_stream": true
          }
        }
      }
    }
  }
}
```

The bifrost entry shape is fixed by bifrost upstream; the orchestrator does
not interpret it. The worker, on receiving this body for service `bifrost`,
materialises it to whatever location bifrost expects (its own concern) and
starts the bifrost container.

## Example: dashboard start body

The cluster dashboard (`dashboard`) is the one-plane inventory of the
cluster's services. Its body has exactly one key — `services` — and the
value is the dashboard image's own group/tile list: a top-level array of
groups, each group a single-key mapping to a list of tiles, each tile a
single-key mapping to the tile's fields (`href`, `description`):

```json
{
  "services": [
    {
      "Services": [
        {"bifrost": {"href": "https://bifrost.cluster.nk-tran.com", "description": "p3"}}
      ]
    },
    {
      "Nodes": [
        {"p3": {"href": "https://p3.cluster.nk-tran.com", "description": "worker UI"}}
      ]
    },
    {
      "Orchestrator": [
        {"admin": {"href": "https://admin.cluster.nk-tran.com", "description": "orchestrator"}}
      ]
    }
  ]
}
```

The `services` key is what the spec's `materialize_orchestrator_config`
hook selects: the hook writes `config["services"]` to
`<config_dir>/services.yaml` (YAML) — the file the dashboard image reads
from its config directory (`/app/config` inside the container). A body
that omits the key fails the start loudly — the hook raises, so a stale
on-disk file is never served by accident (ADR-038).

The orchestrator owns the inventory: it composes it from its own route
view (the effective hostnames the ingress proxy serves, operator
overrides included) and pushes it. The worker stores no routing knowledge
and derives nothing.

The shape is the dashboard image's own schema, verified against the
pinned tag `ghcr.io/gethomepage/homepage:v2.8.0` (see
`genesis_worker/services/_declarative/dashboard.yaml` for the recorded
verification). The image's tile schema is documented at
<https://github.com/gethomepage/homepage/blob/v2.8.0/docs/configs/services.md>.

## Read-side: effective installability in `GET /v1/services`

`GET /v1/services` returns a summary row per service. One field was added
for the orchestrator's onboarding wizard:

- **`can_install`** (bool) — the *effective* installability of the
  service: `capabilities.can_install and bool(service.installs())`.

The capability flag alone is not enough. A service can declare
`can_install=True` while exposing no installable at all, in which case
`POST /v1/services/{name}/install` refuses with `409` (see the endpoint
contract above). Reporting the effective value lets the orchestrator
render a picker that only offers services it can actually install,
instead of discovering the refusal as a deploy failure.

The field is additive: every pre-existing field of the summary row is
unchanged.

## Read-side: the canonical name and the routable ports (ADR-051)

`GET /v1/services` carries two more additive fields:

- **`canonical_name`** (string or null) — the cluster-wide, node-independent
  label the service declares in its spec. Declaring it asserts that the
  service is cluster-wide and single-instance; the orchestrator grants the
  name only while exactly one live instance of the service exists, and
  withholds it (every instance keeping its per-node name) when a second
  instance appears. `null` for a service that declares no label.
- **`ports`** (list) — the service's routable ports, in declaration order.
  Each entry is `{"label": string|null, "primary": bool, "endpoint":
  string|null}`:
  - `label` — the port's role (`ui`, `api`, …). `null` for the implicit
    single port of a service that declares no `ports:` block.
  - `primary` — the port that carries the service's bare name.
  - `endpoint` — the service's own URL for that port. `null` when the
    service is not running or the port is not allocated yet.

```json
{
  "name": "genesis-productivity",
  "canonical_name": "genesis",
  "ports": [
    {"label": "ui",  "primary": true,  "endpoint": "http://p3:3000/"},
    {"label": "api", "primary": false, "endpoint": "http://p3:8765/"}
  ]
}
```

The worker never composes a hostname: the base domain belongs to the
orchestrator. The worker declares a *label*; the orchestrator turns it into
`<label>.<domain>` (the primary port) and `<portlabel>-<label>.<domain>`
(the other ports).

The fields are additive: an older worker sends neither, and the orchestrator
degrades to one route per service under its per-node derived hostname.

## What the orchestrator does NOT need

- No `GET /v1/agent_config` endpoint. The orchestrator derives each
  provider's `base_url` from the existing `/v1/services` response field
  `runtime_endpoint` on the `llama_swap` entry. Per-model metadata is not
  part of the bifrost provider entry shape — it comes from the artefact
  route above.
- No bulk endpoint. The orchestrator issues one POST at a time, and one GET
  per node for artefacts.

## Testing expectations

- Each new endpoint should have at least: happy path, `404` on unknown name,
  idempotent re-call.
- Start should additionally cover: install-if-missing delegation, restart
  when running.
- Tests should use a stub `InferenceService` (no docker / no tmux) returning
  canned `StartResult` / `StopResult` / install outcomes. This keeps the
  contract tests hermetic — they exercise the endpoint wiring, not the
  lifecycle plumbing.
- The plugin-boundary test (`test_plugin_boundary.py`) is unaffected: the
  new endpoints live in `genesis_worker/api/routes/services.py`, which is
  framework code.

## Out of scope for this change

- Auth / authorization.
- Multi-orchestrator coordination. v1 assumes one orchestrator drives one
  worker at a time; not designed for HA.
- Bulk endpoints (`POST /v1/services:bulk`).
- Webhook / event push for state changes. Orchestrator continues to poll.
- Cancellation of in-flight install or start operations.
