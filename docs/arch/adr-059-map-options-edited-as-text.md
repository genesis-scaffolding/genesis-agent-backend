# ADR-059: Map-typed options are edited as text, not as key/value rows

## Title

Map-typed declarative options (`env_map`, `mount_map`) are edited in one
multi-line text area per option and parsed by shared helpers that live in
`genesis_worker/utils` — replacing the configure panel's add-row /
remove-row editors.

## Status

Accepted. (ADR-036 §8 is amended by this ADR; the plan is
[`docs/arch/plans/plan-059-map-options-edited-as-text.md`](../plans/plan-059-map-options-edited-as-text.md).)

## Context

ADR-036 §8 specified the widget per option type, and for the two map types
it specified a row editor:

| Field type | Widget |
|---|---|
| `env_map` | key/value pair editor (add/remove rows) |
| `mount_map` | container-path / host-path pair editor |

The implementation (`genesis_worker/utils/services/configure_panel.py`)
kept the row list in `st.session_state`, mutated it with an
`Add {label} row` button and a per-row `Remove` button, and called
`st.rerun()` after each mutation.

That state machine does not survive `@st.dialog`'s execution model:

1. **The render pass overwrites the row list.** The editor ended with
   `st.session_state[rows_key] = new_rows`, where `new_rows` was the
   *filtered* list (rows with a non-empty key). The same key seeded the
   next render, so a freshly added (empty) row was dropped in the very pass
   that drew it; the next rerun rendered zero rows and the key/value
   widgets were never rendered again — the row and the half-typed key were
   gone.
2. **`st.rerun()` closes the dialog.** `@st.dialog` is a fragment; the
   dialog exists only while the decorated function is called during a
   script run, and this app calls it only when the "Configure" trigger
   returns `True`. `st.rerun()` is app-scoped by default, so the full app
   rerun re-ran the script body, the trigger returned `False`, and the
   modal was never re-created — clicking "Add row" closed the dialog.

The observable result (reported by the user, reproduced with AppTest):
clicking "Add row" closes the dialog; re-opening shows the row; typing in
the key field and then clicking the value field makes the row vanish and
the dialog revert to its initial state.

The row editor also mixes two stores — a plain session-state list (the
rows) and keyed widgets (the inputs) — which is what lets the two
desynchronise.

Meanwhile the ComfyUI plugin had already solved the same problem for the
same kind of data: its Runtime page edits `extra_env` in a multi-line text
area, one `KEY=VALUE` per line, parsed by `parse_extra_env`. That page has
no row state, no add/remove buttons and no `st.rerun()`, so it has nothing
to desynchronise.

### Forces

- **The framework cannot import the plugin's parsers.** The configure panel
  lives under `genesis_worker/utils/`, which is a leaf package
  (`test_utils_is_a_leaf_package`): it may not import a module under
  `genesis_worker/services/`. The shared parsers must therefore live in
  `genesis_worker/utils/` — the surface ADR-009 already sanctions for
  helpers used by both sides.
- **The persisted value shape must not change.** The sidecar at
  `<config_dir>/services/<name>.overrides.json` already stores
  `extra_env` / `extra_mounts` as plain JSON objects. The loader, the
  registry rebuild, the facade and `DockerService.start()` are all built
  around that shape and must keep working.
- **A free-form editor is the honest affordance for a free-form map.**
  `extra_env` is the "long tail" of upstream env vars; `extra_mounts` is
  an open-ended set of bind mounts. A fixed pair of columns per row
  misrepresents that.
- **Losing per-field validation is acceptable** (ADR-041 took the same
  stance for the ComfyUI flags editor): a typo surfaces at container
  start, and the panel shows the parsed count so a dropped line is
  visible.

## Decision

We will edit map-typed options in a single multi-line text area per
option, parsed by shared helpers, and we will delete the row editor.

### 1. One text area per map option

`env_map` and `mount_map` options render one `st.text_area`, seeded from
the option's current value, plus a caption describing the line format and
a caption reporting how many entries were parsed. The add/remove buttons,
the row list in session state and the `st.rerun()` calls inside the
editors are removed.

The panel's other widgets (scalars, lists) are unchanged.

### 2. One line format for both map types

Both editors use the same grammar — one `key=value` mapping per line:

- `#` comments and blank lines are ignored;
- a line without `=` is ignored;
- whitespace around both sides is stripped;
- matching surrounding quotes are stripped from the value;
- the value is everything after the **first** `=`, so a value may contain
  `=`;
- an empty key is ignored;
- `env_map` keeps an empty value (`KEY=` → `""`), because operators use it
  to clear an inherited default;
- `mount_map` requires both sides — an empty container path or an empty
  host path is ignored.

`mount_map` writes the **container path first** (`<container path>=<host
path>`), matching the direction of the underlying map everywhere: the
YAML `volumes:` block (`{container_path: host_path}`), the option type
(`dict[str, Path]` keyed by container path), the loader's merge into
`resolved["volumes"]`, and the row editor's column order it replaces.

### 3. The parsers live in `genesis_worker/utils/`

New module `genesis_worker/utils/option_parsers.py` holds
`parse_key_value_lines`, `parse_extra_env`, `parse_extra_mounts` and
`parse_extra_args` (stdlib only, so `utils/` stays a leaf).
`genesis_worker/services/comfyui/cli_args.py` is deleted; the ComfyUI
Runtime page imports the parsers from `genesis_worker.utils.option_parsers`
with unchanged behaviour.

### 4. The persisted shape is unchanged

The parsed map is exactly what the row editor persisted: `dict[str, str]`
for `env_map`, `dict[str, str]` for `mount_map` (pydantic coerces the host
path to `Path` when the sidecar value is validated). The sidecar JSON, the
loader merge, the registry rebuild and the container start are untouched.

### 5. ADR-036 §8 is amended

The `env_map` / `mount_map` rows of ADR-036's widget table are superseded
by this ADR; the rest of ADR-036 stands.

## Consequences

**Positive**

- The dialog's add-row interaction cannot break: there is no row state to
  mutate, no `st.rerun()` inside a fragment, and nothing to desynchronise.
- One editing model for the whole panel and for the ComfyUI Runtime page:
  free-form text in, a map out.
- The parsers are shared, unit-tested in one place, and reachable from
  both the framework and plugins without breaking ADR-009.
- The persisted data and the whole apply → rebuild → start path are
  unchanged, so no migration and no behaviour change for existing
  services.

**Negative**

- Per-field editing is gone: a map entry is now a line of text, and a
  malformed line is silently ignored. The "`N` parsed" caption is the only
  signal that a line did not land.
- The mount line order is a convention the user must learn. The caption
  states it explicitly, but a user who writes the two sides the other way
  round gets a bind mount with the paths swapped.
- The panel's text editors hold their value in the widget's session state
  until the next full app run, so a typed-but-unapplied draft can survive
  a dialog dismissal. This was already true of the panel's scalar widgets.

**Neutral**

- The ComfyUI Runtime page is unaffected apart from its import path.
- The old session-state keys of the row editor (`…-rows`, `…-k-{i}`,
  `…-add`, `…-rm-{i}`) become inert in already-open worker sessions. They
  were never persisted.
- ADR-036's widget table is amended rather than rewritten; the rest of
  ADR-036 (persistence layers, apply semantics, the sidecar) stands.

## Plan

[`docs/arch/plans/plan-059-map-options-edited-as-text.md`](../plans/plan-059-map-options-edited-as-text.md)
— the file-by-file steps, the test names and the QA gate.
