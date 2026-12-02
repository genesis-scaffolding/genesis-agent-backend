# Plan — Declarative service configure dialog: text-parsed env / mount editors

**Task:** `se/t-gaqv89-configure-dialog` — the configure dialog's add-row
buttons for `extra_env` / `extra_mounts` break the dialog state.
**Authoritative direction:** Gen's design brief (2026-11-23) — drop the
row-add state manipulation; enter and parse the extra env (and, by
extension, the extra volume mounts) from a multi-line text input, with the
same UX as the `comfyui_runtime` page.
**Branch:** `se/t-gaqv89-configure-dialog` (from `origin/main` @ `35fd79d`).
**Stage:** plan first, then implementation. The implementation landed on the
same branch (see §10); the ADR is `docs/arch/adr-059-map-options-edited-as-text.md`
— the number 054 was taken by `adr-054-enabled-set-convergence.md`, which
`origin/main` brought in while this plan was being written.

---

## 0. Sync (mandatory first action) — result

At the planning stage:

```
git -C .../t-gaqv89-configure-dialog/genesis-agent-backend fetch origin   → ok, no new refs needed
git -C .../t-gaqv89-configure-dialog/genesis-agent-backend merge origin/main → "Already up to date."
```

At the implementation stage the same sync brought 13 commits from
`origin/main` (fast-forward, no conflicts, nothing to resolve) — including
`adr-054-enabled-set-convergence.md`, which is why this change's ADR is
numbered 059.

---

## 1. What I investigated

### 1.1 The code under the bug

| File | Role |
|---|---|
| `genesis_worker/utils/services/configure_panel.py` | the auto-generated panel; `@st.dialog("Configure")` modal; `_render_env_map` (row editor), `_render_mount_map` (row editor), `_render_option` dispatch, `_persist`, `_handle_apply` |
| `genesis_worker/services/comfyui/ui/runtime.py` | the **reference UX**: two `st.text_area`s (`Extra flags`, `Env vars`) parsed on every run, a "`N` parsed" caption, one Save / Save & restart |
| `genesis_worker/services/comfyui/cli_args.py` | the reference parsers: `parse_extra_env`, `parse_extra_args` |
| `genesis_worker/utils/services/spec.py` | the option DSL: `env_map` → `dict[str, str]`, `mount_map` → `dict[str, Path]` (`_build_env_map_field`, `_build_mount_map_field`) |
| `genesis_worker/utils/services/loader.py` | the merge of the map options into the resolved spec (`extra_env` → `resolved["env"]`, `extra_mounts` → `resolved["volumes"]`, user wins on collision) |
| `genesis_worker/utils/config_overrides.py` | the per-service JSON sidecar (`<config_dir>/services/<name>.overrides.json`) — read/write, atomic, mode `0600` |
| `genesis_worker/settings.py` (`options_for`) | flat overrides + sidecar merged into `ctx.options` (sidecar wins) |
| `genesis_worker/registries.py` (`rebuild`) + `genesis_worker/facade.py` | `worker.rebuild_service(name)` → re-loads the YAML with the new `ctx.options` |
| `genesis_worker/utils/services/docker_service.py` | `config.extra_env` → `container.run(env=...)`, `config.extra_volumes` → `container.run(volumes=...)` |
| `genesis_worker/utils/services/env_file.py` | the compose kind's `extra_env` → framework-managed env file (ADR-053) |
| `genesis_worker/tests/test_configure_panel.py` | the existing panel tests (AppTest; the dialog body is driven directly because AppTest cannot propagate clicks into an `@st.dialog` fragment) |
| `genesis_worker/tests/test_comfyui_cli_args.py` | the existing parser tests |

### 1.2 The framework / plugin boundary (why the parsers must move)

`genesis_worker/utils/` is a leaf package: `test_utils_is_a_leaf_package`
(`genesis_worker/tests/test_plugin_boundary.py`) fails if any module under
`utils/` imports anything outside `utils` + `contracts`. The configure panel
lives in `utils/services/`, so **it may not import
`genesis_worker.services.comfyui.cli_args`** — the shared parsers have to
live under `genesis_worker/utils/` for the framework to use them. Plugins
(comfyui) *may* import from `genesis_worker.utils`
(`test_plugin_imports_only_allowed_surfaces`), so the move is legal in both
directions.

### 1.3 Streamlit semantics that matter (streamlit 1.61.1, installed)

* `@st.dialog` is implemented as a **fragment**
  (`streamlit/elements/dialog_decorator.py` → `_fragment`). Its docstring:
  *"When a user interacts with an input widget created inside a dialog
  function, Streamlit only reruns the dialog function instead of the full
  script."*
* `st.rerun()` defaults to **`scope="app"`** — a *full* app rerun
  (`streamlit/commands/execution_control.py:140`).
* A dialog's visibility is not tracked separately: the modal exists only
  while the decorated function is called during a script run. In this app
  that happens only when the "Configure" trigger button returns `True`
  (`render_configure_panel` → `if st.button("Configure", ...): _open_configure_dialog(svc)`).
* Widget state is cleaned when a widget is not rendered in a full app run
  (`session_state._remove_stale_widgets` / `_is_stale_widget`); plain
  `st.session_state` entries written by the app are **not** cleaned.

### 1.4 Empirical reproduction (AppTest, two scripts in `/tmp`)

**Repro A — "Add row" closes the dialog** (`/tmp/repro_dialog2.py`, driver =
`render_configure_panel(svc)`):

```
run 1 (status page)   buttons: ['configure-photoprism-open-']
run 2 (dialog open)   buttons: [open, extra_env-add, extra_mounts-add, apply, apply-restart]
                       subheaders: ['Advanced','Network','Security','Storage']
run 3 (after clicking "Add Extra environment variables row")
                       buttons: ['configure-photoprism-open-']     <-- dialog GONE
                       subheaders: []                            <-- dialog GONE
```

**Repro B — the row vanishes on the next interaction** (`/tmp/repro_dialog.py`,
driver = the dialog body called directly, as the repo's own tests do):

```
run 1 (dialog open)          session rows: []
run 2 (click "Add row")      text_inputs: [... 'configure-photoprism-extra_env-k-0', '...-v-0']
                             session rows: []          <-- the added row was ALREADY dropped
run 3 (type in the key box)  text_inputs: [admin_password, pictures_dir]   <-- the row is GONE
                             session rows: []
```

Both symptoms reproduced exactly as Gen reported them. No web research was
needed — the repo and the installed Streamlit source answered everything.

---

## 2. Probable cause

Three defects compound inside `_render_env_map` / `_render_mount_map`:

**(a) The row list is used as both the render source and the persisted
value.** `_render_env_map` ends with

```python
st.session_state[rows_key] = new_rows      # new_rows = only rows with a non-empty key
```

The *same* session-state key seeds the next render
(`if rows_key not in st.session_state: … seed from current`). So the render
pass **overwrites the row list with the filtered list**. A freshly added
row has an empty key → it is filtered out → the row list is emptied in the
very pass that drew it. The next rerun renders zero rows, and the
key/value widgets are not rendered at all — the row disappears and the
dialog is back to its initial state. (Repro B, run 2 → run 3.) The same
write-back bug means the "Remove" button pops a row from a list that is
about to be rewritten from the filtered copy.

**(b) `st.rerun()` inside the dialog closes the dialog.** The "Add … row"
button handler calls `st.rerun()`, which is **app-scoped** by default. The
full app rerun re-executes the script body, where the "Configure" trigger
now returns `False` (its click state was consumed), so
`_open_configure_dialog(svc)` is never called → the modal element is not
re-created → the dialog disappears. (Repro A.) This is why Gen sees the
row only after re-opening the dialog: the appended row survived in
`st.session_state` (a plain entry, not widget state, so it is never
cleaned), but the *dialog* did not.

**(c) The row state and the widget state are two different stores.** The
key/value inputs are keyed widgets (`…-k-0`, `…-v-0`) whose values live in
widget state; the row list lives in a plain session-state entry. Once (a)
empties the list, the widgets are no longer rendered, Streamlit drops their
state, and the half-typed key is lost — exactly Gen's "click the key
field, then the value field, and the whole row disappears".

Net effect: the add-row UX cannot work inside a `@st.dialog`, because the
dialog's own execution model (fragment reruns + app-scoped `st.rerun()`)
fights a mutable row list kept in session state.

**Side issue (the alignment complaint).** The `Remove` button sits in a
third `st.columns([3, 5, 1])` cell next to two `st.text_input`s; a text
input reserves label space above the field, a button does not, so the
button sits lower than the inputs. It disappears together with the row
editor.

**The fix that follows from the brief is not "repair the row editor" — it
is "there is no row editor".** A text area has no row list: its value is
one string owned by the widget, so there is no state to mutate, no
`st.rerun()` to call, and nothing to desynchronise.

---

## 3. Approach

### 3.1 The panel: one text area per map option

`_render_env_map` and `_render_mount_map` are rewritten. Each renders a
single multi-line `st.text_area`, seeded from the option's current value,
and returns the parsed dict. The add/remove buttons, the `rows` session
key, the per-row widget keys and the `st.rerun()` calls are **deleted**.

The UX mirrors `services/comfyui/ui/runtime.py`:

```
Extra environment variables                       <- st.text_area label (spec.ui_label)
One `KEY=VALUE` per line. Matching quotes are      <- st.caption (format hint)
stripped, unquoted spaces are preserved, `#`
comments and blank lines are ignored.
┌────────────────────────────────────────┐
│ PHOTOPRISM_ORIGINALS_LABEL=hello        │      <- st.text_area (height=200)
└────────────────────────────────────────┘
`2` env var(s) parsed.                       <- st.caption (parsed count)
```

`ui_help` goes to the widget's `help=` tooltip, exactly like the scalar
widgets in the same panel.

### 3.2 The line formats

| Option | Line format | Example | Parsed to |
|---|---|---|---|
| `env_map` | `KEY=VALUE` | `PHOTOPRISM_SITE_URL=https://photos.example.com` | `{"PHOTOPRISM_SITE_URL": "https://photos.example.com"}` |
| `mount_map` | `<container path>=<host path>` | `/photoprism/cache=/srv/cache` | `{"/photoprism/cache": "/srv/cache"}` |

Both are the *same* `key=value` grammar (one mapping per line), so one
shared line parser serves both; only the post-checks differ. The mount
order is **container path first** because that is the direction of the
underlying map everywhere in the repo:

* the YAML `volumes:` block is `{container_path: host_path}`
  (`photoprism.yaml`: `/photoprism/storage: "$data_dir/storage"`);
* `spec.py::_build_mount_map_field` types it `dict[str, Path]` keyed by the
  container path;
* `loader.py` merges `extra_mounts` straight into `resolved["volumes"]`;
* the old row editor's columns were *Container path | Host path*;
* `docs/tutorials/declarative-services.md` states it as
  "container path → host path".

The alternative (docker-native `host:container`) was considered and
rejected: it needs a different separator from the env editor, needs the
parse helper to invert the pair, and breaks on host paths containing `:`.
The one wrinkle: the `ui_help` copy in 11 YAMLs says "host→container bind
mounts", which is loose phrasing for the *direction of the mount*, not the
key order. The caption above the text area states the order explicitly, so
the two do not have to agree — and the YAMLs stay untouched (no scope
growth). **Flagged for Gen in §8.**

### 3.3 The parsers move into the framework's shared leaf package

New module **`genesis_worker/utils/option_parsers.py`** (stdlib only, so it
stays a leaf under `utils/`):

| Function | Semantics |
|---|---|
| `parse_key_value_lines(raw) -> dict[str, str]` | the shared grammar: one `key=value` per line; `#` comments and blank lines skipped; lines without `=` skipped; whitespace around both sides stripped; matching surrounding quotes stripped from the value; the value is everything after the **first** `=` (so a value may contain `=`); an empty key skipped |
| `parse_extra_env(raw) -> dict[str, str]` | the env semantics: `KEY=` (empty value) is **preserved** as `""` (operators clear an inherited default) — identical to today's `parse_extra_env` |
| `parse_extra_mounts(raw) -> dict[str, str]` | the mount semantics: as above, but a line with an empty container path **or** an empty host path is skipped (mirrors the old row editor's `if c_path and h_path`) |
| `parse_extra_args(raw) -> list[str]` | unchanged shell tokeniser (moved verbatim from the comfyui plugin) |

`genesis_worker/services/comfyui/cli_args.py` is **deleted** (it would
become a pure re-export shim) and its two importers are repointed:

* `genesis_worker/services/comfyui/ui/runtime.py` →
  `from genesis_worker.utils.option_parsers import parse_extra_args, parse_extra_env`
* `genesis_worker/tests/test_comfyui_cli_args.py` → renamed
  `genesis_worker/tests/test_option_parsers.py`, importing from
  `genesis_worker.utils.option_parsers`, plus the new mount cases.

The comfyui runtime page keeps its behaviour byte-for-byte: same parser
semantics, same UX. Only the import path moves.

### 3.4 The save path is unchanged (this is the important part)

The parsed dict has exactly the shape the old row editor produced
(`dict[str, str]` for env, `dict[str, str]` for mounts — pydantic coerces
the host path to `Path` when the sidecar value is validated). So:

```
dialog Apply
  → _persist(worker, svc, scalars, maps)
      → worker.write_service_overrides(name, {"extra_env": {...}, "extra_mounts": {...}})
          → <config_dir>/services/<name>.overrides.json     (unchanged shape)
  → worker.rebuild_service(name)
      → ServiceRegistry.rebuild → load_service_spec(spec_path, ctx)
          ctx.options = Settings.options_for("services", name)  = flat overrides + sidecar
      → options model validates env_map: dict[str,str], mount_map: dict[str,Path]
      → resolved["env"]    = {**yaml env,   **extra_env}       (user wins)
      → resolved["volumes"] = {**yaml vols,  **extra_mounts}    (user wins)
  → (Apply & restart only) worker.stop_service → worker.start_service
      → DockerService.start(): container.run(env=config.extra_env,
                                              volumes={container: str(host)})
```

**No change anywhere on that path.** No new option type, no new
persistence layer, no change to the sidecar JSON, no change to the loader,
the registry, the facade or `DockerService.start()`. The compose kind keeps
working unchanged: its `extra_env` still travels through the
framework-managed env file (`utils/services/env_file.py`).

### 3.5 Widget key + seeding

* New widget key: `configure-<service>-<option>-text`
  (e.g. `configure-photoprism-extra_env-text`).
* Seeding: `if key not in st.session_state: st.session_state[key] = <rendered current value>`
  **before** the widget is created, then `st.text_area(label, key=key, …)`
  with **no** `value=` argument. Verified experimentally
  (`/tmp/repro_textarea3.py`): the widget picks up the seed, the user's
  edits survive every rerun, and `st.session_state[key]` mirrors the
  widget. Seeding from the *current* value is what keeps Apply from
  wiping the saved map (an empty text area would otherwise persist `{}`).
* The legacy `…-rows`, `…-k-{i}`, `…-v-{i}`, `…-c-{i}`, `…-h-{i}`,
  `…-add`, `…-rm-{i}` session keys become inert in live sessions. No
  migration is needed (they are session state, not persisted data).

### 3.6 What happens to the existing row-add code

Deleted outright: the `Add {label} row` / `Remove` buttons, the
`rows_key` session-state list, the per-row widget keys, the `rows.append`
/ `rows.pop` mutations and both `st.rerun()` calls inside the row editors.
The only `st.rerun()` left inside the dialog is the one in `_handle_apply`
after a successful **Apply & restart** — an app-scoped rerun that closes
the dialog, which is the intended behaviour there.

---

## 4. Files touched

| File | Change |
|---|---|
| `genesis_worker/utils/option_parsers.py` | **new** — `parse_key_value_lines`, `parse_extra_env`, `parse_extra_mounts`, `parse_extra_args` |
| `genesis_worker/utils/services/configure_panel.py` | rewrite `_render_env_map` + `_render_mount_map` as text-area editors; drop the row state, the buttons and the `st.rerun()` calls; update the module docstring and the dialog docstring (the "no draft persistence" claim) |
| `genesis_worker/services/comfyui/cli_args.py` | **deleted** (moved to `utils/option_parsers.py`) |
| `genesis_worker/services/comfyui/ui/runtime.py` | import the parsers from `genesis_worker.utils.option_parsers` (behaviour unchanged) |
| `genesis_worker/tests/test_option_parsers.py` | **renamed** from `test_comfyui_cli_args.py`; the env/args cases carry over unchanged; new mount cases added |
| `genesis_worker/tests/test_configure_panel.py` | update + extend (see §5) |
| `docs/arch/adr-059-map-options-edited-as-text.md` | **new, untracked** — the ADR draft (§6) |
| `docs/arch/adr-036-user-editable-service-config.md` | amend §8's widget table (`env_map` / `mount_map` rows) with a pointer to ADR-059 — the repo's AGENTS.md requires the committed doc to stop lying |
| `docs/tutorials/declarative-services.md` | the paragraph "The two map options (`extra_env`, `extra_mounts`) use a key/value row editor instead of scalar fields." → describe the text-area UX + the line format |
| `docs/tutorials/declarative-compose-services.md` | "The user fills the map in the **configure** panel (a key/value row editor; …)" → same update |

Not touched: the loader, the spec DSL, the sidecar helpers, `settings.py`,
the registries, the facade, `docker_service.py`, `env_file.py`, every
`_declarative/*.yaml`, and the compose tutorial's rules section.

---

## 5. QA plan

### 5.1 The repo gate (all four, from the repo root)

```
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

(`make test` is the thin wrapper around the first three; AGENTS.md names
all four as the gate.)

### 5.2 Named test files

* `genesis_worker/tests/test_option_parsers.py` — the parsers (pure unit).
* `genesis_worker/tests/test_configure_panel.py` — the panel (hermetic,
  AppTest).
* Regression sweep: `genesis_worker/tests/test_comfyui_service.py`,
  `test_comfyui_options.py`, `test_comfyui_ui_imports.py`,
  `test_plugin_boundary.py` (the utils-leaf rule and the plugin-import rule
  must still hold after the parser move), `test_yaml_loader.py`,
  `test_compose_env_file.py`, `test_declarative_specs.py`.

### 5.3 New test cases

`test_option_parsers.py` (mount cases are new; the env/args cases are
carried over unchanged):

* `test_mount_parses_container_and_host_path`
* `test_mount_skips_lines_without_equals`
* `test_mount_skips_blank_and_comment_lines`
* `test_mount_requires_both_sides` (empty container path or empty host
  path → skipped)
* `test_mount_strips_quotes_and_whitespace`
* `test_mount_value_may_contain_equals`
* `test_mount_empty_input` → `{}`

`test_configure_panel.py`:

* `test_dialog_renders_text_areas_for_map_options` — the dialog renders
  `configure-photoprism-extra_env-text` and
  `configure-photoprism-extra_mounts-text` as text areas, and **no**
  "Add … row" button exists any more.
* `test_text_area_is_seeded_from_the_saved_value` — with
  `{"extra_env": {"FOO": "bar"}}` in the sidecar, the dialog's text area
  shows `FOO=bar` (so Apply cannot wipe the saved map).
* `test_typed_env_text_persists_to_the_sidecar` — type `FOO=bar` → Apply →
  the sidecar holds `{"extra_env": {"FOO": "bar"}}`.
* `test_typed_mount_text_persists_to_the_sidecar` — type
  `/c=/h` → Apply → the sidecar holds `{"extra_mounts": {"/c": "/h"}}`.
* `test_edited_text_area_keeps_its_value_across_a_rerun` — the direct
  regression test for the reported bug: type into the text area, re-run,
  the value is still there and nothing resets the form.
* `test_apply_keeps_the_sidecar_shape` — the persisted JSON shape is
  unchanged (`{"extra_env": {...}, "extra_mounts": {...}}`).

The existing panel tests (apply / apply & restart / scoped override write /
auto-port) must keep passing untouched — the apply path is unchanged.

### 5.4 Manual QA — Gen's repro, re-run against the new dialog

1. Open a declarative service's status page (e.g. PhotoPrism) → **Configure**
   → the dialog opens.
2. The *Advanced* group shows **Extra environment variables** and **Extra
   volume mounts** as multi-line text areas, each pre-filled with the
   current values and each with a format caption + a "`N` parsed" caption.
3. There is **no** "Add … row" button — the reported interaction is gone by
   construction.
4. Type `PHOTOPRISM_TEST=1` into the env text area → the caption updates to
   "`1` env var(s) parsed" and **the dialog stays open** (this is the
   behaviour that was broken: an interaction used to close the dialog).
5. **Apply** → the sidecar
   `<config_dir>/services/photoprism.overrides.json` holds the map; the
   dialog keeps the typed text.
6. **Apply & restart** → the container restarts with the new env
   (`docker inspect photoprism --format '{{json .Config.Env}}'`).
7. Re-open the dialog → the text area shows the applied value.

---

## 6. ADR — is one warranted?

`genesis_worker/AGENTS.md`: ADRs are for decisions that *cross the
framework/plugin boundary, change a contract, introduce a new pattern, or
have multiple valid alternatives with meaningful tradeoffs*; routine bug
fixes and UI updates do not need one.

This change does three things that meet that bar:

1. It **reverses a committed decision** — ADR-036 §8's widget table
   specifies "key/value pair editor (add/remove rows)" for `env_map` and a
   "container-path / host-path pair editor" for `mount_map`. AGENTS.md:
   *"follow the user … then update the doc in the same session so it stops
   lying."*
2. It **moves a module across the framework/plugin boundary**
   (`services/comfyui/cli_args.py` → `genesis_worker/utils/option_parsers.py`)
   — the surface ADR-009 governs, and the reason the move is forced rather
   than stylistic.
3. It **establishes a new pattern for the option DSL**: map-typed options
   are edited as free-form text and parsed, with the parser living in the
   shared leaf package. Future map option types would follow it.

So: a **short ADR-059** is drafted at
`docs/arch/adr-059-map-options-edited-as-text.md`, with ADR-036 §8
annotated as amended. It was written as **Proposed** at the planning stage
— per AGENTS.md the user chooses between alternatives, and the one
genuinely open choice (the mount line order, §8) is Gen's to make; the ADR
flips to *Accepted* at implementation time, together with the ADR-036
amendment.

---

## 7. Risks

| # | Risk | Assessment / mitigation |
|---|---|---|
| 1 | **Existing saved options in the row-add format** | There is no "row-add format" on disk: the row editor always persisted a plain `dict` (`{"KEY": "VALUE"}`) into the JSON sidecar. The new parser produces the same dict → **no migration, no data loss**. Covered by `test_text_area_is_seeded_from_the_saved_value`. |
| 2 | **Backward compatibility of the option value shape** | Unchanged: `env_map` → `dict[str, str]`, `mount_map` → `dict[str, Path]` (`spec.py` untouched); the sidecar JSON shape is unchanged; the loader / registry / facade / `DockerService.start()` are untouched. |
| 3 | **Streamlit session-state keys** | The old `…-rows` / `…-k-{i}` / `…-add` / `…-rm-{i}` keys become inert in already-open worker sessions (harmless, no persisted state). The new `…-text` key is a *widget* key: it is cleaned when the widget is not rendered in a full app run, so a reopened dialog re-seeds from the persisted value. |
| 4 | **A draft typed but not applied survives a dismissal** | The widget value lives in session state until the next full app run. This is already true of every scalar widget in the panel (the `admin_password` field behaves the same), so it is not a regression — but the dialog docstring's "no draft persistence" line is inaccurate and will be corrected. |
| 5 | **Malformed lines are silently skipped** | A line without `=` is ignored (parity with `parse_extra_env` and with the comfyui runtime page). A typo is therefore invisible except through the "`N` parsed" caption. A per-line `st.warning` would be cheap; it is *not* in the reference UX, so it is out of scope unless Gen asks for it. |
| 6 | **The mount line order is a convention, not a contract** | A user who writes the two sides the other way round gets a bind mount with the paths swapped. Mitigated by an explicit caption ("`<container path>=<host path>`") next to the widget. If Gen prefers docker-native `host:container`, the change is confined to `parse_extra_mounts` + the caption (the internal map stays container→host). **Open question, §8.** |
| 7 | **The panel loses per-field validation** | The row editor at least made the two fields explicit; the text area is free-form. Accepted trade-off, matching the reference UX and ADR-041's stated stance ("the text-area form offers no validation beyond non-empty lines … acceptable"). |
| 8 | **The parser move breaks the plugin boundary** | `genesis_worker.utils` is explicitly allowed for plugins (`test_plugin_imports_only_allowed_surfaces`), and `utils/` stays a leaf (`test_utils_is_a_leaf_package` — the new module imports stdlib only). Both tests are in the gate. |
| 9 | **The comfyui runtime page regresses** | It keeps the same parser semantics; only the import path changes. `test_comfyui_ui_imports.py`, `test_comfyui_service.py` and the new `test_option_parsers.py` cover it. |
| 10 | **AppTest cannot click inside a dialog** | The repo already works around this: the dialog body is driven directly (`_open_configure_dialog(svc)`) in the tests. The new tests follow the same pattern; the manual QA in §5.4 covers the real dialog. |

---

## 8. Open question for Gen (one only)

**Mount line order.** The plan uses `<container path>=<host path>`
(container first), matching the internal map, the YAML `volumes:` block, the
old row editor's column order and the tutorial's wording — and it keeps one
`key=value` grammar for both text areas. The alternative is docker-native
`<host path>:<container path>`, which matches the loose "host→container"
phrasing in the YAML `ui_help` strings but needs a different separator and
an inverted parse. **Recommendation: container-first**, with the caption
stating the order. Changing it later is a two-line change
(`parse_extra_mounts` + the caption).

No other deviation from the brief. The brief's "drop the complex state
manipulation" is honoured: the only session-state use left in the panel is
seeding the text area's initial value (the standard Streamlit widget
pattern — the same one the reference runtime page relies on); there is no
add/remove row bookkeeping left.

---

## 9. What I could not finish

* At the planning stage nothing was implemented, committed or pushed — by
  design. See §10 for the implementation.
* Streamlit's real-browser behaviour of the text area (focus/blur commit,
  scroll position inside the modal) could not be exercised headlessly; the
  manual QA in §5.4 covers it.

---

## 10. Implementation (what landed)

The plan was implemented as written, on the same branch.

* **ADR number.** `origin/main` took ADR-054
  (`adr-054-enabled-set-convergence.md`) while the plan was being written,
  so this change's ADR is **ADR-059** (`docs/arch/adr-059-map-options-edited-as-text.md`),
  and the plan itself is committed as
  `docs/arch/plans/plan-059-map-options-edited-as-text.md`. Nothing else
  changed because of the renumbering.
* **Mount line order.** The plan's recommendation (container path first)
  was implemented: `<container path>=<host path>`, stated in the caption
  above the text area. The open question of §8 therefore remains open for
  Gen — reversing it is a two-line change (`parse_extra_mounts` + the
  caption).
* **Files.** Exactly the table of §4, plus this plan document (the ADR
  links to it, per the repo convention) and the ADR-059 rename.
* **Deviations.** None in behaviour. The one wording change: the parser
  strips the surrounding quotes from the *value* only — a quoted key keeps
  its quotes (the plan's grammar says "matching surrounding quotes are
  stripped from the value").
* **Gate.** `uv run pytest -q` (1747 passed), `uv run pyright` (0 errors),
  `uv run ruff check genesis_worker` (all checks passed) and
  `uv run ruff format --check genesis_worker` (238 files already
  formatted) all pass on the branch.
