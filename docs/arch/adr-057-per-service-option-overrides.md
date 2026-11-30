# ADR-057: A service's option overrides live in the service's own file

## Title

A service's option overrides — scalars and maps alike — live in that
service's own override file, `<config_dir>/services/<name>.overrides.json`;
the flat `user-overrides.env` is for instance-wide settings.

## Status

Proposed. Task `t-5wcd53` (sidecar-reread). Plan:
[`docs/arch/plans/plan-057-per-service-option-overrides.md`](../plans/plan-057-per-service-option-overrides.md).

This ADR folds in the branch's earlier `adr-053-service-options-resync-on-start.md`
(the "sidecar is authoritative at start time" decision). That document was
never landed on `main` — `main` took 053 for the compose ADR — so this is a
rename, not a supersession. The mechanism it described (decisions 6 and 7
below) is unchanged.

## Context

A declarative service's options live in two files: the flat
`<config_dir>/user-overrides.env` (ADR-034) and the per-service JSON
sidecar `<config_dir>/services/<name>.overrides.json` (ADR-036). ADR-036
split them by option *type*: the map types (`env_map`, `extra_mounts`) in
the sidecar, everything else in the flat file under
`GENESIS_SERVICES__<NAME>__<OPTION>`.

That split was a **format** decision (dotenv cannot carry a nested dict)
plus a **backward-compatibility** decision (the scalars were already there
before the Configure panel existed, read through ADR-035's `$options.X`
flow). ADR-036 said so itself: *"Putting scalars in the sidecar too would
be cleaner but breaks the Settings page's flat-key UI."* The two-files-
per-service wart was recorded as a known Negative consequence.

The split had a cost nobody had measured: the two halves had different
**lifetimes**. The sidecar was read from disk on every option-slice read;
the flat half was a **snapshot** taken when the `Settings` object was
constructed, because pydantic-settings reads the env layers (the override
file included) once. So the panel wrote the operator's scalar edits to a
file that the rebuild could not see, and the value never reached the
service instance, the container or the form — while the panel reported
success. Observed on 2026-11-29 on the omarchy box (Kavita's timezone);
the same gap also defeated the panel's own "assign automatically" un-pin.

The user's position on 2026-11-30: *"I expect the `<config_dir>/
user-overrides.env` to be for the settings relevant to the entire genesis
agent backend instance … If I'm overriding or changing configs of kavitas,
I would expect that to go to kavitas' specific override."* That is the
cleaner option ADR-036 named and did not take.

The same gap had a second face, reported on 2026-11-16 (task `t-5wcd53`):
editing the sidecar by hand and then issuing a plain restart
(`POST /v1/services/<name>/restart` with no body) was a silent no-op,
because the start path returned the cached service instance and never
re-read the file. The fix for that — treat the on-disk options as
authoritative and the in-memory instance as a cache of them — is kept here
(decision 6).

## Decision

We will treat **`<config_dir>/services/<name>.overrides.json` as the
service's own override file** — the only file the Configure panel writes a
service's configuration to — and keep the flat `user-overrides.env` for
instance-wide settings.

1. The Configure panel writes **every** option of the service — scalars
   and maps — into the service's own file, keyed by the option name.
2. The panel removes the per-service scalar keys it used to own in the
   flat file when it applies, so the values move rather than linger; the
   effective value the form shows is written to the sidecar first, so the
   move is value-preserving.
3. The panel replaces only the options it renders; keys it does not
   render (an orchestrator-pushed option, ADR-046) are preserved, so the
   panel can still *remove* an option it renders.
4. The flat layer stays a **read** path: `Settings.options_for` keeps
   merging `{**flat, **sidecar}`, so hand-written flat keys still work and
   the sidecar wins where both exist. The framework stops *writing*
   per-service keys to the flat file.
5. The Configure form seeds from the instance and is overlaid with the
   **live** sidecar, so it shows what the service will run with and an
   Apply does not overwrite an out-of-band edit.
6. The on-disk option state is authoritative and the in-memory service
   instance is a cache of it: a start re-reads the disk and rebuilds the
   instance when the two disagree. The sidecar is read live, so this
   mechanism is now load-bearing for the panel's path too — the panel's
   write is seen by the next start, and a direct sidecar edit is honoured
   by a plain restart.
7. The flat layer's construction-time snapshot is re-resolved on the
   operator-visible action paths (a start, a rebuild), so the legacy flat
   keys are honoured and the panel's auto-port un-pin takes effect. The
   auto-port control itself is chosen by the **spec** (the YAML declares an
   auto-port), not by the current value, so the ownership checkbox stays
   reachable in both directions — a pinned port renders it unticked, and the
   operator can hand the port back to the framework.
8. The persistence formats, the file paths, the merge order and the
   sidecar's precedence are unchanged.

We will **not** add a file watcher, cross-process IPC, a new endpoint, or a
"reload the worker" mechanism; we will **not** stop reading the flat
layer; and we will **not** move the option *schema* out of the YAML.

## Consequences

**Positive:**

- The Configure panel's Apply & restart applies what the operator typed:
  the value reaches the service instance, the container's env and the form.
- One file per service. The "two persistence files per service" wart is
  gone.
- The values keep their types: the flat layer's JSON-ish decoding turned
  the string "2024" into the int 2024, which then failed a string-typed
  option; the sidecar carries JSON-native types.
- The form shows what the service will run with, and an Apply no longer
  overwrites an out-of-band edit.
- A direct sidecar edit takes effect on the next plain start or restart.

**Negative:**

- The Settings page's "Extra overrides" textarea can no longer set a
  per-service option for a service the panel has configured: the sidecar
  wins on key collisions. That is the cost ADR-036 named when it chose the
  flat layer — and it matches ADR-034's own scope ("the Settings page
  exposes framework knobs only; service-specific knobs stay on each
  service's own page").
- Hand-written `GENESIS_SERVICES__*` keys in the flat file are shadowed
  once the panel has written the same option to the sidecar.
- A start or a rebuild now performs one extra `Settings` construction
  (≈0.7 ms) to re-resolve the legacy flat layer.

**Neutral:**

- The API wire shape is unchanged; the API stays read-only (ADR-033).
- Python services are unaffected: they have no Configure panel and their
  own pages already write the sidecar.
- The option schema stays in the YAML; the YAML author owns the types and
  defaults.

## Plan

[`docs/arch/plans/plan-057-per-service-option-overrides.md`](../plans/plan-057-per-service-option-overrides.md)
