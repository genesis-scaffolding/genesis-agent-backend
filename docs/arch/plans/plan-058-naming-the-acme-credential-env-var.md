# Plan 058: Naming the ACME credential env var

**Repo:** `genesis-agent-backend` (worktree
`worktrees/t-2z2wtc-traefik-env/genesis-agent-backend`, branch
`se/t-2z2wtc-traefik-env`, from `origin/main` @ `f4404f4`)
**Task:** `t-2z2wtc` — *Traefik spec: credential env var hard-coded to
`GODADDYV3_PERSONAL_ACCESS_TOKEN` regardless of `dns_provider`.*
**ADR:** `docs/arch/adr-058-naming-the-acme-credential-env-var.md`
**Status:** implemented — the plan below is the execution reference for
ADR-058.

> The approved plan proposed ADR-057. The sync onto `origin/main` brought
> `adr-057-per-service-option-overrides.md` with it, so 057 is taken on
> main; the ADR and this plan are renumbered to 058 (057 is never reused,
> and 055 stays with the rejected round-1 ADR on PR #27).

**Task.** `t-2z2wtc` — *Traefik spec: credential env var hard-coded to
`GODADDYV3_PERSONAL_ACCESS_TOKEN` regardless of `dns_provider`.*
Round 1 (`j-04cy2z`, ADR-055) was rejected at the PR gate (`j-gk9231`,
29 Nov 2026). This is the re-plan.

**Repos.** Two (the change spans the proxy spec and the admin page that
configures it):

| # | Repo | Role | Branch | Worktree |
|---|------|------|--------|----------|
| A | `genesis-agent-backend` | the traefik spec, the compose render, the worker's Configure panel | `se/t-2z2wtc-traefik-env` (reset to `origin/main` @ `5e94f2a`, synced onto `origin/main` @ `f4404f4` at implementation time) | `/home/gentran/Documents/worktrees/t-2z2wtc-traefik-env/genesis-agent-backend` |
| B | `genesis-infrastructure-toolkit` | the Ingress page field + the pushed option | `se/t-2z2wtc-traefik-env` (to be cut from `origin/master` @ `2e7092d`) | `/home/gentran/Documents/worktrees/t-2z2wtc-traefik-env/genesis-infrastructure-toolkit` (**to be created**) |

**Landing order: contract-first.** A lands first (the worker must know the
option name `dns_credential_env` before the toolkit pushes it), B second.

**ADRs.** Worker: `docs/arch/adr-058-naming-the-acme-credential-env-var.md`
(number verified against `origin/main` §8). Toolkit: `docs/arch/adr-025-…`
(next free on `origin/master`; that repo's AGENTS.md requires an ADR for
every feature).

---

## 0. What changed since round 1

Gen's verbatim direction (`j-gk9231`):

> "I don't want to have such complicated change to the generalised template of
> service to just serve this particular service. Instead, introduce the option
> for user to explicitly name the ENV var to store the ACME credential env
> var. So, for example, right now, we mention something like DNS provider to
> be godaddyv3 in the web ui. The new version should have explicit field for
> ACME credential env var name (with hint listing all the options for
> different provider). So if i use godaddy, I would type in the env var name
> to be GODADDYV3_PERSONAL_ACCESS_TOKEN. That's it. That's all I want. Don't
> need to invent a complete new contract and fields just for this."

So the round-1 concept is **dropped in full**:

* no `credential_env:` spec block (the new contract field);
* no `$credential_env` placeholder (the new key in the `$` namespace);
* no provider→variable table anywhere in the framework (no `by_provider`
  map, no loader validation of it, no new option type, no new resolution
  source next to `images=` / `ports=`).

**What replaces it:** one ordinary `string` option on the traefik spec, the
compose template renders the credential under the name that option carries,
and the compose render refuses to write a file whose environment declares a
badly-named variable. The operator picks the variable name; the hint lists the
names that work.

The two commits of the rejected implementation (`f41022d`, `533295b`) and
PR #27 are discarded — the branch has been reset to `origin/main` (§1).

---

## 1. Branch state (done in this session)

```
$ git -C …/t-2z2wtc-traefik-env/genesis-agent-backend reset --hard origin/main
HEAD is now at 5e94f2a Merge pull request #26 from genesis-scaffolding/se/t-jmu05l-enabled-set
$ git log --oneline -1
5e94f2a Merge pull request #26 from genesis-scaffolding/se/t-jmu05l-enabled-set
$ git status
On branch se/t-2z2wtc-traefik-env
nothing to commit, working tree clean
```

At implementation time the branch was synced onto the current `origin/main`:

```
$ git fetch origin && git merge origin/main
Updating 5e94f2a..f4404f4
Fast-forward
 … (14 files changed, including docs/arch/adr-057-per-service-option-overrides.md)
```

The rejected ADR-055 (`docs/arch/adr-055-provider-derived-credential-env.md`)
and the rejected plan file (`docs/arch/plans/plan-055-…md`) are gone from the
branch. PR #27 is **still OPEN** on GitHub (verified: `gh pr view 27` →
`state: OPEN`, head `se/t-2z2wtc-traefik-env`); it must be closed before the
branch is force-pushed, otherwise the push rewrites a PR Gen has superseded
(decision **D7**).

---

## 2. What the code does today (verified on the reset branch)

### 2.1 The defect

`genesis_worker/services/_declarative/traefik.yaml` (line numbers on
`origin/main` @ `5e94f2a`):

```
144   dns_provider:              # the provider IS a variable
150   dns_api_token:             # the credential's variable name is NOT
185       environment:
188         GODADDYV3_PERSONAL_ACCESS_TOKEN: "$options.dns_api_token"
204         - --certificatesResolvers.letsencrypt.acme.dnschallenge.provider=$options.dns_provider
```

Rendered today (probe run in this worktree, `/tmp/probe_r2.py`):

```
=== today: default (no token) ===
      environment:
        GODADDYV3_PERSONAL_ACCESS_TOKEN: ""
=== today: with token ===
      GODADDYV3_PERSONAL_ACCESS_TOKEN: "the-token"
=== today: with a non-godaddy provider ===
      GODADDYV3_PERSONAL_ACCESS_TOKEN: "tok"
      - --certificatesResolvers.letsencrypt.acme.dnschallenge.provider=cloudflare
```

So a Cloudflare token is handed to Lego under a name Cloudflare never reads,
and an unset token renders as an empty variable — **no refusal anywhere**.

### 2.2 The refusal that exists today (the question the task asks)

There is **no render-time refusal for the ACME credential anywhere on the
reset branch.** The two refusals that do exist on the compose path are:

| Where | What it refuses | Message |
|---|---|---|
| `utils/ports/markers.py` → `assert_no_markers`, called from `ComposeService._render_compose_file` (`compose_service.py:345`, method at `:331`) | a rendered compose file that still carries a `$auto_port.<name>` marker | `f"{where}: unresolved auto-port marker {found!r} — the port was not materialised"` |
| `utils/services/hooks.py` → `materialize_orchestrator_config` | a config body that lacks the `routes` key | `ValueError` naming the missing key ("a stale on-disk file must never be used by accident") |

Both are **start-time** refusals: the file is not written, the container never
starts, and the worker stays up. That is the shape the new check takes
(§5).

A **load-time** refusal is not available to us: `ServiceRegistry.__init__`
(`registries.py:192-199`) loads every declarative spec and does not catch
loader errors, so a bad spec at load time takes the whole worker (UI + API)
down. The option's value is a *runtime* value (the Ingress page or the
Configure panel), so its check belongs on the render path.

### 2.3 The mechanism already exists — no loader change needed

The compose template is one string, substituted as text by
`resolve_placeholders`, so a placeholder inside a **quoted key** of the
template's YAML is substituted in place. Probe (`/tmp/probe_r2.py`, synthetic
compose spec, current `loader.py` unchanged):

```
    environment:
      "CLOUDFLARE_DNS_API_TOKEN": "cf-token"

parsed env: {'CLOUDFLARE_DNS_API_TOKEN': 'cf-token'}
```

With an empty option value the same line renders as `"": "cf-token"` — a real
YAML key that is the empty string. That is what the render guard must catch
(§5).

**Conclusion:** the whole feature is (a) one option in the YAML, (b) one
template line, (c) one render guard. No framework contract changes.

### 2.4 The option machinery

`utils/services/spec.py` → `OptionSpec` is a closed, small model:

```python
class OptionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str            # "string" | "int" | … | "list[path]"
    optional: bool = False
    default: Any = None
    ui_label: str = ""   # the widget's label
    ui_help: str = ""    # the widget's tooltip — this is the "hint"
    ui_group: str = ""   # the form section heading
```

`type: string` + `ui_help` is exactly the "free-text field with a hint" the
task asks for: `utils/services/configure_panel.py::_render_scalar` renders it
as `st.text_input(label, value=…, key=…, help=spec.ui_help)`. A scalar option
is persisted to `user-overrides.env` under
`GENESIS_SERVICES__TRAEFIK__DNS_CREDENTIAL_ENV` (the **key** is upper-cased,
the **value** is stored verbatim — see risk R4).

### 2.5 The web UI surfaces

| Surface | Where | Today |
|---|---|---|
| Worker: the proxy's Configure dialog (Service Catalog → Traefik → *Configure* → group **TLS**) | generated from `option_specs` (`utils/services/panels.py` → `configure` → `configure_panel.py`) | shows `ACME e-mail`, `DNS provider`, `DNS API token` — with `dns_provider`'s `ui_help` listing godaddyv3, cloudflare, route53, ovh, azure, digitalocean, gandi, linode, vultr |
| Orchestrator: the **Ingress page** (`genesis_orchestrator/ui/pages/5_Ingress.py`, repo B) | hand-written Streamlit form | shows `Base domain`, `DNS provider`, `ACME e-mail`, `Admin port`, `DNS API token`; saves `ingress.dns_provider` / `ingress.acme_email` / `ingress.admin_port` as settings and `ingress.dns_api_token` as a cluster secret |

The Ingress page is where Gen means "the web UI" — the DNS provider is
mentioned there ("right now, we mention something like DNS provider to be
godaddyv3 in the web ui"). The worker's Configure dialog is the second
surface and gets the field for free from the spec.

The Ingress page pushes its settings to the worker in the config body's
`options` section (`shared_utilities/ingress/shared_utility.py::_compose_options`,
lines 207-213); the worker applies them through its own options machinery
(`facade.py::_apply_orchestrator_options`, ADR-046) and rebuilds the service.

---

## 3. Goal

The ACME credential reaches Lego under the environment variable the operator
named, so a non-GoDaddy provider works — without a provider→variable table
anywhere in the code.

**Non-goals**

* No provider→variable mapping (that is the rejected round-1 concept).
* No new option type, no new placeholder, no new loader resolution source,
  no new spec block.
* No support for providers that need more than one credential value
  (`route53`, `ovh`, `azuredns`) — one field names one variable.
* No change to the ACME account e-mail, the route table, or the cert store.

---

## 4. The design

### 4.1 The spec change (repo A) — one option

`genesis_worker/services/_declarative/traefik.yaml`, in the `options:` block
next to `dns_provider` / `dns_api_token` (group `TLS`):

```yaml
  dns_credential_env:
    type: string
    default: "GODADDYV3_PERSONAL_ACCESS_TOKEN"
    ui_label: ACME credential env var
    ui_help: "The name of the environment variable the ACME credential is written to. It must be the variable the DNS provider's own client reads: godaddyv3 → GODADDYV3_PERSONAL_ACCESS_TOKEN, cloudflare → CLOUDFLARE_DNS_API_TOKEN, digitalocean → DO_AUTH_TOKEN, gandi → GANDI_API_KEY, linode → LINODE_TOKEN, vultr → VULTR_API_KEY (Lego v5, as embedded in traefik v3.7). The credential itself is the 'DNS API token' field above."
    ui_group: TLS
```

* **name**: `dns_credential_env` (decision **D1**).
* **type**: `string` — the closed option DSL already has it; no new type.
* **default**: `GODADDYV3_PERSONAL_ACCESS_TOKEN` — byte-identical to today's
  hard-wired name, so an untouched installation keeps working exactly as it
  does now (the fleet's registrar is GoDaddy).
* **hint** (`ui_help`): the list above.

### 4.2 The template change (repo A) — one line

```yaml
      environment:
        # Lego (embedded in the official image) reads the DNS provider
        # credential from the environment, under the variable the operator
        # named (the "dns_credential_env" option).
        "$options.dns_credential_env": "$options.dns_api_token"
```

Verified to render as a real YAML mapping key (§2.3) with no loader change.

### 4.3 The render-time validation (repo A) — one guard

`genesis_worker/utils/services/compose_service.py`, in
`ComposeService._render_compose_file`, next to the existing
`assert_no_markers(body, …)` call: **before** the file is written, parse the
rendered body (best effort — an unparsable body is left alone, it is not a
new failure mode) and check every `environment:` variable name of every
service in the stack:

* a name that is empty or not a valid environment-variable name is a spec
  error → **refuse to write the file** and raise `ValueError`.

The guard is generic (it knows nothing about Traefik or Lego): *a rendered
environment variable must have a valid name*. Today's rule set in the compose
path is exactly this shape — `assert_no_markers` refuses a broken port marker
the same way.

**Exact messages**

```
traefik: the rendered compose file declares an environment variable with an empty name — the option that names it is empty; set it to the provider's variable name (e.g. GODADDYV3_PERSONAL_ACCESS_TOKEN)
```

```
traefik: the rendered compose file declares the environment variable 'GODADDY TOKEN' — an environment variable name must match [A-Za-z_][A-Za-z0-9_]*
```

(The first message is the traefik instance of the generic rule; the generic
wording is *"the option that names it is empty"*. Whether the message names
the option explicitly is decision **D5** — a framework message that names a
traefik option would leak service knowledge into the framework, so the
default is the generic wording and the *spec* carries the actionable hint.)

**What this catches and what it does not**

| Case | Today | After |
|---|---|---|
| the option was cleared (empty name) | renders `"": "token"` → docker rejects or ignores it; the proxy comes up without a credential | **refused at start**, the compose file is not written, the error names the cause |
| a malformed name (`GODADDY TOKEN`) | renders, docker rejects it | **refused at start** |
| a *wrong but well-formed* name (`GODADDY_TOKEN` instead of `GODADDYV3_PERSONAL_ACCESS_TOKEN`) | proxy comes up, Lego finds no credential, **no certificate is ever issued** — silently | unchanged: the framework cannot know the provider's variable name without a table (the rejected concept). The defence is the hint (§4.1) and the Ingress page field (**D3**) |
| no credential at all (empty token) | renders `VAR: ""`; the proxy comes up; no certificate | unchanged by this task (see **D4**) |

### 4.4 The web UI surface (repo B) — one field

`genesis_orchestrator/ui/pages/5_Ingress.py`, in the *Settings* container,
directly after the **DNS provider** input:

```python
credential_env_input = st.text_input(
    "ACME credential env var",
    value=credential_env or "GODADDYV3_PERSONAL_ACCESS_TOKEN",
    help=(
        "The name of the environment variable the DNS credential is written "
        "to. It must be the variable the provider's own client reads: "
        "godaddyv3 → GODADDYV3_PERSONAL_ACCESS_TOKEN, cloudflare → "
        "CLOUDFLARE_DNS_API_TOKEN, digitalocean → DO_AUTH_TOKEN, gandi → "
        "GANDI_API_KEY, linode → LINODE_TOKEN, vultr → VULTR_API_KEY "
        "(Lego v5, as embedded in traefik v3.7)."
    ),
    key="ingress_credential_env",
)
```

* stored as the setting `ingress.dns_credential_env` (the page's existing
  `orch.set_setting(...)` call in the *Save settings* branch);
* read back with `settings.get("ingress.dns_credential_env")` at the top of
  the page, exactly like `_PROVIDER_KEY`;
* pushed to the worker by
  `shared_utilities/ingress/shared_utility.py`: one new class constant
  `DNS_CREDENTIAL_ENV_KEY = "ingress.dns_credential_env"` and one line in
  `_compose_options`:

  ```python
  "dns_credential_env": (fleet.settings.get(self.DNS_CREDENTIAL_ENV_KEY) or "").strip(),
  ```

  The existing rule applies: **an empty value is dropped**, so an unset
  setting leaves the worker's spec default in place.

* the worker's own Configure dialog shows the same field with the same hint
  (it is generated from the spec) — no workstream-A UI code.

### 4.5 The variable names in the hint — verified, and they differ from the brief

The brief (and the task's own intake text) lists
`CLOUDFLARE_API_TOKEN`, `DIGITALOCEAN_API_TOKEN`, `GANDI_API_TOKEN`,
`LINODE_API_TOKEN`, `VULTR_API_TOKEN`. **Lego does not read those names.**
Verified against Lego's source for the versions the pinned image carries:

| Provider (Lego/Traefik name) | Variable Lego reads | Source |
|---|---|---|
| `godaddyv3` | `GODADDYV3_PERSONAL_ACCESS_TOKEN` | `lego/providers/dns/godaddyv3/godaddyv3.go` — `envNamespace = "GODADDYV3_"` |
| `cloudflare` | `CLOUDFLARE_DNS_API_TOKEN` (scoped token; `CLOUDFLARE_ZONE_API_TOKEN` for the zone-read half) | `cloudflare.go` — `EnvDNSAPIToken = "CLOUDFLARE_" + "DNS_API_TOKEN"`; there is **no** `CLOUDFLARE_API_TOKEN` |
| `digitalocean` | `DO_AUTH_TOKEN` | `digitalocean.go` — `envNamespace = "DO_"` |
| `gandi` | `GANDI_API_KEY` | `gandi.go` — `envNamespace = "GANDI_"` |
| `linode` | `LINODE_TOKEN` | `linode.go` — `envNamespace = "LINODE_"` |
| `vultr` | `VULTR_API_KEY` | `vultr.go` — `envNamespace = "VULTR_"` |
| (`gandiv5`, optional) | `GANDIV5_PERSONAL_ACCESS_TOKEN` | `gandiv5.go` |

Version check (the image tag `v3.7` floats):

| traefik tag | lego | the six names above |
|---|---|---|
| `v3.7.0` | `go-acme/lego/v4 v4.35.2` | identical (except `godaddyv3`, which does not exist in lego v4 — it needs traefik ≥ `v3.7.17`) |
| `v3.7.17` | `lego/v5 v5.6.0` | identical |
| `v3.7.20` (current `v3.7`) | `lego/v5 v5.7.0` | identical |

So the hint's list is stable across the whole `v3.7` range; only the GoDaddy
provider itself needs a recent patch tag. The hint in §4.1/§4.4 uses the
**verified** names (decision **D2** — the brief's names would reproduce the
very failure this task fixes).

---

## 5. File-by-file design

### Repo A — `genesis-agent-backend` (branch `se/t-2z2wtc-traefik-env`)

| # | File | Change |
|---|------|--------|
| A1 | `genesis_worker/services/_declarative/traefik.yaml` | (a) new option `dns_credential_env` (§4.1) in the `options:` block, group `TLS`; (b) the template's `environment:` line becomes `"$options.dns_credential_env": "$options.dns_api_token"` (§4.2); (c) the header comment's *TLS — DNS-01, not HTTP-01* section (lines 34-52) rewritten: the credential's variable name is now the operator's choice, the GoDaddy PAT paragraph stays as the default case, and the sentence *"Another provider needs its own credential variable, so switching providers is not only this field"* becomes *"the variable name is the `dns_credential_env` option"*; (d) `dns_provider`'s `ui_help` gains a pointer to the new field and drops `azure` (not a Lego name — it is `azuredns`) — a copy fix in a string we already touch (optional, **D6**); (e) `dns_api_token`'s `ui_help` mentions that the token is written under the named variable |
| A2 | `genesis_worker/utils/services/compose_service.py` | the render guard (§4.3): in `_render_compose_file`, after `assert_no_markers(body, …)` and **before** `path.write_text(body)`, validate the rendered `environment:` variable names; raise `ValueError` with the message of §4.3. New module-level helper `_assert_env_var_names(body: str, where: str) -> None` + the name pattern `^[A-Za-z_][A-Za-z0-9_]*$` (case strictness: **D4**) |
| A3 | `genesis_worker/tests/test_traefik_service.py` | new tests (below) |
| A4 | `genesis_worker/tests/test_declarative_specs.py` | the spec-level test that the new option exists with the expected default/labels (the file already walks every declarative spec, line 105 lists `traefik.yaml`) |
| A5 | `docs/tutorials/declarative-services.md` | in *Where placeholders can appear* (line ~500) add the row `compose_template` `environment:` keys → **Yes** (a quoted key may be an `$options.X` placeholder — the name of a variable can be an option); in *Options block* (line ~514) one sentence: a string option can name a container environment variable, and the compose render refuses a rendered variable with an invalid name |
| A6 | `docs/arch/adr-058-naming-the-acme-credential-env-var.md` | the ADR (§7) |
| A7 | `docs/arch/plans/plan-058-naming-the-acme-credential-env-var.md` | this plan, committed to the repo (the repo's convention: a plan per ADR) |

**Not touched (repo A):** `utils/services/spec.py` (the option DSL already has
`string` + `ui_help`), `utils/services/loader.py` (no new placeholder — §2.3),
`utils/ports/markers.py` (`assert_no_markers` stays `$auto_port.`-only),
`facade.py` (the ADR-046 options path already carries any option the spec
declares), `utils/services/configure_panel.py` (the panel is generated).

**New tests (A3)**

1. `test_default_credential_env_is_the_godaddy_variable` — the option's
   default is `GODADDYV3_PERSONAL_ACCESS_TOKEN`.
2. `test_rendered_compose_carries_the_godaddy_token` (existing, line 145) —
   **unchanged and still green**: the default renders
   `GODADDYV3_PERSONAL_ACCESS_TOKEN: "the-token"`.
3. `test_the_named_credential_env_variable_carries_the_token` — with
   `{"dns_credential_env": "CLOUDFLARE_DNS_API_TOKEN", "dns_api_token": "t"}`
   the rendered file has `CLOUDFLARE_DNS_API_TOKEN: "t"` and **no**
   `GODADDYV3_` line.
4. `test_an_empty_credential_env_variable_refuses_the_render` — with
   `{"dns_credential_env": ""}` the render raises `ValueError` and **no**
   compose file is written (assert the path does not exist).
5. `test_a_malformed_credential_env_variable_refuses_the_render` — with
   `{"dns_credential_env": "GODADDY TOKEN"}` the render raises.
6. `test_orchestrator_options_name_the_credential_env_variable` — the
   ADR-046 path: `_apply_orchestrator_options("traefik", {"routes": {},
   "options": {"dns_credential_env": "DO_AUTH_TOKEN", "dns_api_token": "t"}})`
   → the rendered file carries `DO_AUTH_TOKEN: "t"`.
7. `test_the_rendered_compose_file_is_not_world_readable` (existing) — still
   green.

### Repo B — `genesis-infrastructure-toolkit` (branch `se/t-2z2wtc-traefik-env`)

| # | File | Change |
|---|------|--------|
| B1 | `genesis_orchestrator/ui/pages/5_Ingress.py` | the new *ACME credential env var* input (§4.4): the key `_CREDENTIAL_ENV_KEY = "ingress.dns_credential_env"`, the read at the top of the page, the input, the `orch.set_setting(...)` in the *Save settings* branch |
| B2 | `genesis_orchestrator/shared_utilities/ingress/shared_utility.py` | `DNS_CREDENTIAL_ENV_KEY = "ingress.dns_credential_env"` next to `DNS_PROVIDER_KEY` (line 137) + the one line in `_compose_options` (line ~209) |
| B3 | `genesis_orchestrator/tests/test_ingress_shared_utility.py` | `test_options_carry_the_tls_material` (line 189) extended with the new key; `test_options_drop_unset_values` (line 177) extended to assert the new key is dropped when unset |
| B4 | `docs/arch/adr-025-…md` + `docs/arch/plans/plan-025-…md` | the ADR + plan (that repo's AGENTS.md requires an ADR for every feature) |

**Not touched (repo B):** the route table, the settings storage, the secret
store, the shared-utility contract.

---

## 6. QA plan

### Repo A — the four gates (the repo's own gate, AGENTS.md)

```bash
cd /home/gentran/Documents/worktrees/t-2z2wtc-traefik-env/genesis-agent-backend
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

**Baseline recorded in this worktree on the synced branch (`origin/main` @
`f4404f4`, before any change):**

```
$ uv run pytest -q
1718 passed, 37 deselected, 1 warning in 69.45s (0:01:09)
```

Targeted runs while iterating:

```bash
uv run pytest -q genesis_worker/tests/test_traefik_service.py
uv run pytest -q genesis_worker/tests/test_declarative_specs.py genesis_worker/tests/test_yaml_loader.py
uv run pytest -q genesis_worker/tests/test_configure_panel.py
```

Manual render check (no docker needed — the render is pure text; the script
used to produce §2.1/§2.3 is at `/tmp/probe_r2.py`):

```bash
uv run python - <<'PY'
from pathlib import Path
import tempfile, yaml
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.services import ComposeService, load_service_spec
from genesis_worker.utils.ports.allocator import NodePortAllocator

SPEC = Path("genesis_worker/services/_declarative/traefik.yaml")

def render(options):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        alloc = NodePortAllocator(root/"state", fixed_ports=lambda: set(),
                                  container_bindings=list, bind_probe=lambda p: True)
        svc = load_service_spec(SPEC, ctx=service_ctx(root, name="traefik",
                                  options=options, port_allocator=alloc))
        return svc._render_compose_file(ports=svc.port_binder().resolver()).read_text()

def environment(text):
    """The rendered compose file's environment, as the container sees it.

    The template's key is a quoted placeholder, so the rendered key
    carries its quotes — the parsed mapping is what the container gets.
    """
    document = yaml.safe_load(text)
    return dict(document["services"]["traefik"]["environment"])

assert environment(render({"dns_api_token": "the-token"}))["GODADDYV3_PERSONAL_ACCESS_TOKEN"] == "the-token"
out = render({"dns_credential_env": "CLOUDFLARE_DNS_API_TOKEN", "dns_api_token": "t"})
assert environment(out)["CLOUDFLARE_DNS_API_TOKEN"] == "t" and "GODADDYV3_" not in out
try:
    render({"dns_credential_env": "", "dns_api_token": "t"})
except ValueError as exc:
    print("refused:", exc)
else:
    raise SystemExit("FAIL: an empty credential env var was accepted")
print("OK")
PY
```

Expected: the two asserts pass and the empty name is refused with the
message of §4.3. (The asserts read the parsed environment, because the
rendered key is quoted — §2.3 and §10.2.)

### Repo B — the toolkit's gate (`make test` = pytest + pyright + ruff check)

```bash
cd /home/gentran/Documents/worktrees/t-2z2wtc-traefik-env/genesis-infrastructure-toolkit
uv run pytest -q
uv run pyright
uv run ruff check genesis_orchestrator
uv run ruff format --check genesis_orchestrator   # extra: the worker repo's gate includes it
```

Targeted:

```bash
uv run pytest -q genesis_orchestrator/tests/test_ingress_shared_utility.py
```

The baseline for repo B is recorded at implementation time (the local
`master` checkout is behind `origin/master`; the implementer records the
baseline on the fresh worktree).

### Manual acceptance (both repos)

1. Ingress page → *ACME credential env var* → `CLOUDFLARE_DNS_API_TOKEN`,
   DNS provider → `cloudflare`, save, **Refresh** the proxy.
2. On the proxy node: the rendered compose file
   (`<state_dir>/compose/docker-compose.yml`) carries
   `"CLOUDFLARE_DNS_API_TOKEN": "…"` and no `GODADDYV3_…`; the file is still
   `0600`.
3. The proxy's log shows the ACME resolver using the cloudflare provider.
4. Clear the *ACME credential env var* field in the **worker's own Configure
   panel** (Service Catalog → Traefik → *Configure* → group **TLS**) and
   restart the proxy → the start is refused with the message of §4.3, and no
   compose file is written. The Ingress page cannot reach that refusal: an
   empty option value is dropped by the toolkit's `_compose_options` (§4.4),
   so the worker keeps its last value — the empty-name refusal is the
   worker's, and it is reachable from the worker's Configure panel (or from
   the service's override file).

> The rendered file carries the variable name **quoted**
> (`"CLOUDFLARE_DNS_API_TOKEN": "…"`), because the template's key is a
> quoted placeholder — that is what keeps the file parseable when the name
> is empty (`""`), which is the case the guard reads (§2.3, §4.2). The
> assertions in §6 and in the test list below therefore compare the
> *parsed* environment, not a raw substring.

---

## 7. The ADR

**Number (verified at write time).** `origin/main`'s `docs/arch/` listing is
`… adr-052-operator-secret-in-the-auth-block.md, adr-053-compose-service-identity-and-env.md,
adr-054-enabled-set-convergence.md, adr-056-declarative-host-and-base-domain-placeholders.md`
— **055 is absent**: it was claimed by the rejected round-1 ADR, which exists
only on `origin/se/t-2z2wtc-traefik-env` (PR #27, still open). So 055 is
*technically* free on main, but it is claimed by an open PR.

**Recommendation: ADR-058** (`docs/arch/adr-058-naming-the-acme-credential-env-var.md`)
— strictly after main's highest (057, the per-service option overrides), no
collision with the open PR, and no reuse of a number a reader may still
associate with the discarded concept.
If Gen prefers to restore the sequence (052, 053, 054, **055**, 056), then
055 is available **only after PR #27 is closed** — decision **D8**.

> **Renumbered to 058 at implementation time.** The sync onto `origin/main`
> brought `adr-057-per-service-option-overrides.md` with it (ADR-057, the
> per-service option overrides), so 057 is taken on main. The next free
> number is 058, and the ADR and this plan use it. The reasoning above
> (never reuse a number, never take one claimed by an open PR) still holds.

The ADR's shape (Nygard, per the repo's AGENTS.md): *Title* / *Context* /
*Decision* / *Status: Proposed* / *Consequences* (+ a *Plan* link to
`docs/arch/plans/plan-058-…md`). The Context states the forces: the operator
names the variable; the framework must not own a provider table; a wrong name
is invisible at the framework level. The Decision records:

1. The ACME credential's environment variable name is an ordinary
   `string` option of the traefik spec (`dns_credential_env`), defaulting to
   the value that is hard-wired today.
2. The compose template renders the credential under that name.
3. The compose render refuses to write a file whose environment declares a
   variable with an invalid name.
4. **Rejected**: the round-1 `credential_env` block + `$credential_env`
   placeholder + provider table ("the generalised template of service must
   not change shape to serve one service" — Gen, 29 Nov 2026).

The Consequences list the positive (any provider, no framework table, no
second repo's release needed for the worker half), the negative (the operator
can name a variable Lego does not read — the hint and the Ingress page are
the defence; a typo is invisible to the framework) and the neutral (the
GoDaddy default is unchanged; the option is persisted in the worker's
upper-case-keyed override file).

**Repo B's ADR** (the toolkit's AGENTS.md: "Every feature or bugfix starts
with an ADR"): `docs/arch/adr-025-…md` — *next free number on
`origin/master`* (that repo's listing ends at `adr-024-prometheus-monitoring-page.md`;
018/019/022 are taken by other branches and are on master now). It records
the Ingress page's new field and the pushed option, and points at the
worker's ADR for the contract.

Whether the toolkit half needs its own ADR at all, or can be an amendment to
the toolkit's existing `adr-016-cluster-ingress-reverse-proxy.md`, is
decision **D9**.

---

## 8. Risks

| # | Risk | Severity | Mitigation |
|---|------|----------|------------|
| R1 | The hint lists a variable name Lego does not read (the brief's `CLOUDFLARE_API_TOKEN` …) → the operator follows the hint and still gets no certificate — the exact failure this task fixes | **high** | §4.5: the hint uses the names verified against Lego's source for the versions the pinned image carries; decision **D2** asks Gen to confirm the list |
| R2 | A well-formed but wrong name is invisible to the framework | medium | accepted by design (a provider table is the rejected concept); the hint + the Ingress page field are the defence; **D3** offers a select box over the known names as a stronger UI guard |
| R3 | The render guard is a framework behaviour change on the compose path (it applies to every compose service) | medium | the check is narrow (variable names only), every existing spec's names are valid POSIX names (verified: `TZ`, `PUID`, `PGID`, `DB_*`, `POSTGRES_*`, `PAPERLESS_*`, `ROMM_*`, `IMMICH_*`, `GAC_*`, `GENESIS__NTFY__URL`), and the check is best-effort (an unparsable body is not a new failure mode) |
| R4 | The worker's override file upper-cases the option **key**, not the value — a value typed in lower case (`godaddyv3_personal_access_token`) is stored verbatim and Lego never reads it | medium | the render guard rejects a name that is not a valid env var name; whether it also requires upper case is **D4**. The hint and the Ingress page both show upper-case names |
| R5 | The proxy image tag `v3.7` floats and `godaddyv3` only exists from traefik `v3.7.17` (lego v5) — an older `v3.7.x` on a node has no `godaddyv3` provider at all | medium | pre-existing; not this task's change. Pinning the image tag is a separate decision (follow-up) |
| R6 | The toolkit lands the push before the worker knows the option → the pushed key is ignored (pydantic's default `extra="ignore"` on the generated options model), so the proxy keeps the old variable name until the worker is updated | low | contract-first landing order (A before B); the option is only effective once both are deployed |
| R7 | The Ingress page's new field is not set on an existing installation → the toolkit pushes nothing (empty values are dropped) and the worker keeps its spec default (`GODADDYV3_PERSONAL_ACCESS_TOKEN`) → today's behaviour | low | intended: no migration needed |
| R8 | The render refusal raises a `ValueError` that the worker's HTTP services route does not map to a detail — via the orchestrator's HTTP path the operator sees a bare 500 | low | pre-existing gap (the same shape as the `$auto_port` refusal; noted in the task's event log on 23 Nov). Out of scope; worth a separate task |
| R9 | Scope creep back into the round-1 shape (a provider table, a new placeholder) | medium | §0 forbids it explicitly; the reviewer should check the diff contains exactly §5's file list |
| R10 | The reset branch is pushed over PR #27, rewriting a PR Gen has superseded | low | PR #27 must be closed before the push; decision **D7** covers the alternative (a new branch name) |

---

## 9. Open decisions (for Gen)

**D1 — the option's name.** Proposed: `dns_credential_env` (group `TLS`,
label *ACME credential env var*). Alternatives: `acme_credential_env`
(matches Gen's wording), `dns_api_token_env` (literal: the env var of the
DNS API token). *Recommendation: `dns_credential_env`.*

**D2 — the names in the hint.** The brief lists `CLOUDFLARE_API_TOKEN`,
`DIGITALOCEAN_API_TOKEN`, `GANDI_API_TOKEN`, `LINODE_API_TOKEN`,
`VULTR_API_TOKEN`; **Lego reads** `CLOUDFLARE_DNS_API_TOKEN`,
`DO_AUTH_TOKEN`, `GANDI_API_KEY`, `LINODE_TOKEN`, `VULTR_API_KEY` (verified
against lego v4.35.2 / v5.6.0 / v5.7.0 — §4.5). *Recommendation: put the
verified names in the hint; a hint with the brief's names would reproduce
this bug.* Confirmation needed.

**D3 — the Ingress page widget.** Free-text input with the hint (Gen's shape,
as designed in §4.4) — or a select box over the known names (with a
free-text escape), which removes the typo class but freezes the list at the
toolkit's release. *Recommendation: free text + hint now (Gen's shape); the
select is a natural follow-up when the list grows.*

**D4 — how strict the render guard is.** Proposed: the name must match
`[A-Za-z_][A-Za-z0-9_]*` (empty and malformed names are refused). Stricter
alternative: upper-case only (`[A-Z_][A-Z0-9_]*`), which also catches the
lower-case trap of R4 (the override file upper-cases the option key but not
its value). *Recommendation: upper-case only — every credential variable Lego
reads is upper-case, and the lower-case trap is silent.*

**D5 — does the refusal message name the option?** A generic framework
message ("the option that names it is empty") leaks nothing; a message naming
`dns_credential_env` is more actionable but puts traefik knowledge in the
framework. *Recommendation: generic message + the actionable hint in the
option's `ui_help` and in the Ingress page.*

**D6 — the provider-list copy.** The `dns_provider` help text (worker) and the
Ingress page's help text both list `azure`, which is **not** a Lego provider
name (it is `azuredns`), and both list the multi-credential providers
(`route53`, `ovh`, `azuredns`) that one token field cannot serve. Fixing the
copy is in the strings this task already touches. *Recommendation: fix the
copy in both places (one line each).*

**D7 — the branch and PR.** The branch `se/t-2z2wtc-traefik-env` is reset to
`origin/main`; the implementation lands on it, PR #27 is closed (superseded),
the branch is force-pushed and a **new** PR is opened. Alternative: a new
branch name (`se/t-2z2wtc-acme-env-var`), leaving PR #27 and its diff
untouched as the historical record. *Recommendation: close #27 and reuse the
branch (the coordinator's directive was to reset this branch).*

**D8 — the ADR number.** Proposed: **058** (at plan time main's highest was
056 and 057 was the recommendation; 057 has since landed on main as the
per-service option overrides, so the number moved up. 055 is still absent
from main but claimed by the open PR #27). *Recommendation: 058.
055 becomes available if #27 is closed and Gen prefers the sequence to be
gapless.*

**D9 — the toolkit's ADR.** The toolkit's AGENTS.md wants an ADR for every
feature → `adr-025-…`. Alternative: amend the toolkit's existing
`adr-016-cluster-ingress-reverse-proxy.md` (the Ingress page's ADR) with the
new field. *Recommendation: a short ADR-025 (the repo's rule), linked to the
worker's ADR-058.*

**D10 — scope of the toolkit half.** The Ingress page lives in
`genesis-infrastructure-toolkit`, so this task now spans two repos and needs a
second worktree (`…/t-2z2wtc-traefik-env/genesis-infrastructure-toolkit`).
Alternative: land the worker half here (the spec, the render guard, the
Configure panel) and open a **separate** task for the Ingress page field.
*Recommendation: keep it in this task — Gen's rejection named the web UI
field, and the option is useless in the admin flow until the page carries it.*

**D11 — a missing credential.** Today an unset token renders
`VAR: ""` and the proxy comes up without a certificate — silently. Should the
Ingress page refuse to **Deploy/Refresh** when no credential is stored (the
same shape as the existing base-domain guard)? *Recommendation: yes — a UI
guard in the toolkit, no framework change (a generic "no empty env value"
rule would break other specs). Not part of this task's minimum; it is one
`if` next to the existing domain guard.*

---

## 10. Implementation notes (recorded at execution time)

The decisions above were accepted by Gen on 2026-11-30 (round 2,
journal `j-1xia68`): D1-D11 with the recommendations. Three things changed
between the plan and the implementation; each is recorded here.

1. **The ADR/plan number is 058, not 057.** The sync onto `origin/main`
   brought `adr-057-per-service-option-overrides.md` with it, so 057 is
   taken on main. 055 stays with the rejected round-1 ADR on the open
   PR #27.

2. **The rendered environment key is quoted.** The template's key is
   `"$options.dns_credential_env"` (§4.2), so the rendered file carries
   `"GODADDYV3_PERSONAL_ACCESS_TOKEN": "the-token"`. The plan's own probe
   (§2.3) shows exactly that form; the assertions in §6 and in the test
   list were written without the quotes and do not match it. The quoted
   form is kept — it is what keeps the file parseable when the name is
   empty (`""`), the case the guard reads — and the assertions compare the
   parsed environment instead of a raw substring.

3. **The guard's message is generic.** Per D5 it does not name a Traefik
   option, and it does not carry a Lego example either: the actionable
   hint lives in the option's `ui_help` and on the Ingress page. The
   pattern in the message is the upper-case-only one of D4.

The toolkit half (D9, D10, D11) is recorded in
`docs/arch/adr-025-…md` of `genesis-infrastructure-toolkit`.

---

**task:** t-2z2wtc
