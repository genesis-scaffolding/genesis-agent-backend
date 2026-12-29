# ADR-060: Hide unsupported thinking levels with explicit `null` in `thinkingLevelMap`

## Title

The pi config exporter hides unsupported thinking levels with an explicit
`null` value in `thinkingLevelMap`, and emits no map at all when a model's
reasoning-effort vocabulary is unrecorded.

## Status

Accepted. Implemented on `se/t-ucqdbl-worker-catalog-cache`.

## Plan

[`docs/arch/plans/plan-060-worker-catalog-cache.md`](plans/plan-060-worker-catalog-cache.md)

## Context

`genesis_worker/services/llama_swap/export_pi_config.py` builds pi's
`thinkingLevelMap` from the entry's recorded `reasoning_effort` vocabulary
(recipe or override), falling back to `DEFAULT_REASONING_VOCABULARY =
("off", "low", "high", "xhigh")` when nothing was recorded. When the
vocabulary contained no off-word (`none`/`off`/`minimal`), `_thinking_level_map`
returned `None` — no map at all — so a model with no off state (e.g. the
Muse Glimmer `.rad`, whose template accepts no off-word and returns a
4xx for one) exported no thinking-level metadata.

That guard was safe only by accident, and only for `off`. Pi's behaviour
for a missing `thinkingLevelMap` key was the open question this ADR
settles. Verified against the installed pi source (pi-coding-agent
1.12.0, `@earendil-works/pi-ai`):

- `getSupportedThinkingLevels` (`dist/models.js`) hides a level only when
  the map value is explicitly `null`. An absent key is treated as
  supported for every level except `xhigh`/`max`, which are opt-in.
- The `openai-completions` request builder sends
  `thinkingLevelMap?.[level] ?? options.reasoningEffort` — an absent key
  falls back to the raw pi level name (`"minimal"`, `"low"`, …), which is
  exactly the value a no-off-word template rejects.
- `off` is the one exception: `streamSimple` converts a clamped `off`
  into an absent `reasoningEffort`, and the no-effort branch sends
  `reasoning_effort` only when `thinkingLevelMap?.off` is a string. So
  `off` was safe with no map; `minimal` was not.
- The schema (`ThinkingLevelMapSchema`) accepts `string | null` per key,
  and pi's own bundled provider data (e.g. `kimi-coding.json`,
  `meta.json`) uses `null` for every unsupported level. `null` is the
  idiom, not an omission.

So "omit the key" and "hide the level" are different things in pi, and
the exporter's current no-map guard neither hides `minimal` nor exports
the levels the model does accept.

A second hazard: the default vocabulary contains `off`. Any reasoning
model with no recorded vocabulary (e.g. the Glimmer `iqr5-6` override,
which records no `reasoning_effort`) received a map asserting an off-word
the template may not have. The default cannot be "assume an off-word
exists".

## Decision

We will emit an explicit map for every reasoning model with a recorded
vocabulary, covering all six pi ladder keys (`off`, `minimal`, `low`,
`medium`, `high`, `xhigh`), and no map when the vocabulary is unrecorded.

### 1. Recorded vocabulary: explicit map, `null` for unsupported

`_thinking_level_map` builds the map from the recorded vocabulary:

- `off` and `minimal` resolve to the vocabulary's off-word
  (`none`/`off`/`minimal`, in that preference order) when one exists;
  otherwise both are `null`.
- `low`, `high`, `xhigh` are the level name when present in the
  vocabulary, else `null`.
- `medium` interpolates to `high` when `high` is in the vocabulary and
  `medium` is not; a raw `medium` in the vocabulary is never emitted
  (unchanged rule); otherwise `medium` is `null`.
- `max` is never emitted (unchanged rule; pi offers it only when mapped
  to a string).

Every ladder key is always present, so pi's `getSupportedThinkingLevels`
offers exactly the levels the template accepts, and the wire never
carries a raw fallback name for a level the model rejects.

### 2. Unrecorded vocabulary: no map, no guess

When `cfg.reasoning_effort` is empty, the exporter emits no
`thinkingLevelMap`. `DEFAULT_REASONING_VOCABULARY` is removed. The
exporter never guesses an off-word (or any level) for a model whose
vocabulary was not recorded; the operator records it (recipe or
override), and the config editor's provenance badge distinguishes
"unrecorded" from "recorded".

### 3. No clamping

`off`/`minimal` are never mapped to `low` or any other accepted level.
A hidden level is hidden; the map describes what the model accepts and
nothing more.

## Consequences

**Positive**

- No-off-word models (Glimmer) export the levels they accept
  (`low`/`medium`/`high`/`xhigh`) with `off`/`minimal` hidden, so pi
  neither offers nor sends an off-word — no 4xx, no lost capability.
- The export no longer asserts an off-word for unrecorded models; the
  iqr5-6 hazard class is closed at the exporter, not by luck.
- The map shape matches pi's own bundled data, so a reader of
  `models.json` sees the same idiom pi authors use.

**Negative**

- Unrecorded models get no map, so pi offers `off` through `high` and
  sends raw level names. This is today's behaviour for such models and
  is unchanged, but it means a new model needs its vocabulary recorded
  before its levels are safe — the same manual step that produced the
  iqr5-6 gap. The config editor badge makes the gap visible.
- The `len(mapping) > 2` inertness guard disappears: a recorded
  vocabulary of only `["none"]` now exports a map with `off`/`minimal`
  mapped and everything else `null`. That is correct, but it is a
  behaviour change for degenerate vocabularies.

**Neutral**

- `reasoning_effort` resolution in `generate_config.py` (override >
  recipe > default-recipe for llama-server; override > recipe for
  radiance) is unchanged; this ADR touches only the exporter's reading
  of the resolved value.
- The admin (genesis-infrastructure-toolkit) is a verbatim pass-through
  and needs no change.