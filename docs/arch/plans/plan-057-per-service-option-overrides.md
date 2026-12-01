# Plan 057: A service's options live in the service's own override file

**Repo:** `genesis-agent-backend` (worktree `worktrees/t-5wcd53-sidecar-reread/genesis-agent-backend`,
branch `se/t-5wcd53-sidecar-reread`, merged with `origin/main` @ `7296e38`)
**Task:** `t-5wcd53` — *worker: a plain service restart does not re-read the options sidecar*
**ADR:** `docs/arch/adr-057-per-service-option-overrides.md`
**Status:** implemented — the plan below is the execution reference for ADR-057.

> The plan was first written as ADR/plan 053. `main` took 053 for the compose ADR, and
> 054 / 056 have landed since; 055 is claimed by `se/t-2z2wtc-traefik-env`. Both numbers
> are therefore renumbered to **057**; nothing else in the plan changed. The branch's
> `adr-053-service-options-resync-on-start.md` / `plan-053-service-options-resync-on-start.md`
> are folded into this pair (the branch is unlanded — a rename, not a supersession).

---

## 1. Goal

**The Configure panel writes every option of a service — scalars *and* maps —
into that service's own override file, `<config_dir>/services/<name>.overrides.json`.**
The flat `<config_dir>/user-overrides.env` keeps the instance-wide keys (paths,
sources) and stops carrying per-service scalars.

With that, the panel's **Apply & restart** reaches the running container: the
per-service JSON layer is read live on every option-slice read, so the flat
layer's construction-time snapshot is no longer on the panel's path.

The round-2 subject (the worker's construction-time snapshot) is addressed
separately and explicitly in §4.3: the flat layer keeps being *read* for backward
compatibility, so its snapshot staleness survives for hand-written flat keys —
and it silently defeats one of the panel's own actions (unticking "assign
automatically"). The round-2 refresh mechanism is the fix for exactly that
remaining gap.

## 2. The investigation

### 2.1 Why do per-service scalars land in the flat file, and how?

**The code (two places, both by option *type*):**

`genesis_worker/utils/services/configure_panel.py` — the dialog routes each
rendered option into one of two buckets (`env_map` / `mount_map` → maps,
everything else → scalars), and `_persist` sends each bucket to a different
file: the scalars to `user-overrides.env` (namespaced
`GENESIS_SERVICES__<NAME>__<OPTION>`), the maps to the JSON sidecar.

**The design that produced it — ADR-036 (three places say the same thing):**

- §Forces: *"The flat `user-overrides.env` can't represent nested dicts … A
  per-service JSON sidecar is the natural fit for map types. **Putting scalars
  in the sidecar too would be cleaner but breaks the Settings page's flat-key
  UI.**"*
- §"Decisions the user already settled", item 3: *"Scalar persistence location:
  scalars stay in `user-overrides.env` for backward compatibility with
  bifrost/crawl4ai/sillytavern. Map types (`env_map`, `mount_map`) live in a
  per-service JSON sidecar."*
- §6: the sidecar *"Contains only the **map-typed** options."*
- §Consequences → Negative: the known wart — *"Two persistence files per
  service … the user … sees two files for one service."*

**How the shape came about, in order:** ADR-034 gave the worker one override
layer (the flat dotenv file, instance-wide by construction). ADR-035 added the
declarative `options:` block; those values flowed through that same flat file,
so the flat file *became* the per-service option store by default. ADR-036
added the Configure panel and — to carry the types the flat format cannot
express — a second store, created only for the map types. Nothing re-examined
the split afterwards.

**So the honest answer to "why":** it is a **format-driven** decision (dotenv
cannot hold a nested dict) plus a **backward-compatibility** decision (the
scalars were already there), taken when the panel's flat-key UI *was* the
Settings page's flat-key UI. It was never a decision that per-service
configuration belongs in an instance-wide file.

### 2.2 Where does each kind of configuration live today?

| kind of configuration | file today | read by | live? |
|---|---|---|---|
| instance-wide paths (`GENESIS_PATHS__*`) | `user-overrides.env` | `Settings.paths` at construction | construction-time; refreshed by `refresh_config()` |
| per-source options (`GENESIS_SOURCES__*`) | the same flat file | `Settings.options_for("sources", …)` | construction-time |
| **per-service scalar options** | **the same flat file** | `Settings.options_for` → `ServiceRegistry._context_for_name` | **❌ construction-time snapshot** |
| **per-service map options** (`extra_env`, `extra_mounts`) | **`services/<name>.overrides.json`** | the same `options_for` | **✅ live on every call** |
| the option *schema* | `services/_declarative/<name>.yaml` | the loader at load | at load |

The merge in `Settings.options_for` is `{**flat, **sidecar}` — **the sidecar
wins on key collisions**. That ordering is the hinge of this whole plan.

### 2.3 The hypothesis: "if it goes to the per-service override, the container is updated properly"

**VERIFIED — for every option type the panel renders.** Measured hermetically
with the docker run stubbed: the panel's scalars land in the sidecar, the live
option slice carries them, the rebuilt spec's `env` carries them, and the
container's env carries them.

| option type | carried in the sidecar as | reaches the container? |
|---|---|---|
| `string` | JSON string | ✅ |
| `int` / `float` / `bool` | JSON number / boolean | ✅ |
| `port` | JSON number | ✅ |
| `path` | JSON string | ✅ |
| `list[*]` | JSON array | ✅ |
| `env_map` / `mount_map` | JSON object | ✅ |
| auto-allocated port (`$auto_port.<name>`) | **nothing written** | ✅ the marker survives |

**The sidecar is also more faithful about types than the flat layer.** The flat
layer's values are strings that pydantic-settings decodes JSON-ish: `"2024"`
becomes the int `2024`, which then fails a `str`-typed option (pydantic v2
does not coerce int → str). The sidecar carries JSON-native types.

**What the sidecar does NOT fix — the flat layer's snapshot.** A hand-edited
flat key is not honoured by a rebuild or a start, and the panel's own
auto-port un-pin is silently defeated (the removed flat key is resurrected by
the stale snapshot). The round-2 refresh mechanism is the fix for exactly
that remaining gap.

## 3. The decision

> **A service's option overrides live in that service's own file.
> `<config_dir>/services/<name>.overrides.json` carries every option of that
> service — scalars and maps alike. The flat `<config_dir>/user-overrides.env`
> carries instance-wide settings and is never written with per-service scalars
> again.**

Three moves:

1. **The panel writes to the sidecar** — `_persist` puts the scalars *and* the
   maps into `services/<name>.overrides.json`, keyed by the option name.
2. **The legacy flat keys are cleaned up on Apply** — the panel removes the
   `GENESIS_SERVICES__<NAME>__<OPTION>` keys it used to own from the flat file
   (a scoped read-modify-write that touches nothing else); the values move,
   they do not vanish, because the panel writes the *effective* value first.
3. **The flat layer stays a read path** — `Settings.options_for` keeps merging
   `{**flat, **sidecar}`; hand-written flat keys still work and the sidecar
   wins where both exist.

### 3.1 The alternatives, and why they lose

| option | why it loses |
|---|---|
| (a) keep the panel writing to the flat file; fix only the staleness | does not answer the user's question; keeps the type-corruption wart and the two-files-per-service wart |
| (b) move the scalars to the sidecar *and* stop reading per-service keys from the flat file | breaks the documented escape hatch (hand-written `GENESIS_SERVICES__*` keys) for no gain asked for |
| (c) move the scalars to the sidecar *and* re-resolve the flat layer on every action | **this is the recommendation**: the move fixes the panel's path, the refresh fixes the legacy flat path and the auto-port un-pin |
| (d) write the scalars to *both* files | two sources of truth for one value |
| (e) keep the flat file's per-service keys in sync | same as (d), with more moving parts |
| (f) move the option *schema* into the sidecar | the schema belongs to the YAML |

## 4. The design, file by file

### 4.1 `genesis_worker/utils/services/configure_panel.py` — the write path

`_persist` writes every option to the service's own file and drops the legacy
flat keys:

```python
managed = set(svc.config.option_specs)
current = worker.read_service_overrides(svc.name)
preserved = {k: v for k, v in current.items() if k not in managed}
worker.write_service_overrides(svc.name, {**preserved, **scalars, **maps})

prefix = f"GENESIS_SERVICES__{svc.name.upper()}__"
flat_managed = {f"{prefix}{name.upper()}" for name in managed}
remaining = {k: v for k, v in worker.read_user_overrides().items() if k not in flat_managed}
worker.write_user_overrides(remaining)
```

* **The key names change**: the flat file used `GENESIS_SERVICES__KAVITA__TZ`
  (upper-cased); the sidecar uses the option name as written in the YAML
  (`tz`) — the name the option model expects.
* **The values keep their types** — the form's widgets return Python
  `int` / `bool` / `float` / `str` / `list` / `dict`; the sidecar serialises
  them as JSON and the model validates them as-is.
* **`None` values are skipped** (as today) → an option the operator left unset
  is absent from the sidecar → the YAML default applies. That is what makes
  the auto-port un-pin expressible: the key is gone.
* **The flat-file write is now a pure delete** of the panel's own keys.
* **The auto-port control is chosen by the spec** (the YAML declares an
  auto-port), not by the current value: a pinned port renders the ownership
  checkbox unticked, so the operator can hand the port back to the framework.
  Otherwise the pin would be a one-way door (review round 1).

The scalars / maps bucket split in the dialog stays (it keeps the map editors
apart); only `_persist` changes.

### 4.2 `genesis_worker/utils/services/configure_panel.py` — the read path

The form must show what the service will run with, not what the cache holds.
`_live_options(worker, svc)` reads the sidecar from disk, validates it against
the service's option model and returns the typed values; an unreadable or
invalid file produces an inline error and an empty overlay, so the form falls
back to the instance's values rather than crashing. The dialog overlays the
live values on the instance's:

```python
current = getattr(current_options, name, spec.default)
if name in live:
    current = live[name]
```

The instance's value keeps the option model's **raw** defaults (e.g.
`books_dir`'s `$media_vault_path` marker — the loader substitutes it later,
when it resolves the spec); the live sidecar wins
for every option the disk actually overrides. The panel's Apply then writes
those live values back → an out-of-band edit survives an Apply.

### 4.3 The remaining staleness — the flat layer

After the move the flat layer is a **legacy read path**: hand-written
`GENESIS_SERVICES__*` keys and the Settings page's "Extra overrides"
textarea. `Settings.services` is still a construction-time snapshot, so a
hand-edited flat key is not honoured by a rebuild or a start, and the panel's
auto-port un-pin is silently defeated.

**Keep the round-2 refresh mechanism, scoped to exactly this.** It re-resolves
the `services` axis the way a fresh `Settings` construction would (same
sources, same precedence, same coercion) and assigns it in place:

```python
# genesis_worker/settings.py
def refresh_service_options(self) -> None:
    fresh = Settings(paths=self.paths)
    resolved = {name: dict(slice_) for name, slice_ in fresh.services.items()}
    for name, slice_ in self._init_services.items():
        resolved[name] = {**resolved.get(name, {}), **slice_}
    self.services = resolved
```

called from the facade on the operator-visible action paths (`start_service` —
before the stop, so a broken file cannot take a running container down;
`rebuild_service` — before the rebuild). Cost: ≈0.7 ms per action (one
`Settings` construction).

It is **not** what makes the panel's write work — the move is. It is the fix
for the two things the move leaves behind: the legacy flat keys and the
auto-port un-pin.

### 4.4 What deliberately does **not** change

* `Settings.options_for` — the merge order `{**flat, **sidecar}` and the
  sidecar's precedence stay;
* `ServiceRegistry.rebuild` / `options_drifted` / `refresh_options` — the
  sidecar-authoritative mechanism is untouched, and it becomes load-bearing for
  the panel's path;
* `facade._apply_orchestrator_options` (ADR-046) — untouched: it already
  writes the sidecar and rebuilds; it now simply shares the file with the panel;
* the persistence formats and the file paths;
* Python services (llama-swap, ComfyUI) — they have no Configure panel
  (ADR-036) and their own pages already write the sidecar;
* the API wire shape (ADR-033 keeps the API read-only);
* the `sources` axis and the instance-wide path knobs.

## 5. The mechanism, verified end to end

| scenario | before | after |
|---|---|---|
| the panel's Apply & restart (a scalar) | the value lands in the flat file; the container keeps the old value; the form keeps the old value | the value lands in the sidecar; the container gets it; the form shows it |
| a direct sidecar edit + a plain restart | a silent no-op | works (ADR-057 decision 6) |
| a direct flat-file edit + a plain restart | ignored (the snapshot) | honoured (with the §4.3 refresh) |
| the panel's auto-port un-pin | defeated (the snapshot) | effective (with the §4.3 refresh) |
| a `str` option set to `"2024"` | corrupted to the int `2024` → validation error | faithful (`"2024"`) |

## 6. Files touched

### 6.1 Docs

| Path | Change |
|---|---|
| `docs/arch/adr-057-per-service-option-overrides.md` | **new** — the ADR. Replaces the branch's `adr-053-service-options-resync-on-start.md` (a rename: the branch is unlanded). |
| `docs/arch/plans/plan-057-per-service-option-overrides.md` | **new** — this document. Replaces the branch's `plan-053-service-options-resync-on-start.md`. |
| `docs/arch/adr-036-user-editable-service-config.md` | partial-supersession annotations, inline: §Forces ("Persistence format"), §"Decisions the user already settled" item 3, §6 ("Contains only the map-typed options"), §Consequences→Negative ("Two persistence files per service"). The file is kept. |
| `docs/arch/adr-046-orchestrator-supplied-service-options.md` | the round-1 annotation stays, retargeted at ADR-057; the sentence "the sidecar carries the map-typed entries" is corrected. |
| `docs/arch/adr-053-service-options-resync-on-start.md` (branch) | **renamed** → folded into ADR-057. |
| `docs/tutorials/declarative-services.md` | the "user overrides flow in via the framework's user-overrides env file" passage and the "the sidecar is authoritative" passage are corrected. |

### 6.2 Code

| Path | Change |
|---|---|
| `genesis_worker/utils/services/configure_panel.py` | `_persist` writes scalars + maps to the sidecar and removes the legacy flat keys; `_live_options` + the overlay in `_open_configure_dialog`. |
| `genesis_worker/settings.py` | `Settings._init_services`; `Settings.refresh_service_options()`. |
| `genesis_worker/facade.py` | `refresh_service_options()`; the refresh calls in `start_service` (before the stop) and `rebuild_service` (before the rebuild); docstring updates. |
| `genesis_worker/registries.py` | **unchanged**. |
| `genesis_worker/tests/test_configure_panel.py` | extended / updated. |
| `genesis_worker/tests/test_service_options_resync.py` | extended. |

## 7. QA plan

### 7.1 The repo's four gates — all must pass (AGENTS.md)

```
uv run ruff check --fix genesis_worker
uv run ruff format genesis_worker
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

(`make test` is a thin wrapper that omits `ruff format --check` — run the four
invocations explicitly.)

### 7.2 Targeted runs

```
uv run pytest -q genesis_worker/tests/test_configure_panel.py \
                  genesis_worker/tests/test_service_options_resync.py \
                  genesis_worker/tests/test_facade.py \
                  genesis_worker/tests/test_api.py \
                  genesis_worker/tests/test_settings.py \
                  genesis_worker/tests/test_services_registry.py \
                  genesis_worker/tests/test_user_overrides_io.py \
                  genesis_worker/tests/test_overrides.py \
                  genesis_worker/tests/test_traefik_service.py \
                  genesis_worker/tests/test_declarative_specs.py \
                  genesis_worker/tests/test_yaml_loader.py
```

Hermeticity rules from `docs/test-architecture.md`: every `PathsSettings` is
rooted at `tmp_path`; no real subprocess, no docker daemon, no network; naming
follows `test_<unit>_<scenario>_<expected>`.

### 7.3 The required proof tests

**(a) A panel-applied value persists to disk and appears in the running
container after a restart** — the human's scenario, as a test:
`test_apply_and_restart_applies_the_scalar_to_the_container`. It drives the
dialog through `AppTest`, sets the `configure-kavita-tz` text input to
`Australia/Adelaide`, clicks `configure-kavita-apply-restart-` and asserts
that the sidecar carries `{"tz": "Australia/Adelaide"}`, that the flat file
carries no `GENESIS_SERVICES__KAVITA__*` key, that the captured container env
has `TZ == "Australia/Adelaide"`, and that
`worker.service("kavita").options.tz == "Australia/Adelaide"`.

**(b) A direct sidecar edit takes effect on a plain restart** — the round-1
proof tests, kept:
`test_restart_after_direct_sidecar_edit_applies_the_new_env`,
`test_post_restart_without_body_applies_a_direct_sidecar_edit`,
`test_start_after_direct_sidecar_edit_applies_the_new_env`.

**(c) The form renders the persisted value, not a stale one** —
`test_configure_form_shows_the_persisted_value_after_apply` and
`test_configure_form_shows_an_out_of_band_sidecar_edit`.

**(d) A malformed file fails loudly** —
`test_start_with_a_malformed_sidecar_fails_loudly` (round-1, kept) and
`test_start_with_a_malformed_flat_override_file_fails_loudly` (the legacy
layer).

### 7.4 The rest of the new / changed tests

`genesis_worker/tests/test_configure_panel.py`:

| Test | Proves |
|---|---|
| `test_apply_writes_the_scalars_to_the_service_sidecar` | the panel's Apply writes `{"tz": …}` to `services/<name>.overrides.json` |
| `test_apply_writes_no_per_service_keys_to_the_flat_file` | the flat file keeps only the instance-wide keys |
| `test_apply_removes_the_legacy_flat_service_keys` | the migration: the panel's old flat keys are removed, every other key survives |
| `test_apply_preserves_sidecar_keys_the_panel_does_not_render` | an orchestrator-pushed option survives an Apply |
| `test_apply_and_restart_applies_the_scalar_to_the_container` | **(a)** — the human's scenario |
| `test_configure_form_shows_the_persisted_value_after_apply` | **(c)** |
| `test_configure_form_shows_an_out_of_band_sidecar_edit` | **(c)** |
| `test_configure_form_falls_back_when_the_sidecar_is_invalid` | a malformed sidecar → an inline error, no crash, the form still renders |
| `test_a_string_option_that_looks_like_a_number_survives_the_sidecar` | the type-fidelity win (`"2024"` stays a string) |
| `test_apply_drops_the_pinned_override_of_an_auto_assigned_port` | the un-pin: the key is absent from the sidecar and the service falls back to the `$auto_port` marker |
| `test_a_pinned_auto_port_can_be_returned_to_the_framework` | the ownership checkbox stays reachable for a pinned port: present, unticked; re-ticking it drops the pin (review round 1) |
| `test_a_legacy_flat_pinned_port_can_be_returned_to_the_framework` | same, for a port pinned in the flat file (present at boot) |
| the round-1 panel tests | Apply / Apply & restart ordering, the scoped write, the auto-port un-pin — updated for the new target file |

`genesis_worker/tests/test_service_options_resync.py`:

| Test | Proves |
|---|---|
| `test_restart_after_direct_sidecar_edit_applies_the_new_env` | **(b)**, round-1, kept |
| `test_restart_after_sidecar_removal_drops_the_option` | round-1, kept |
| `test_restart_with_an_options_body_still_pushes_the_values` | the ADR-046 path is untouched (round-1, kept) |
| `test_restart_with_a_malformed_sidecar_fails_loudly` | **(d)**, round-1, kept |
| `test_restart_without_any_option_change_keeps_the_service_instance` | no drift → no rebuild → the instance identity survives (round-1, kept) |
| `test_orchestrator_options_on_a_python_service_still_raises` | round-1, kept |
| `test_restart_of_a_python_service_with_a_drifted_sidecar_does_not_raise` | round-1, kept |
| `test_start_after_a_direct_flat_override_edit_applies_the_new_env` | the **legacy** flat layer is honoured on a start |
| `test_flat_override_removal_reverts_to_the_yaml_default` | the auto-port un-pin takes effect |
| `test_refresh_service_options_preserves_constructor_supplied_slices` | `Settings(services={...})` survives a refresh (ADR-034's constructor-kwarg precedence) |
| `test_start_with_a_malformed_flat_override_file_fails_loudly` | **(d)** for the legacy layer |
| `test_python_service_options_still_need_a_worker_restart` | documents the limit: a Python service has no rebuild path |

### 7.5 Regression sweep

* `test_settings.py` — the precedence tests (`user_overrides_layered_above_*`)
  must still hold: the refresh reproduces the construction-time resolution
  exactly.
* `test_services_registry.py` — `Settings(services={"llama_swap": …})` must
  survive a refresh.
* `test_facade.py` — `start_service`'s ordering (install → stop → start)
  holds; the refresh is a no-op when nothing changed.
* `test_api.py` — the restart route's error mapping (404 / 409 / 500) is
  unchanged.
* `test_user_overrides_io.py` / `test_overrides.py` — the two file formats are
  unchanged; only *which* file the panel writes changes.
* `test_comfyui_image_page.py` / `test_llama_swap_installables.py` — the
  Python services' own sidecar writers are untouched.
* `test_traefik_service.py` — the ADR-046 suite: a body without an `options`
  section changes nothing and writes no sidecar.
* `test_declarative_specs.py` / `test_yaml_loader.py` — the loader is not
  touched.

### 7.6 Live verification on the host (manual, after the deploy)

```bash
cat ~/.config/genesis-worker/services/kavita.overrides.json
grep -c 'GENESIS_SERVICES__' ~/.config/genesis-worker/user-overrides.env || true
# Kavita → Configure → timezone = Australia/Adelaide → Apply & Restart
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}} kavita | grep TZ
```

## 8. Risks

| # | Risk | Severity | Mitigation |
|---|---|---|---|
| R1 | The sidecar's merge order means the panel's value beats a hand-written flat key | medium | documented in ADR-057's Negative consequences and in the tutorial |
| R2 | The migration deletes the panel's old flat keys | low | value-preserving: the panel writes the effective value into the sidecar first |
| R3 | The panel now writes every option into the sidecar | low | same semantics as today (the flat file was pinned the same way) |
| R4 | The panel's sidecar write replaces the rendered options | low | the write preserves every key the panel does not render |
| R5 | The panel's write is a whole-file operation | low | `write_service_overrides` writes through a sibling `.tmp` and `os.replace`s |
| R6 | The refresh re-resolves the whole `services` axis — constructor-supplied slices could be dropped | medium | the refresh re-applies `self._init_services` on top |
| R7 | The refresh costs a `Settings` construction per action | very low | ≈0.7 ms; no refresh on the hot `GET /v1/services` path |
| R8 | A malformed override file now fails an action, not just the next worker boot | low | intended ("fail loudly"); the refresh runs **before** the stop |
| R9 | The drift check compares slices whose flat half is the refreshed snapshot | low | the instance is only replaced when the disk actually changed |
| R10 | The form now seeds from the live sidecar | low | that is the point; the next Apply / start converges the instance |
| R11 | Two processes (Streamlit UI, FastAPI API) hold independent `Settings` | informational | both read the sidecar live; convergence is per-action |
| R12 | A hand-edited flat key for a panel-configured service is silently shadowed | low | documented in the tutorial and ADR-057 |
| R13 | The ADR renumber 053 → 057 | low | verified at write time |

## 9. Open decisions (all accepted by the human, 2026-11-30)

1. **Keep reading per-service keys from the flat file?** — yes (ADR-036's
   backward-compatibility decision; the sidecar wins where both exist).
2. **Delete the legacy flat keys on Apply?** — yes (value-preserving
   migration).
3. **Keep the round-2 refresh mechanism?** — yes (it fixes the legacy flat
   keys and the auto-port un-pin; ≈0.7 ms per action).
4. **Keep writing every option (pinning the defaults into the sidecar)?** —
   yes (today's semantics).
5. **Route the Settings page's "Extra overrides" per-service keys into the
   sidecar?** — out of scope; a follow-up.
6. **Python services (llama-swap, ComfyUI)?** — left as they are.
7. **One ADR (057) or two?** — one.
8. **ADR number 057** — verified free at write time.

## 10. Rollout

1. Implement on `se/t-5wcd53-sidecar-reread` (merged with `origin/main` at
   `7296e38`).
2. Write `docs/arch/adr-057-per-service-option-overrides.md` **before** the
   code (AGENTS.md's flow), plus this plan; rename the branch's
   `adr-053-…` / `plan-053-…` into the 057 pair; annotate ADR-036 and
   ADR-046 inline; correct the tutorial.
3. Land the code + the tests; run the four gate invocations (§7.1).
4. Get the human's approval before committing (AGENTS.md: *"Do not commit
   until user has verified and approved"*).
5. Merge to `main` (`git merge --no-ff`) and push; close PR #25 as
   superseded by the re-plan.
6. Deploy to the host via the toolkit's `deploy_backend.yml` (rsync +
   `uv sync` + a restart of both units).
7. Run the live verification of §7.6 — in particular the human's own Kavita
   timezone scenario.

**task:** `t-5wcd53`
