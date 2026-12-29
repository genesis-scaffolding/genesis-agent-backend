# Plan: worker catalog cache staleness + no-off-word thinking-level maps

Task: `t-ucqdbl-worker-catalog-cache` (branch `se/t-ucqdbl-worker-catalog-cache`,
HEAD `5b0bffb`, synced with `origin/main` — already up to date, no conflicts).
Repo: `genesis-agent-backend` (worktree
`/home/gentran/Documents/worktrees/t-ucqdbl-worker-catalog-cache/genesis-agent-backend`).
Stage: investigation + plan only. Nothing implemented, no commits, nothing pushed.

## 1. Investigation findings

### 1.1 Part 1 — stale catalog cache: report verified, with corrections

Confirmed against the code at HEAD:

- `GenesisWorker.catalog()` (`genesis_worker/facade.py:368-382`) returns
  `self._catalog_cache` whenever set; the persisted file is consulted
  only on the first call after process start. No TTL, no mtime check,
  no hash comparison. Cache is set at `facade.py:97` (initially `None`),
  invalidated only by `rescan_catalog()` (`facade.py:363-366`) and by
  settings reload (`facade.py:236`).
- `CatalogService.rescan()` (`genesis_worker/catalog.py:34-64`) skips
  the rewrite when `content_hash` matches (`catalog.py:51-60`), so the
  persisted file's mtime only moves when content actually changes.
  `save_catalog` (`genesis_worker/utils/catalog_io.py:39-59`) also
  text-diff-skips and writes atomically via temp file + `os.replace`.
- `load_catalog` (`catalog_io.py:20-32`) returns `None` on any failure
  (missing file, malformed JSON, schema mismatch) — the safe fallback
  primitive for a reload attempt.
- All three API routes in `genesis_worker/api/routes/catalog.py`
  (`:12-13`, `:17-18`, `:30-31`) only call `worker.catalog()`; there is
  no rescan route. The API holds a module-level singleton
  `GenesisWorker` (`genesis_worker/api/deps.py:26-35`), separate from
  the Streamlit process's instance. UI auto-refresh / Rescan calls
  `worker.rescan_catalog()` (`genesis_worker/ui/catalog.py:16-26`, `:93`),
  which writes the disk file but only warms the UI process's cache.
- Consumers of `catalog()` beyond the API: `delete_model`
  (`facade.py:392`), `regenerate_config` (`facade.py:471`) — both are
  served by the same cache, so a revalidation fix benefits them too.

Corrections / refinements to the report:

- The report said the cache is "set once, at `facade.py:97`" — `:97` is
  the initial `None`; the cache is set on first `catalog()` call. Minor,
  immaterial.
- The report's Option B caveat (1) ("a rescan that only changes
  `generated_at` would rewrite only when the hash differs") is correct
  and stronger than stated: `rescan()` returns the *persisted*
  `generated_at` when the hash matches, and `save_catalog` skips
  identical text, so a no-change rescan leaves the file byte- and
  mtime-identical. Mtime comparison is therefore reliable, not just
  "probably".
- The report did not note that `delete_model` (`facade.py:383-405`) has
  its own write path to `catalog.json` (`save_catalog` at `:405`) —
  another writer the API process must track, and one that also bypasses
  the cache. The mtime check covers it automatically; a hash-only
  comparison would too, but mtime is simpler and sufficient.

### 1.2 Part 2 — reasoning maps: report verified; open question RESOLVED

Confirmed:

- `_thinking_level_map` (`genesis_worker/services/llama_swap/export_pi_config.py:152-175`):
  default vocabulary `("off", "low", "high", "xhigh")` at `:41`,
  applied when `cfg.reasoning_effort` is empty (`:163-164`); returns
  `None` when no off-word (`:165-169`); `len(mapping) > 2` inertness
  guard at `:175`. `_reasoning` gate at `:152-153` (non-reasoning models
  get no map).
- `reasoning_effort` resolution: llama-server path
  `ovr.get("reasoning_effort", recipe.reasoning_effort)` with
  default-recipe fallback (`generate_config.py:557-560`); radiance path
  `overrides.get("reasoning_effort", recipe.reasoning_effort)`,
  no default-recipe layer, unset stays `None` (`generate_config.py:769-772`).
- `radiance-qwen` recipe records `reasoning_effort: [none, minimal, low, high, xhigh]`
  (`data/recipes.yaml:500`).
- Existing tests pin current behaviour, including
  `test_thinking_level_map_default_vocabulary_when_unrecorded` and
  `test_thinking_level_map_absent_without_off_word`
  (`genesis_worker/tests/test_agent_export.py:315-363`) — both will
  change under this plan.

**Open design question — resolved from installed pi source, not left open.**

Evidence (pi-coding-agent 1.12.0 / `@earendil-works/pi-ai`, on this
machine at `~/.npm/_npx/2453649666e7772c/node_modules/@earendil-works/`):

- `getSupportedThinkingLevels` (`pi-ai/dist/models.js:736-747`) hides a
  level **only when the map value is explicitly `null`**. An absent key
  is treated as supported for `off`/`minimal`/`low`/`medium`/`high`;
  `xhigh`/`max` are opt-in (offered only when mapped to a string).
- The `openai-completions` request builder sends
  `thinkingLevelMap?.[level] ?? options.reasoningEffort`
  (`pi-ai/dist/api/openai-completions.js:580`, `:653-655`) — an absent
  key falls back to the raw pi level name (`"minimal"`, …), the exact
  value a no-off-word template rejects. Omission is **unsafe**.
- `off` is special-cased: `streamSimple` converts a clamped `off` into
  an absent `reasoningEffort` (`openai-completions.js:464-465`), and the
  no-effort branch sends `reasoning_effort` only when
  `thinkingLevelMap?.off` is a string (`:657-662`). So the current
  no-map guard was safe for `off` but not for `minimal`.
- Schema (`pi-ai/dist/providers/model-schema.js:12-23`): values are
  `string | null`; docs (`/usr/lib/pi-coding-agent/docs/models.md:114-126`)
  state: "A string is sent to the provider, and `null` hides the level.
  Levels left out use the provider's default value for `off` through
  `high`." Pi's own bundled provider data (e.g. `kimi-coding.json`,
  `meta.json`) uses `null` for every unsupported level.

**Conclusion: option (a) as literally stated (omit the key) is rejected —
it is unsafe. The safe form of (a) is explicit `null` for unsupported
levels.** This is adopted in the ADR written with this plan
(`docs/arch/adr-060-thinking-level-map-null-hiding.md`, Proposed,
uncommitted). The residual unknown is only whether Glimmer's template
accepts no off-word at all (user-supplied fact, not probed); the
exporter change is correct under either answer, since `null`-hiding
only ever hides levels the recorded vocabulary lacks.

## 2. Goal

1. The worker API serves the persisted catalog's current contents
   without a process restart, while keeping the in-memory cache for the
   common no-change case.
2. The pi exporter never hands pi an off-word mapping for a model whose
   recorded vocabulary has no off-word, still exports the levels that
   exist, and never guesses a vocabulary for unrecorded models.

## 3. Approach

### Part 1 — mtime re-validation in `GenesisWorker.catalog()` (Option B, kept)

Assessed against the actual code: Option B is kept, with one refinement.
`rescan()`'s hash-stability + `save_catalog`'s text-diff skip make the
persisted file's mtime a faithful "content changed" signal, and
`load_catalog`'s `None`-on-failure contract gives the mid-write /
corruption fallback for free. A `content_hash` comparison would need a
full file read and parse on every call; mtime needs one `stat()`.

Implementation sketch (implementation stage, not this stage):

- Track the persisted file's mtime alongside the cache:
  `self._catalog_cache_mtime: float | None = None` next to
  `self._catalog_cache` (`facade.py:97`).
- In `catalog()`: when the cache is set, `stat()` the catalog path
  (`self._settings.paths.state_dir / "catalog.json"`). If the mtime
  differs from the recorded one, attempt `load_catalog`. On success,
  replace the cache and record the new mtime; on `None` (mid-write,
  corrupt, deleted), keep the existing cache and leave the recorded
  mtime unchanged (so the next call retries). If `stat()` itself raises
  (file deleted), keep the cache.
- Record the mtime on every path that sets the cache: initial load,
  initial `rescan()` fallback, and `rescan_catalog()`. Reset it to
  `None` alongside `_catalog_cache = None` in settings reload
  (`facade.py:236`).
- Use `st_mtime_ns` (integer, no float rounding) for the comparison.
- Consideration: `catalog()` is called on every API catalog request and
  by `delete_model` / `regenerate_config`. One `stat()` per call is
  negligible; do not add a TTL on top — mtime is the authority, not a
  timer.
- Edge case: a rescan that produces identical content does not move
  mtime, so no spurious reload. A rescan in the *same* process via
  `rescan_catalog()` updates the cache directly and refreshes the
  recorded mtime, so the next `catalog()` does not reload redundantly.
- Out of scope: Option A (`POST /v1/catalog/rescan`) — a follow-up, not
  this fix; it forces a vault walk, which is not what failed. Note it
  in the plan/ADR consequences as deferred, do not build it here.

### Part 2 — exporter: explicit `null` hiding; no default vocabulary

Per ADR-060 (written, Proposed, uncommitted):

- Rewrite `_thinking_level_map` (`export_pi_config.py:152-175`) to
  always emit all six ladder keys (`off`, `minimal`, `low`, `medium`,
  `high`, `xhigh`) when the model is reasoning **and a vocabulary was
  recorded**:
  - `off`/`minimal` → the vocabulary's off-word (`none` > `off` >
    `minimal` preference, as today) or `null` when none exists.
  - `low`/`high`/`xhigh` → the level name when in the vocabulary, else
    `null`.
  - `medium` → `"high"` when `high` is in the vocabulary and `medium`
    is not; `null` otherwise. Raw `medium` is never emitted (unchanged).
  - `max` is never emitted (unchanged).
  - The `len(mapping) > 2` inertness guard is removed; a recorded
    vocabulary always yields a map, even a degenerate one.
- When `cfg.reasoning_effort` is empty, return `None` (no map).
  Delete `DEFAULT_REASONING_VOCABULARY` and the `__all__` export, and
  update the module docstring (`export_pi_config.py:8-12`) and the
  stale comment at `:38-41`.
- No clamping of `off`/`minimal` to `low` (option b rejected).
- No new marker field (option c rejected): `null` is pi's native
  idiom, and the "unrecorded" state is already surfaced by the config
  editor's provenance badge (`ui/config_editor.py:90-103`, which reads
  `cfg.provenance["reasoning_effort"]`).
- `generate_config.py` resolution is unchanged. `data/recipes.yaml`
  unchanged — the `radiance-qwen` vocabulary already records an
  off-word; Glimmer's `iqr5-6` gets a map only once its override records
  a vocabulary (operator action, surfaced by the badge).

## 4. Files / areas touched (implementation stage)

- `genesis_worker/facade.py` — `catalog()` mtime re-validation;
  `_catalog_cache_mtime` tracking; `rescan_catalog()` and settings
  reload (`facade.py:236`) record/reset.
- `genesis_worker/services/llama_swap/export_pi_config.py` —
  `_thinking_level_map` rewrite; remove `DEFAULT_REASONING_VOCABULARY`;
  docstring/comment updates.
- `genesis_worker/tests/test_facade.py` — new invalidation tests
  (extends the existing `test_facade_catalog_persists_across_instances`
  pattern at `:225-241`).
- `genesis_worker/tests/test_api.py` — integration test: GET
  `/v1/catalog`, rewrite the fixture `catalog.json`, GET again, assert
  the new contents without restart.
- `genesis_worker/tests/test_agent_export.py` — rewrite the two
  default/no-off-word tests; add null-hiding tests (see QA).
- `docs/arch/adr-060-thinking-level-map-null-hiding.md` — written
  (Proposed, uncommitted). Move to `Accepted` only at implementation
  approval, per `AGENTS.md` ADR flow.
- `docs/arch/plans/plan-060-*.md` — copy of this plan at
  implementation approval (ADR currently points at `/tmp`).

Not touched: `genesis_worker/catalog.py`, `utils/catalog_io.py` (no
change needed — primitives already correct), `api/routes/catalog.py`
(no new route), `generate_config.py`, `recipes.py`, `data/recipes.yaml`,
`ui/catalog.py`, the admin (verbatim pass-through).

## 5. QA plan

Exact commands (repo `AGENTS.md` gate — all four must pass):

```sh
cd /home/gentran/Documents/worktrees/t-ucqdbl-worker-catalog-cache/genesis-agent-backend
uv run ruff check --fix genesis_worker
uv run ruff format genesis_worker
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

New / changed tests:

**Part 1 — cache invalidation (`test_facade.py`, `test_api.py`)**

1. `test_catalog_picks_up_rewritten_persisted_file`: build a worker on
   a `tmp_path` state dir, call `catalog()` (cache warm), rewrite
   `state_dir/catalog.json` with a different `content_hash` / entries
   and a newer mtime (simulating a UI rescan via `save_catalog`), call
   `catalog()` again and assert the new entries are returned with no
   restart and no explicit rescan.
2. `test_catalog_keeps_cache_when_file_unchanged`: warm the cache,
   call `catalog()` again without touching the file, assert the same
   object is returned (no reload — e.g. assert identity or that a
   monkeypatched `load_catalog` is not called).
3. `test_catalog_falls_back_to_cache_on_corrupt_file`: warm the cache,
   corrupt `catalog.json` (invalid JSON), assert `catalog()` still
   returns the cached catalog instead of raising, and that a subsequent
   valid rewrite is picked up.
4. API integration (`test_api.py`, using the existing hermetic
   `worker`/`client` fixtures): GET `/v1/catalog`, rewrite the fixture
   file, GET again, assert the second response reflects the new file —
   same `TestClient`, no process restart.
5. `test_rescan_catalog_refreshes_mtime`: after `rescan_catalog()`,
   `catalog()` does not reload from disk (identity / no `load_catalog`
   call), i.e. the self-rescan path stays cheap.

**Part 2 — exporter (`test_agent_export.py`)**

1. `test_thinking_level_map_hides_off_without_off_word`: vocabulary
   `["low", "medium", "high", "xhigh"]` (the `iq4r-qad` shape) →
   `{"off": None, "minimal": None, "low": "low", "medium": "high",
   "high": "high", "xhigh": "xhigh"}`.
2. `test_thinking_level_map_null_for_absent_levels`: vocabulary
   `["none", "low"]` → `off`/`minimal` → `"none"`, `low` → `"low"`,
   `medium`/`high`/`xhigh` → `None`.
3. `test_thinking_level_map_absent_when_unrecorded`: no
   `reasoning_effort` → no `thinkingLevelMap` key at all (replaces
   `test_thinking_level_map_default_vocabulary_when_unrecorded`).
4. `test_thinking_level_map_absent_without_off_word` is replaced by
   the null-hiding test above (it currently asserts `None`).
5. Existing tests that must keep passing unchanged:
   `test_thinking_level_map_from_recorded_vocabulary`,
   `test_thinking_level_map_interpolates_medium_to_high`,
   `test_thinking_level_map_never_emits_raw_medium`,
   `test_thinking_level_map_never_emits_max`,
   `test_thinking_level_map_off_word_detection`, and the two
   non-reasoning absence tests.

**Manual / live verification (after implementation, on archdesktop):**
download-triggered UI rescan, then `GET /v1/catalog` and the
`models.json` artefact from the still-running API process show the new
entry; the Glimmer `iqr5-6` export carries `off`/`minimal: null` once
its override records a vocabulary, and no `thinkingLevelMap` before
that.

## 6. Risks

- **mtime granularity / same-nanosecond writes.** Two writes in the
  same `st_mtime_ns` tick would be missed; practically impossible here
  (rescan takes a full vault walk), and `st_mtime_ns` is the finest
  available. Accept.
- **Clock skew across filesystems.** The file is local to the worker
  host; no cross-machine comparison. Accept.
- **Mid-write read.** `save_catalog` is atomic (`os.replace`), so a
  reader never sees a partial file; `load_catalog` returning `None` is
  a second safety net. Accept.
- **Pi version drift.** The `null`-hiding semantics were verified on
  pi-coding-agent 1.12.0 (`/usr/lib/pi-coding-agent` is 1.11.0 — the
  `models.md` docs there already describe the same `null` idiom).
  Record the verified version in the ADR; re-check if pi changes the
  semantics upstream.
- **Unrecorded models lose their map.** Pi then offers `off`–`high`
  and sends raw names — today's behaviour, unchanged, but the
  `iqr5-6` hazard persists until the operator records a vocabulary.
  Mitigation is the config-editor badge, not exporter guessing.
- **Scope.** No new API surface, no admin change, no `catalog.py` /
  `catalog_io.py` changes. The only behaviour change visible outside
  the worker is the shape of `thinkingLevelMap` in `models.json`
  (keys now always present, `null` where previously absent/omitted).