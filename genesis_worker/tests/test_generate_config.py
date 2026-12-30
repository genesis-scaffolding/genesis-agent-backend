"""Tests for generate_config: structured view (EvaluatedConfig) + cmd builder.

Covers :func:`evaluate_recipe`, :func:`cmd_from_evaluated`,
:func:`evaluate_all`, and :func:`walk_models`. The YAML write path
(build_config / build_entry / write_config) is covered in
:mod:`test_config_emit`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import pydantic
import pytest
import yaml

from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece
from genesis_worker.contracts.classify import classify
from genesis_worker.contracts.host import GpuDevice
from genesis_worker.services.llama_swap import engines
from genesis_worker.services.llama_swap.engines.base import (
    AgentModelInfo,
    Deployment,
    EngineCommand,
    EngineIdentity,
    EngineModule,
    EngineOption,
    EngineRenderRequest,
    ModelKind,
)
from genesis_worker.services.llama_swap.engines.knobs import EngineKnob, EngineKnobSpec
from genesis_worker.services.llama_swap.engines.radiance import (
    CONTAINER_CONFIG_PATH,
)
from genesis_worker.services.llama_swap.generate_config import (
    DEFAULT_HARDCODED_FLAGS,
    BuildOptions,
    DetectedFileSet,
    EvaluatedConfig,
    FieldSource,
    build_config,
    detect_file_sets,
    emit_payload,
    evaluate_all,
    evaluate_all_report,
    evaluate_recipe,
    make_display_name,
    walk_models,
)
from genesis_worker.services.llama_swap.overrides import OverridesStore
from genesis_worker.services.llama_swap.recipes import (
    BUNDLED_RECIPES_PATH,
    Recipe,
    Recipes,
)


@pytest.fixture
def options(tmp_path: Path) -> BuildOptions:
    return BuildOptions(repo_root=tmp_path)


def _engine_option(
    binary: str,
    *,
    name: str = "llama-server-cuda",
    key: str = "cuda",
    backend: str = "cuda",
) -> EngineOption:
    """An installed engine option: the binary the cascade would pick."""
    return EngineOption(
        name=name,
        engine_type="llama-server",
        key=key,
        backend=backend,
        model_kinds=("gguf",),
        identity=EngineIdentity(deployment=Deployment.BINARY, ref=binary),
    )


def _recipe(
    *,
    name: str = "test",
    binary: str | None = None,
    sampling: dict | None = None,
    chat_template_file: str | None = None,
    chat_template_kwargs: dict | None = None,
    parallel: int | None = None,
    spec: dict | None = None,
    kv_cache: str | None = None,
    mmproj_offload: bool | None = None,
    ctx_min: int | None = None,
    ctx_size: int | None = None,
    reasoning_budget: int | None = None,
    reasoning_budget_message: str | None = None,
    reasoning_effort: list[str] | None = None,
    engine: str | None = None,
    radiance: dict | None = None,
) -> Recipe:
    """A recipe carrying the engine's knobs."""
    knobs: dict[str, Any] = {}
    for name_, value in (
        ("binary", binary),
        ("sampling", sampling),
        ("chat_template_file", chat_template_file),
        ("chat_template_kwargs", chat_template_kwargs),
        ("parallel", parallel),
        ("spec", spec),
        ("kv_cache", kv_cache),
        ("mmproj_offload", mmproj_offload),
        ("ctx_min", ctx_min),
        ("ctx_size", ctx_size),
        ("reasoning_budget", reasoning_budget),
        ("reasoning_budget_message", reasoning_budget_message),
    ):
        if value is not None:
            knobs[name_] = value
    if radiance:
        knobs.update(radiance)
    return Recipe(
        name=name,
        engine=engine,
        knobs=knobs,
        reasoning_effort=reasoning_effort,
    )


def _evaluate(recipe: Recipe, options: BuildOptions, **kw) -> EvaluatedConfig:
    file_sets = detect_file_sets(_entry())
    files = file_sets[0]
    return evaluate_recipe(
        recipe,
        files,
        entry_id="test",
        name="Test",
        options=options,
        **kw,
    )


# ---------------------------------------------------------------------------
# evaluate_recipe — basic fields
# ---------------------------------------------------------------------------


def test_evaluate_recipe_returns_none_for_unset_fields(options: BuildOptions) -> None:
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    assert evaluated.knobs.get("parallel") is None
    assert evaluated.knobs.get("kv_cache") is None
    assert evaluated.knobs.get("ctx_min") is None
    assert evaluated.knobs.get("sampling") is None


def test_evaluate_recipe_uses_recipe_values(options: BuildOptions) -> None:
    recipe = _recipe(parallel=2, kv_cache="q8_0", ctx_min=131072)
    evaluated = _evaluate(recipe, options)
    assert evaluated.knobs.get("parallel") == 2
    assert evaluated.knobs.get("kv_cache") == "q8_0"
    assert evaluated.knobs.get("ctx_min") == 131072


def test_evaluate_recipe_override_wins(options: BuildOptions) -> None:
    recipe = _recipe(parallel=2, kv_cache="q8_0")
    evaluated = _evaluate(recipe, options, overrides={"parallel": 5, "kv_cache": "q4_0"})
    assert evaluated.knobs.get("parallel") == 5
    assert evaluated.knobs.get("kv_cache") == "q4_0"


def test_evaluate_recipe_falls_back_to_default_recipe(options: BuildOptions) -> None:
    recipe = _recipe()  # no parallel
    default = _recipe(parallel=4)
    evaluated = _evaluate(recipe, options, default_recipe=default)
    assert evaluated.knobs.get("parallel") == 4
    assert evaluated.provenance["parallel"] == FieldSource.DEFAULT


def test_evaluate_recipe_override_blocks_default_fallback(options: BuildOptions) -> None:
    recipe = _recipe()
    default = _recipe(parallel=4)
    evaluated = _evaluate(recipe, options, default_recipe=default, overrides={"parallel": 7})
    assert evaluated.knobs.get("parallel") == 7
    assert evaluated.provenance["parallel"] == FieldSource.OVERRIDE


# ---------------------------------------------------------------------------
# reasoning_effort — pi-export vocabulary cascade
# ---------------------------------------------------------------------------


def test_reasoning_effort_none_when_unset(options: BuildOptions) -> None:
    evaluated = _evaluate(_recipe(), options)
    assert evaluated.reasoning_effort is None
    assert evaluated.provenance["reasoning_effort"] == FieldSource.COMPUTED


def test_reasoning_effort_from_recipe(options: BuildOptions) -> None:
    vocab = ["none", "low", "high", "xhigh"]
    evaluated = _evaluate(_recipe(reasoning_effort=vocab), options)
    assert evaluated.reasoning_effort == vocab
    assert evaluated.provenance["reasoning_effort"] == FieldSource.RECIPE


def test_reasoning_effort_override_wins(options: BuildOptions) -> None:
    recipe = _recipe(reasoning_effort=["none", "low", "high"])
    evaluated = _evaluate(recipe, options, overrides={"reasoning_effort": ["low", "high", "xhigh"]})
    assert evaluated.reasoning_effort == ["low", "high", "xhigh"]
    assert evaluated.provenance["reasoning_effort"] == FieldSource.OVERRIDE


def test_reasoning_effort_falls_back_to_default_recipe(options: BuildOptions) -> None:
    default = _recipe(reasoning_effort=["none", "low", "high"])
    evaluated = _evaluate(_recipe(), options, default_recipe=default)
    assert evaluated.reasoning_effort == ["none", "low", "high"]
    assert evaluated.provenance["reasoning_effort"] == FieldSource.DEFAULT


def test_reasoning_effort_never_reaches_the_cmd(options: BuildOptions) -> None:
    """The field is pi-export metadata: setting it must not change the
    rendered llama-server cmd (config.yaml stays byte-identical)."""
    plain = _evaluate(_recipe(), options)
    recorded = _evaluate(_recipe(reasoning_effort=["none", "low", "high", "xhigh"]), options)
    assert recorded.cmd == plain.cmd


def test_reasoning_effort_rejects_empty_list() -> None:
    with pytest.raises(pydantic.ValidationError):
        _recipe(reasoning_effort=[])


def test_reasoning_effort_rejects_duplicates() -> None:
    with pytest.raises(pydantic.ValidationError):
        _recipe(reasoning_effort=["low", "low"])


def test_reasoning_effort_rejects_uppercase() -> None:
    with pytest.raises(pydantic.ValidationError):
        _recipe(reasoning_effort=["Low"])


def test_reasoning_effort_accepts_unknown_values() -> None:
    """The vocabulary is template-driven; values outside pi's ladder are
    allowed and the exporter maps what it can."""
    recipe = _recipe(reasoning_effort=["none", "turbo", "max"])
    assert recipe.reasoning_effort == ["none", "turbo", "max"]


# ---------------------------------------------------------------------------
# Size-based fallbacks
# ---------------------------------------------------------------------------


def test_kv_cache_falls_back_to_q8_0_for_large_file(options: BuildOptions) -> None:
    """Size-based fallback fires when no override/recipe/default sets kv_cache."""
    recipe = _recipe()  # kv_cache not set
    files = detect_file_sets(_entry())[0]
    large_files = DetectedFileSet(
        main=files.main,
        filename=files.filename,
        mmproj=files.mmproj,
        draft=files.draft,
        is_mtp=files.is_mtp,
        weight_bytes=30_000_000_000,  # > 25 GB
    )
    evaluated = evaluate_recipe(recipe, large_files, entry_id="test", name="Test", options=options)
    assert evaluated.knobs.get("kv_cache") == "q8_0"


def test_mmproj_offload_falls_back_to_true_for_large_file(options: BuildOptions) -> None:
    recipe = _recipe()
    files = detect_file_sets(_entry_with_mmproj())[0]
    large_files = DetectedFileSet(
        main=files.main,
        filename=files.filename,
        mmproj=files.mmproj,
        draft=files.draft,
        is_mtp=files.is_mtp,
        weight_bytes=30_000_000_000,
    )
    evaluated = evaluate_recipe(recipe, large_files, entry_id="test", name="Test", options=options)
    assert evaluated.knobs.get("mmproj_offload") is True


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


def test_provenance_marks_override(options: BuildOptions) -> None:
    recipe = _recipe(parallel=1)
    evaluated = _evaluate(recipe, options, overrides={"parallel": 9})
    assert evaluated.provenance["parallel"] == FieldSource.OVERRIDE


def test_provenance_marks_recipe(options: BuildOptions) -> None:
    recipe = _recipe(parallel=1)
    evaluated = _evaluate(recipe, options)
    assert evaluated.provenance["parallel"] == FieldSource.RECIPE


def test_provenance_marks_default(options: BuildOptions) -> None:
    recipe = _recipe()
    default = _recipe(parallel=1)
    evaluated = _evaluate(recipe, options, default_recipe=default)
    assert evaluated.provenance["parallel"] == FieldSource.DEFAULT


# ---------------------------------------------------------------------------
# Binary resolution
# ---------------------------------------------------------------------------


def test_binary_from_override(options: BuildOptions) -> None:
    recipe = _recipe()
    evaluated = _evaluate(recipe, options, overrides={"binary": "/custom/path/server"})
    assert evaluated.knobs.get("binary") == "/custom/path/server"
    assert evaluated.provenance["binary"] == FieldSource.OVERRIDE


def test_binary_falls_back_to_default_rel(options: BuildOptions) -> None:
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    expected = str((options.repo_root / "vendor/llama.cpp/build/bin/llama-server").resolve())
    assert evaluated.knobs.get("binary") == expected
    assert evaluated.provenance["binary"] == FieldSource.COMPUTED


def test_the_selected_engine_binary_in_cascade(tmp_path: Path) -> None:
    """The selected engine's binary wins over the default recipe's binary and the legacy path."""
    from genesis_worker.services.llama_swap.recipes import Recipe

    default_binary = str(tmp_path / "framework-managed-llama-server")
    options = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(default_binary),),
    )
    recipe = _recipe()
    default_recipe = Recipe(name="default", knobs={"binary": "vendor/somewhere/llama-server"})
    evaluated = _evaluate(recipe, options, default_recipe=default_recipe)
    assert evaluated.knobs.get("binary") == default_binary
    assert evaluated.provenance["binary"] == FieldSource.COMPUTED


def test_no_engine_option_falls_through_to_legacy(options: BuildOptions) -> None:
    """No engine option serves the kind → the legacy path is the resolved binary."""
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    expected = str((options.repo_root / "vendor/llama.cpp/build/bin/llama-server").resolve())
    assert evaluated.knobs.get("binary") == expected


def test_the_selected_engine_binary_loses_to_recipe_binary(tmp_path: Path) -> None:
    """A per-model recipe's binary (e.g. bonsai) beats the selected engine's binary."""
    options = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(tmp_path / "framework-llama-server")),),
    )
    recipe = _recipe(binary="vendor/prism-llama.cpp/build/bin/llama-server")
    evaluated = _evaluate(recipe, options)
    assert evaluated.knobs.get("binary") == str(
        (tmp_path / "vendor/prism-llama.cpp/build/bin/llama-server").resolve()
    )
    assert evaluated.provenance["binary"] == FieldSource.RECIPE


def test_cmd_emits_kv_unified_hardcoded(options: BuildOptions) -> None:
    """``--kv-unified`` is hardcoded; b10375's default is off for ``n_slots=1``."""
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    assert "--kv-unified" in evaluated.cmd
    assert "--kv-unified" in evaluated.hardcoded_flags


def test_cmd_emits_multiuser_memory_policy_defaults(options: BuildOptions) -> None:
    """Checkpoint + prompt-cache sizing defaults are injected into every cmd.

    2026-10-19 investigation: idle-slot cache entries include per-checkpoint
    partial state; the stock defaults (32 checkpoints, 8 GiB cache) overflowed
    the budget for long sessions and dropped them on the floor.
    """
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    assert "--ctx-checkpoints 4" in evaluated.cmd
    assert "--cache-ram 16384" in evaluated.cmd
    assert "--port ${PORT}" in evaluated.cmd
    assert "--host 127.0.0.1" in evaluated.cmd


def test_cmd_hardcoded_flags_override_replaces_defaults(options: BuildOptions) -> None:
    """A service-level ``hardcoded_flags`` override replaces the full set."""
    opts = BuildOptions(
        repo_root=options.repo_root,
        hardcoded_flags=(
            "--kv-unified",
            "--ctx-checkpoints 0",
            "--cache-ram 12288",
            "--port ${PORT}",
        ),
    )
    recipe = _recipe()
    evaluated = _evaluate(recipe, opts)
    assert "--ctx-checkpoints 0" in evaluated.cmd
    assert "--ctx-checkpoints 4" not in evaluated.cmd
    assert "--cache-ram 12288" in evaluated.cmd
    assert "--cache-ram 16384" not in evaluated.cmd
    assert "--port ${PORT}" in evaluated.cmd
    # ``--host 127.0.0.1`` is part of the defaults, not the override → gone.
    assert "--host 127.0.0.1" not in evaluated.cmd
    assert evaluated.hardcoded_flags == opts.hardcoded_flags


def test_cmd_hardcoded_flags_none_uses_defaults(options: BuildOptions) -> None:
    """Explicit ``None`` (no override) falls back to the framework defaults."""
    opts = BuildOptions(repo_root=options.repo_root, hardcoded_flags=None)
    recipe = _recipe()
    evaluated = _evaluate(recipe, opts)
    assert "--ctx-checkpoints 4" in evaluated.cmd
    assert evaluated.hardcoded_flags == DEFAULT_HARDCODED_FLAGS


def test_cmd_emits_kv_unified_even_with_recipe_binary(tmp_path: Path) -> None:
    """Per-model recipe binary doesn't suppress the hardcoded flags."""
    options = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(tmp_path / "framework-llama-server")),),
    )
    recipe = _recipe(binary="vendor/prism-llama.cpp/build/bin/llama-server")
    evaluated = _evaluate(recipe, options)
    assert "--kv-unified" in evaluated.cmd


# ---------------------------------------------------------------------------
# Sampling / chat_template_kwargs (no default-recipe fallback)
# ---------------------------------------------------------------------------


def test_sampling_uses_recipe_dict(options: BuildOptions) -> None:
    recipe = _recipe(sampling={"temp": 0.7, "top_p": 0.9})
    evaluated = _evaluate(recipe, options)
    assert evaluated.knobs.get("sampling") == {"temp": 0.7, "top_p": 0.9}
    assert evaluated.provenance["sampling"] == FieldSource.RECIPE


def test_sampling_override_wins(options: BuildOptions) -> None:
    recipe = _recipe(sampling={"temp": 0.7})
    evaluated = _evaluate(recipe, options, overrides={"sampling": {"temp": 0.3}})
    assert evaluated.knobs.get("sampling") == {"temp": 0.3}
    assert evaluated.provenance["sampling"] == FieldSource.OVERRIDE


def test_chat_template_kwargs_empty_when_unset(options: BuildOptions) -> None:
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    assert (
        evaluated.knobs.get("chat_template_kwargs") is None
        or evaluated.knobs.get("chat_template_kwargs") == {}
    )


# ---------------------------------------------------------------------------
# evaluate_all — catalog walk with _is_llm_candidate filter
# ---------------------------------------------------------------------------


def test_evaluate_all_filters_out_image_models(tmp_path: Path) -> None:
    """The walker applies _is_llm_candidate; image entries don't reach the UI."""
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            # GGUF — should pass filter and (with a matching recipe) yield an entry
            _gguf_entry("foo/llm-gguf"),
            # Image model (no GGUF pieces) — should be filtered out
            _image_entry("foo/some-sdxl"),
        ],
    )
    recipes = Recipes(default=_recipe(parallel=1), matchable=[])
    out = evaluate_all(catalog, recipes, overrides={}, options=BuildOptions(repo_root=tmp_path))
    # Entry ID from piece filename: "llm-gguf.gguf" → strip .gguf → "llm-gguf"
    assert set(out) == {"llm-gguf"}


def test_evaluate_all_filters_out_speech_models(tmp_path: Path) -> None:
    """Speech models in the vault never reach the LLM config.

    A Kokoro model (``model.onnx`` + ``voices.bin``) and a CT2 model
    (``model.bin`` + tokenizer files) are catalogue entries like any
    other; the walker filters them out because they carry no GGUF or
    radiance weights.
    """
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            _gguf_entry("foo/llm-gguf"),
            _speech_entry("speaches-ai/Kokoro", ["model.onnx", "voices.bin"]),
            _speech_entry("Systran/faster-whisper-tiny", ["model.bin", "tokenizer.json"]),
        ],
    )
    recipes = Recipes(default=_recipe(parallel=1), matchable=[])
    out = evaluate_all(catalog, recipes, overrides={}, options=BuildOptions(repo_root=tmp_path))
    assert set(out) == {"llm-gguf"}


def test_evaluate_all_returns_empty_when_no_match(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_gguf_entry("foo/llm")],
    )
    recipes = Recipes(default=None, matchable=[])
    out = evaluate_all(catalog, recipes, overrides={}, options=BuildOptions(repo_root=tmp_path))
    assert out == {}


def test_evaluate_all_includes_overrides(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_gguf_entry("foo/llm")],
    )
    recipes = Recipes(default=_recipe(parallel=1), matchable=[])
    # Key is from piece filename: "llm.gguf" → "llm" after .gguf strip
    out = evaluate_all(
        catalog,
        recipes,
        overrides={"llm": {"parallel": 99}},
        options=BuildOptions(repo_root=tmp_path),
    )
    assert out["llm"].knobs.get("parallel") == 99
    assert out["llm"].provenance["parallel"] == FieldSource.OVERRIDE


# ---------------------------------------------------------------------------
# Chat template file resolution
# ---------------------------------------------------------------------------


def test_chat_template_file_absolute_passes_through(options: BuildOptions) -> None:
    recipe = _recipe(chat_template_file="/tmp/my-template.jinja")
    evaluated = _evaluate(recipe, options)
    assert "--chat-template-file /tmp/my-template.jinja" in evaluated.cmd


def test_chat_template_file_relative_resolves_from_package_dir(
    options: BuildOptions,
) -> None:
    """Relative paths resolve from the bundled recipes package directory."""
    recipe = _recipe(chat_template_file="gemma-4-chat-template.jinja")
    evaluated = _evaluate(recipe, options)
    assert "--chat-template-file" in evaluated.cmd
    # The resolved path must point inside the package, not the repo root.
    assert "/genesis_worker/services/llama_swap/data/gemma-4-chat-template.jinja" in evaluated.cmd


def test_chat_template_file_not_emitted_when_unset(options: BuildOptions) -> None:
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    assert "--chat-template-file" not in evaluated.cmd


def test_chat_template_file_non_existent_does_not_raise(options: BuildOptions) -> None:
    """Non-existent resolved paths are emitted without error (llama-server fails at runtime)."""
    recipe = _recipe(chat_template_file="does-not-exist.jinja")
    evaluated = _evaluate(recipe, options)
    assert "--chat-template-file" in evaluated.cmd


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _entry() -> ModelEntry:
    return ModelEntry(
        name="test/foo",
        source="huggingface",
        pieces=[
            ModelPiece(
                role="main",
                filename="m.gguf",
                path=Path("/tmp/vault/test/foo/m.gguf"),
                bytes=1_000_000_000,
            ),
        ],
        total_bytes=1_000_000_000,
        directory="/tmp/vault/test/foo",
        notes=[],
        extra={},
    )


def _entry_with_mmproj() -> ModelEntry:
    return ModelEntry(
        name="test/foo-mmproj",
        source="huggingface",
        pieces=[
            ModelPiece(
                role="main",
                filename="m.gguf",
                path=Path("/tmp/vault/test/foo-mmproj/m.gguf"),
                bytes=1_000_000_000,
            ),
            ModelPiece(
                role="mmproj",
                filename="mmproj.gguf",
                path=Path("/tmp/vault/test/foo-mmproj/mmproj.gguf"),
                bytes=1,
            ),
        ],
        total_bytes=1_000_000_001,
        directory="/tmp/vault/test/foo-mmproj",
        notes=[],
        extra={},
    )


def _gguf_entry(name: str) -> ModelEntry:
    """A minimal HF entry that passes _is_llm_candidate (has a .gguf piece)."""
    bare = name.split("/", 1)[-1]
    return ModelEntry(
        name=name,
        source="huggingface",
        pieces=[
            ModelPiece(
                role="main",
                filename=f"{bare}.gguf",
                path=Path(f"/tmp/vault/{name}/{bare}.gguf"),
                bytes=1,
            )
        ],
        total_bytes=1,
        directory=f"/tmp/vault/{name}",
        notes=[],
        extra={},
    )


def _image_entry(name: str) -> ModelEntry:
    """A non-LLM HF entry (no .gguf pieces) — should be filtered out."""
    bare = name.split("/", 1)[-1]
    return ModelEntry(
        name=name,
        source="huggingface",
        pieces=[
            ModelPiece(
                role="main",
                filename=f"{bare}.safetensors",
                path=Path(f"/tmp/vault/{name}/{bare}.safetensors"),
                bytes=1,
            )
        ],
        total_bytes=1,
        directory=f"/tmp/vault/{name}",
        notes=[],
        extra={},
    )


def _speech_entry(name: str, filenames: list[str]) -> ModelEntry:
    """A speech-model HF entry (Kokoro / CT2 shape) — no .gguf or .rad pieces.

    The roles come from the shared classifier, so the entry looks exactly
    like one the HuggingFace walker would produce.
    """
    return ModelEntry(
        name=name,
        source="huggingface",
        pieces=[
            ModelPiece(
                role=classify(Path(filename)),
                filename=filename,
                path=Path(f"/tmp/vault/{name}/{filename}"),
                bytes=1,
            )
            for filename in filenames
        ],
        total_bytes=1,
        directory=f"/tmp/vault/{name}",
        notes=[],
        extra={},
    )


# ---------------------------------------------------------------------------
# ctx_size — built-in -c cap
# ---------------------------------------------------------------------------


def test_evaluate_recipe_uses_ctx_size_when_set(options: BuildOptions) -> None:
    recipe = _recipe(ctx_size=40960)
    evaluated = _evaluate(recipe, options)
    assert evaluated.knobs.get("ctx_size") == 40960
    assert evaluated.provenance["ctx_size"] == FieldSource.RECIPE


def test_evaluate_recipe_ctx_size_none_when_unset(options: BuildOptions) -> None:
    recipe = _recipe()
    evaluated = _evaluate(recipe, options)
    assert evaluated.knobs.get("ctx_size") is None
    assert evaluated.provenance.get("ctx_size", FieldSource.COMPUTED) == FieldSource.COMPUTED


def test_evaluate_recipe_ctx_size_override_wins(options: BuildOptions) -> None:
    recipe = _recipe(ctx_size=40960)
    evaluated = _evaluate(recipe, options, overrides={"ctx_size": 8192})
    assert evaluated.knobs.get("ctx_size") == 8192
    assert evaluated.provenance["ctx_size"] == FieldSource.OVERRIDE


def test_evaluate_recipe_ctx_size_falls_back_to_default_recipe(
    options: BuildOptions,
) -> None:
    recipe = _recipe()
    default = _recipe(ctx_size=65536)
    evaluated = _evaluate(recipe, options, default_recipe=default)
    assert evaluated.knobs.get("ctx_size") == 65536
    assert evaluated.provenance["ctx_size"] == FieldSource.DEFAULT


def test_cmd_emits_c_flag_when_ctx_size_set(options: BuildOptions) -> None:
    recipe = _recipe(ctx_size=40960)
    evaluated = _evaluate(recipe, options)
    assert "-c 40960" in evaluated.cmd


def test_cmd_omits_c_flag_when_ctx_size_none(options: BuildOptions) -> None:
    recipe = _recipe(ctx_min=131072)
    evaluated = _evaluate(recipe, options)
    # -c is absent; --fit-ctx is still emitted.
    assert " -c " not in evaluated.cmd
    assert "--fit-ctx 131072" in evaluated.cmd
    assert " -c 0" not in evaluated.cmd
    assert " -c 1" not in evaluated.cmd


def test_cmd_emits_c_after_fit_ctx_in_runtime_section(options: BuildOptions) -> None:
    """``-c`` sits between ``--fit-ctx`` and ``--parallel`` in the cmd."""
    recipe = _recipe(ctx_min=131072, ctx_size=40960, parallel=2)
    evaluated = _evaluate(recipe, options)
    cmd = evaluated.cmd
    pos_fit = cmd.find("--fit-ctx")
    pos_c = cmd.find(" -c ")
    pos_par = cmd.find("--parallel")
    assert pos_fit != -1 and pos_c != -1 and pos_par != -1
    assert pos_fit < pos_c < pos_par


def test_cmd_c_flag_only_when_both_fit_ctx_and_ctx_size_set(
    options: BuildOptions,
) -> None:
    """When both min and cap are present, both flags appear; the cap can clamp the floor."""
    recipe = _recipe(ctx_min=131072, ctx_size=40960)
    evaluated = _evaluate(recipe, options)
    assert "--fit-ctx 131072" in evaluated.cmd
    assert "-c 40960" in evaluated.cmd


# ---------------------------------------------------------------------------
# device field + env emission (ADR-039 §3, §4)
# ---------------------------------------------------------------------------


def _device(
    vendor: Literal["nvidia", "amd", "intel"] = "nvidia",
    index: int = 0,
    label: str = "Test Card",
):
    return GpuDevice(vendor=vendor, index=index, label=label)


def test_evaluate_recipe_device_unset_propagates_none(options: BuildOptions) -> None:
    """No device anywhere → no env entry in the cmd."""
    evaluated = _evaluate(_recipe(), options)
    assert evaluated.device is None
    first_line = evaluated.cmd.splitlines()[0]
    assert not first_line.startswith("CUDA_VISIBLE_DEVICES")
    assert not first_line.startswith("GGML_VK_VISIBLE_DEVICES")


def test_cmd_no_env_when_device_unset(options: BuildOptions) -> None:
    """Single-GPU hosts that leave device unset have an empty env list."""
    evaluated = _evaluate(_recipe(), options)
    assert evaluated.env == ()
    assert "CUDA_VISIBLE_DEVICES" not in evaluated.cmd
    assert "GGML_VK_VISIBLE_DEVICES" not in evaluated.cmd


def test_cmd_emits_cuda_visible_devices_for_cuda_binary(
    options: BuildOptions, tmp_path: Path
) -> None:
    """The cuda engine option + an nvidia device → CUDA_VISIBLE_DEVICES=0 in the env list."""
    cuda_binary = tmp_path / "cuda-llama-server"
    cuda_binary.write_text("#!/bin/sh\n")
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(cuda_binary)),),
    )
    evaluated = _evaluate(_recipe(), opts, overrides={"device": _device("nvidia", 0, "RTX 2060")})
    assert evaluated.device is not None
    assert isinstance(evaluated.device, GpuDevice)
    assert evaluated.device.vendor == "nvidia"
    assert evaluated.env == ("CUDA_VISIBLE_DEVICES=0",)
    assert evaluated.cmd.startswith(f"{cuda_binary} \\")


def test_cmd_emits_vk_visible_devices_for_vulkan_amd(options: BuildOptions, tmp_path: Path) -> None:
    """The vulkan engine option + an amd device → GGML_VK_VISIBLE_DEVICES=0 in the env list."""
    vk_binary = tmp_path / "vk-llama-server"
    vk_binary.write_text("#!/bin/sh\n")
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(
            _engine_option(
                str(vk_binary), name="llama-server-vulkan", key="vulkan", backend="vulkan"
            ),
        ),
    )
    evaluated = _evaluate(
        _recipe(), opts, overrides={"device": _device("amd", 0, "Vulkan device 0")}
    )
    assert evaluated.env == ("GGML_VK_VISIBLE_DEVICES=0",)
    assert evaluated.cmd.startswith(f"{vk_binary} \\")


def test_cmd_emits_vk_visible_devices_for_vulkan_intel(
    options: BuildOptions, tmp_path: Path
) -> None:
    vk_binary = tmp_path / "vk-llama-server"
    vk_binary.write_text("#!/bin/sh\n")
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(
            _engine_option(
                str(vk_binary), name="llama-server-vulkan", key="vulkan", backend="vulkan"
            ),
        ),
    )
    evaluated = _evaluate(
        _recipe(), opts, overrides={"device": _device("intel", 0, "Vulkan device 0")}
    )
    assert evaluated.env == ("GGML_VK_VISIBLE_DEVICES=0",)
    assert evaluated.cmd.startswith(f"{vk_binary} \\")


def test_cmd_emits_uses_specific_index_not_always_zero(
    options: BuildOptions, tmp_path: Path
) -> None:
    """Index 2 → CUDA_VISIBLE_DEVICES=2 in the env entry."""
    cuda_binary = tmp_path / "cuda-llama-server"
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(cuda_binary)),),
    )
    evaluated = _evaluate(_recipe(), opts, overrides={"device": _device("nvidia", 2, "third card")})
    assert evaluated.env == ("CUDA_VISIBLE_DEVICES=2",)


def test_cmd_no_env_when_no_engine_option(options: BuildOptions) -> None:
    """The legacy path (no engine option) → no env entries regardless of device."""
    evaluated = _evaluate(_recipe(), options, overrides={"device": _device()})
    assert evaluated.env == ()


def test_cmd_no_env_when_vendor_mismatch(options: BuildOptions, tmp_path: Path) -> None:
    """device=amd but the chosen engine is the cuda one → unknown combo, no env."""
    cuda_binary = tmp_path / "cuda-llama-server"
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(cuda_binary)),),
    )
    # An explicit per-model choice is honoured even when it contradicts
    # the hardware; the device env is then unknown, so none is emitted.
    evaluated = _evaluate(
        _recipe(),
        opts,
        overrides={"device": _device("amd", 0, "mismatched"), "engine": "cuda"},
    )
    assert evaluated.env == ()
    assert evaluated.cmd.startswith(f"{cuda_binary} \\")


def test_cmd_no_env_when_cpu_binary(options: BuildOptions, tmp_path: Path) -> None:
    """The cpu engine option + any device → no env (CpuDevice.env_entry returns None)."""
    cpu_binary = tmp_path / "cpu-llama-server"
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(
            _engine_option(str(cpu_binary), name="llama-server-cpu", key="cpu", backend="cpu"),
        ),
    )
    evaluated = _evaluate(_recipe(), opts, overrides={"device": _device("nvidia", 0, "ignored")})
    assert evaluated.env == ()


def test_device_override_wins_over_recipe(options: BuildOptions) -> None:
    """Per-model override beats recipe's device field."""
    recipe_device = _device("nvidia", 1, "recipe device")
    override_device = _device("nvidia", 0, "override device")
    recipe = _recipe()
    recipe.device = recipe_device
    evaluated = _evaluate(recipe, options, overrides={"device": override_device})
    assert evaluated.device == override_device
    assert evaluated.provenance["device"] == FieldSource.OVERRIDE


def test_device_recipe_wins_over_default_recipe(options: BuildOptions, tmp_path: Path) -> None:
    default_device = _device("nvidia", 2, "default device")
    recipe_device = _device("nvidia", 1, "recipe device")
    recipe = _recipe()
    recipe.device = recipe_device
    default_recipe = Recipe(name="default", device=default_device)
    evaluated = evaluate_recipe(
        recipe,
        detect_file_sets(_entry())[0],
        entry_id="test",
        name="Test",
        options=options,
        default_recipe=default_recipe,
    )
    assert evaluated.device == recipe_device
    assert evaluated.provenance["device"] == FieldSource.RECIPE


def test_device_default_recipe_used_when_recipe_unset(
    options: BuildOptions, tmp_path: Path
) -> None:
    default_device = _device("amd", 0, "default device")
    default_recipe = Recipe(name="default", device=default_device)
    evaluated = evaluate_recipe(
        _recipe(),
        detect_file_sets(_entry())[0],
        entry_id="test",
        name="Test",
        options=options,
        default_recipe=default_recipe,
    )
    assert evaluated.device == default_device
    assert evaluated.provenance["device"] == FieldSource.DEFAULT


def test_device_computed_when_nothing_set(options: BuildOptions) -> None:
    """No override, recipe, or default_recipe has device → COMPUTED."""
    evaluated = _evaluate(_recipe(), options)
    assert evaluated.device is None
    assert evaluated.provenance["device"] == FieldSource.COMPUTED


def test_the_service_device_cascades_into_per_model_resolution(
    options: BuildOptions, tmp_path: Path
) -> None:
    """The service device sits in the cascade between default_recipe and None.

    The service-level option is the head honcho: every model that
    doesn't explicitly override inherits the service default. With no
    override, recipe, or default_recipe value, the cascade lands on
    options.device.
    """
    service_device = _device("nvidia", 0, "RTX 2060")
    opts = BuildOptions(
        repo_root=tmp_path,
        device=service_device,
    )
    evaluated = _evaluate(_recipe(), opts)
    assert evaluated.device == service_device
    assert evaluated.provenance["device"] == FieldSource.COMPUTED


def test_per_model_override_beats_the_service_device(options: BuildOptions, tmp_path: Path) -> None:
    service_device = _device("nvidia", 0, "RTX 2060")
    override_device = _device("nvidia", 1, "A4000")
    opts = BuildOptions(
        repo_root=tmp_path,
        device=service_device,
    )
    evaluated = _evaluate(_recipe(), opts, overrides={"device": override_device})
    assert evaluated.device == override_device
    assert evaluated.provenance["device"] == FieldSource.OVERRIDE


def test_recipe_default_beats_the_service_device(options: BuildOptions, tmp_path: Path) -> None:
    service_device = _device("nvidia", 0, "RTX 2060")
    recipe_default_device = _device("amd", 0, "Radeon")
    opts = BuildOptions(
        repo_root=tmp_path,
        device=service_device,
    )
    default_recipe = Recipe(name="default", device=recipe_default_device)
    evaluated = evaluate_recipe(
        _recipe(),
        detect_file_sets(_entry())[0],
        entry_id="test",
        name="Test",
        options=opts,
        default_recipe=default_recipe,
    )
    assert evaluated.device == recipe_default_device
    assert evaluated.provenance["device"] == FieldSource.DEFAULT


def test_legacy_gpu_override_key_still_works(options: BuildOptions, tmp_path: Path) -> None:
    """Backward compat: pre-refactor overrides.yaml uses ``gpu:`` key.

    Operators who saved device overrides before the ComputeDevice
    refactor still get their pin honoured. The cascade reads ``gpu``
    as an alias for ``device`` (ADR-039 §3 amendment).
    """
    legacy_override = _device("nvidia", 1, "legacy override")
    cuda_binary = tmp_path / "cuda-llama-server"
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(cuda_binary)),),
    )
    evaluated = _evaluate(_recipe(), opts, overrides={"gpu": legacy_override})
    assert evaluated.device == legacy_override
    assert evaluated.provenance["device"] == FieldSource.OVERRIDE


def test_yaml_roundtrip_dict_coerces_to_compute_device(
    options: BuildOptions, tmp_path: Path
) -> None:
    """Overrides loaded from yaml arrive as plain dicts; cascade coerces.

    Regression: before this fix, the cascade passed a dict straight
    into :func:`_env_for` which then crashed on ``dict.env_entry``.
    The cascade now detects a dict under ``device`` / ``gpu`` and
    reconstructs a :class:`GpuDevice` (or :class:`CpuDevice` for the
    empty-dict case).
    """
    vk_binary = tmp_path / "vk-llama-server"
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(
            _engine_option(
                str(vk_binary), name="llama-server-vulkan", key="vulkan", backend="vulkan"
            ),
        ),
    )
    # The shape produced by ``OverridesStore.save`` after a GpuDevice
    # is round-tripped through yaml: a plain dict with a ``vendor`` key.
    yaml_shape = {"vendor": "intel", "index": 0, "label": "Vulkan device 0"}
    evaluated = _evaluate(_recipe(), opts, overrides={"device": yaml_shape})
    assert evaluated.device == _device("intel", 0, "Vulkan device 0")
    assert isinstance(evaluated.device, GpuDevice)
    assert evaluated.device.vendor == "intel"
    # Env emission still works after the coercion.
    assert evaluated.env == ("GGML_VK_VISIBLE_DEVICES=0",)


def test_yaml_roundtrip_empty_dict_coerces_to_cpu_device(
    options: BuildOptions, tmp_path: Path
) -> None:
    """CpuDevice's yaml shape is ``{}``; cascade reconstructs the instance."""
    from genesis_worker.contracts.host import CpuDevice

    cpu_binary = tmp_path / "cpu-llama-server"
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(
            _engine_option(str(cpu_binary), name="llama-server-cpu", key="cpu", backend="cpu"),
        ),
    )
    evaluated = _evaluate(_recipe(), opts, overrides={"device": {}})
    assert isinstance(evaluated.device, CpuDevice)
    # CPU → no env entry, no variant match, no crash.
    assert evaluated.env == ()


def test_env_empty_when_no_device(options: BuildOptions) -> None:
    """No device at all → env is empty tuple, no entries emitted."""
    evaluated = _evaluate(_recipe(), options)
    assert evaluated.env == ()


def test_emit_payload_includes_env_for_cuda_device(tmp_path: Path) -> None:
    """YAML payload emits ``env: [CUDA_VISIBLE_DEVICES=N]`` for the right combo."""
    from genesis_worker.services.llama_swap.generate_config import (
        build_config,
        emit_payload,
    )

    cuda_binary = tmp_path / "cuda-llama-server"
    cuda_binary.write_text("#!/bin/sh\n")
    opts = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option(str(cuda_binary)),),
        device=_device("nvidia", 0, "RTX 2060"),
    )
    entries = build_config(_catalog(), _recipes(), options=opts)
    payload = emit_payload(entries, root="/tmp", generated_at="2026-01-01T00:00:00+00:00")
    first_model = next(iter(payload["models"].values()))
    assert first_model["env"] == ["CUDA_VISIBLE_DEVICES=0"]
    assert first_model["cmd"].lstrip().startswith(f"{cuda_binary} \\")


def test_emit_payload_omits_env_when_empty(tmp_path: Path) -> None:
    """No env entries → no ``env`` key in the YAML payload (no clutter)."""
    from genesis_worker.services.llama_swap.generate_config import (
        build_config,
        emit_payload,
    )

    opts = BuildOptions(repo_root=tmp_path)  # no service device, no engine option
    entries = build_config(_catalog(), _recipes(), options=opts)
    payload = emit_payload(entries, root="/tmp", generated_at="2026-01-01T00:00:00+00:00")
    first_model = next(iter(payload["models"].values()))
    assert "env" not in first_model


# ---------------------------------------------------------------------------
# The container deployment, end to end
# ---------------------------------------------------------------------------


def _container_option(
    *,
    name: str = "llama-server-cuda",
    key: str = "cuda",
    backend: str = "cuda",
    image: str = "ghcr.io/ggml-org/llama.cpp:server-cuda",
) -> EngineOption:
    """The container engine option: the image the engine runs."""
    return EngineOption(
        name=name,
        engine_type="llama-server",
        key=key,
        backend=backend,
        model_kinds=("gguf",),
        identity=EngineIdentity(deployment=Deployment.CONTAINER, ref=image),
    )


def _container_options(tmp_path: Path, **overrides: object) -> BuildOptions:
    from genesis_worker.contracts.host import Hardware

    options: dict[str, Any] = {
        "repo_root": tmp_path,
        "engine_options": (_container_option(),),
        "device": _device("nvidia", 0, "RTX 2060"),
        "hardware": Hardware(nvidia=True, nvidia_cdi=True),
    }
    options.update(overrides)
    return BuildOptions(**options)


def test_the_container_deployment_reaches_the_yaml_payload(tmp_path: Path) -> None:
    """The image switch is wired into the generated llama-swap entry."""
    from genesis_worker.services.llama_swap.generate_config import (
        build_config,
        emit_payload,
    )

    entries = build_config(_catalog(), _recipes(), options=_container_options(tmp_path))
    payload = emit_payload(entries, root="/tmp", generated_at="2026-01-01T00:00:00+00:00")
    model = next(iter(payload["models"].values()))
    cmd = model["cmd"]
    assert "docker run --init --rm" in cmd
    assert "--name ${MODEL_ID}" in cmd
    assert "-p 127.0.0.1:${PORT}:8080" in cmd
    assert "ghcr.io/ggml-org/llama.cpp:server-cuda" in cmd
    assert "--gpus all" in cmd
    assert "-e CUDA_VISIBLE_DEVICES=0" in cmd
    assert model["cmdStop"] == "docker stop --time 30 ${MODEL_ID}"
    assert model["checkEndpoint"] == "/health"
    assert model["proxy"] == "http://127.0.0.1:${PORT}"
    assert model["unloadTimeout"] == 60
    # The device env rides inside the container, not on the docker client.
    assert "env" not in model


def test_a_binary_knob_renders_that_model_as_a_host_binary(tmp_path: Path) -> None:
    """An explicit binary path wins for its model, in a config of containers."""
    binary = tmp_path / "prism-llama-server"
    evaluated = _evaluate(_recipe(binary=str(binary)), _container_options(tmp_path))
    assert evaluated.cmd.startswith(f"{binary} \\")
    assert "docker run" not in evaluated.cmd


def _catalog():
    from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece

    return Catalog(
        root="/tmp",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                source="huggingface",
                name="org/test-model",
                total_bytes=1_000_000_000,
                directory="/tmp/vault/test",
                pieces=[
                    ModelPiece(
                        path=Path("/tmp/vault/test/foo.gguf"),
                        filename="foo.gguf",
                        bytes=1_000_000_000,
                        role="main",
                    )
                ],
                notes=[],
                extra={},
            )
        ],
    )


def _recipes():
    from genesis_worker.services.llama_swap.recipes import Recipes

    return Recipes(default=_recipe(), matchable=[])


# ---------------------------------------------------------------------------
# Radiance engine
# ---------------------------------------------------------------------------


def _radiance_option() -> EngineOption:
    """The radiance engine option: the image the engine runs."""
    return EngineOption(
        name="radiance",
        engine_type="radiance",
        key="radiance",
        backend="rocm",
        model_kinds=("rad",),
        identity=EngineIdentity(
            deployment=Deployment.CONTAINER, ref="stilldeadcode/radiance:latest"
        ),
    )


def _radiance_options(tmp_path: Path, **overrides: object) -> BuildOptions:
    deployment: dict[str, Any] = {
        "image_ref": "stilldeadcode/radiance:latest",
        "config_dir": tmp_path / "radiance",
    }
    deployment.update(overrides)
    return BuildOptions(
        repo_root=tmp_path,
        engine_options=(_radiance_option(),),
        engine_extra={"radiance": deployment},
    )


def _rad_entry(name: str = "StillDeadcode/qwen3.8-27b-mxfp4") -> ModelEntry:
    bare = name.split("/", 1)[-1]
    return ModelEntry(
        name=name,
        source="huggingface",
        pieces=[
            ModelPiece(
                role="main",
                filename=f"{bare}.rad",
                path=Path("/tmp/vault/models--StillDeadcode--qwen3.8-27b-mxfp4/blobs/sha"),
                bytes=19_000_000_000,
            )
        ],
        total_bytes=19_000_000_000,
        directory="/tmp/vault/models--StillDeadcode--qwen3.8-27b-mxfp4",
        notes=[],
        extra={},
    )


def test_llama_server_mxfp4_model_keeps_bundled_qwen38_recipes(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_gguf_entry("org/Qwen3.8-27B-MXFP4")],
    )
    matches = list(
        walk_models(
            catalog,
            Recipes.load(BUNDLED_RECIPES_PATH),
            options=BuildOptions(repo_root=tmp_path),
        )
    )

    assert {match.recipe.name for match in matches} == {
        "qwen-3.8-27b-assistant",
        "qwen-3.8-27b-agent-fast",
        "qwen-3.8-27b-agent-long",
        "qwen-3.8-27b-agent-xhigh",
    }
    assert all(match.recipe.engine == "llama-server" for match in matches)


def test_radiance_mxfp4_model_resolves_to_radiance_recipe(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_rad_entry()],
    )
    matches = list(
        walk_models(
            catalog,
            Recipes.load(BUNDLED_RECIPES_PATH),
            options=_radiance_options(tmp_path),
        )
    )

    assert {match.recipe.name for match in matches} == {"radiance-qwen3-8-27b-mxfp4"}


def test_radiance_mxfp4_model_resolves_to_no_llama_server_recipe(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_rad_entry()],
    )
    matches = list(
        walk_models(
            catalog,
            Recipes.load(BUNDLED_RECIPES_PATH),
            options=_radiance_options(tmp_path),
        )
    )

    assert matches
    assert all(match.recipe.engine == "radiance" for match in matches)
    assert not any(match.recipe.name.startswith("qwen-3.8-27b-") for match in matches)


def _evaluate_rad(
    tmp_path: Path,
    recipe: Recipe,
    *,
    options: BuildOptions | None = None,
    overrides: dict | None = None,
) -> EvaluatedConfig:
    files = detect_file_sets(_rad_entry())[0]
    return evaluate_recipe(
        recipe,
        files,
        entry_id="qwen3-8-27b-mxfp4",
        name="qwen3.8-27b-mxfp4",
        options=options or _radiance_options(tmp_path),
        overrides=overrides,
    )


def _rad_config(evaluated: EvaluatedConfig) -> dict:
    """The radiance file the entry mounts, parsed."""
    assert evaluated.command is not None
    assert evaluated.command.sidecars
    document = yaml.safe_load(evaluated.command.sidecars[0].content)
    assert isinstance(document, dict)
    return document


def _rad_model(evaluated: EvaluatedConfig) -> dict:
    return _rad_config(evaluated)["models"]["qwen3-8-27b-mxfp4"]


def test_rad_piece_is_an_llm_candidate(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_rad_entry()],
    )
    out = evaluate_all(
        catalog,
        Recipes(default=_recipe(), matchable=[]),
        options=_radiance_options(tmp_path),
    )
    assert "qwen3-8-27b-mxfp4" in out


def test_rad_entry_id_strips_the_rad_extension(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_rad_entry()],
    )
    out = evaluate_all(
        catalog,
        Recipes(default=_recipe(), matchable=[]),
        options=_radiance_options(tmp_path),
    )
    assert set(out) == {"qwen3-8-27b-mxfp4"}


def test_rad_display_name_strips_the_rad_extension() -> None:
    assert (
        make_display_name("qwen3.8-27b-mxfp4.rad", _recipe(), multi_match=False)
        == "qwen3.8-27b-mxfp4"
    )


def test_rad_entry_evaluates_to_the_radiance_engine(tmp_path: Path) -> None:
    evaluated = _evaluate_rad(tmp_path, _recipe())
    assert evaluated.model_kind == ModelKind.RAD
    assert evaluated.cmd.startswith("docker run --init --rm")
    assert evaluated.cmd.endswith(f"--config {CONTAINER_CONFIG_PATH}")


def test_rad_entry_config_names_the_entry_id(tmp_path: Path) -> None:
    evaluated = _evaluate_rad(tmp_path, _recipe())
    assert list(_rad_config(evaluated)["models"]) == ["qwen3-8-27b-mxfp4"]


def test_rad_entry_cmd_mounts_its_config_file(tmp_path: Path) -> None:
    evaluated = _evaluate_rad(tmp_path, _recipe())
    assert evaluated.command is not None
    assert evaluated.command.sidecars[0].path == (tmp_path / "radiance" / "qwen3-8-27b-mxfp4.yaml")
    assert (
        f"-v {tmp_path / 'radiance' / 'qwen3-8-27b-mxfp4.yaml'}:{CONTAINER_CONFIG_PATH}:ro"
        in evaluated.cmd
    )


def test_rad_entry_knobs_prefer_override_over_recipe_over_option(tmp_path: Path) -> None:
    recipe = _recipe(
        radiance={
            "tp": 2,
            "max_model_len": 16384,
            "max_num_seqs": 16,
            "kv_cache_dtype": "bf16",
            "gpu_headroom_mib": 128,
        }
    )
    evaluated = _evaluate_rad(
        tmp_path,
        recipe,
        overrides={"tp": 4, "max_model_len": 8192},
    )
    model = _rad_model(evaluated)
    assert model["tp"] == 4
    assert model["max-model-len"] == 8192
    assert model["max-num-seqs"] == 16
    assert model["kv-cache-dtype"] == "bf16"
    assert evaluated.knobs.get("gpu_headroom_mib") == 128


def test_rad_entry_kv_cache_dtype_follows_the_cascade(tmp_path: Path) -> None:
    recipe = _recipe(radiance={"kv_cache_dtype": "bf16"})
    service_value = _evaluate_rad(tmp_path, _recipe())
    recipe_value = _evaluate_rad(tmp_path, recipe)
    override_value = _evaluate_rad(
        tmp_path,
        recipe,
        overrides={"kv_cache_dtype": "fp8"},
    )
    assert _rad_model(service_value)["kv-cache-dtype"] == "i8"
    assert _rad_model(recipe_value)["kv-cache-dtype"] == "bf16"
    assert _rad_model(override_value)["kv-cache-dtype"] == "fp8"


def test_rad_entry_tp_follows_the_cascade(tmp_path: Path) -> None:
    recipe = _recipe(radiance={"tp": 2})
    service_value = _evaluate_rad(tmp_path, _recipe())
    recipe_value = _evaluate_rad(tmp_path, recipe)
    override_value = _evaluate_rad(
        tmp_path,
        recipe,
        overrides={"tp": 4},
    )
    assert _rad_model(service_value)["tp"] == 1
    assert _rad_model(recipe_value)["tp"] == 2
    assert _rad_model(override_value)["tp"] == 4


def test_rad_entry_extra_config_lands_in_the_config_file(tmp_path: Path) -> None:
    recipe = _recipe(radiance={"extra_config": {"prefix-cache-mib": 1024}})
    evaluated = _evaluate_rad(tmp_path, recipe)
    assert _rad_model(evaluated)["prefix-cache-mib"] == 1024


def test_rad_entry_max_model_len_lands_in_ctx_size(tmp_path: Path) -> None:
    recipe = _recipe(radiance={"max_model_len": 16384})
    evaluated = _evaluate_rad(tmp_path, recipe)
    assert evaluated.agent.context_window == 16384


def test_rad_entry_max_model_len_zero_uses_model_training_context(tmp_path: Path) -> None:
    recipe = _recipe(radiance={"max_model_len": 0})
    evaluated = _evaluate_rad(tmp_path, recipe)
    assert evaluated.agent.context_window == 0
    assert _rad_model(evaluated)["max-model-len"] == 0


def test_rad_entry_ignores_llama_server_recipe_fields(tmp_path: Path) -> None:
    recipe = _recipe(
        parallel=99,
        ctx_min=131072,
        ctx_size=4096,
        mmproj_offload=True,
        radiance={"max_model_len": 32768},
    )
    evaluated = _evaluate_rad(tmp_path, recipe)
    assert evaluated.knobs.get("parallel") is None
    assert evaluated.knobs.get("ctx_min") is None
    assert evaluated.knobs.get("mmproj_offload") is None
    assert "--parallel" not in evaluated.cmd
    assert "--fit-ctx" not in evaluated.cmd
    assert " -c " not in evaluated.cmd


def test_rad_entry_reasoning_effort_cascade(tmp_path: Path) -> None:
    """The core field resolves override > recipe > None on the radiance
    path too (no default-recipe layer), with provenance."""
    vocab = ["none", "low", "high", "xhigh"]
    unset = _evaluate_rad(tmp_path, _recipe())
    assert unset.reasoning_effort is None
    assert unset.provenance["reasoning_effort"] == FieldSource.COMPUTED

    from_recipe = _evaluate_rad(tmp_path, _recipe(reasoning_effort=vocab))
    assert from_recipe.reasoning_effort == vocab
    assert from_recipe.provenance["reasoning_effort"] == FieldSource.RECIPE

    from_override = _evaluate_rad(
        tmp_path,
        _recipe(reasoning_effort=vocab),
        overrides={"reasoning_effort": ["low", "high"]},
    )
    assert from_override.reasoning_effort == ["low", "high"]
    assert from_override.provenance["reasoning_effort"] == FieldSource.OVERRIDE


def test_rad_entry_ignores_the_llama_server_kv_cache_vocabulary(tmp_path: Path) -> None:
    recipe = _recipe(kv_cache="q4_0", radiance={"kv_cache_dtype": "fp8"})
    evaluated = _evaluate_rad(tmp_path, recipe)
    assert evaluated.knobs.get("kv_cache") is None
    assert "q4_0" not in evaluated.cmd
    assert evaluated.command is not None
    assert "q4_0" not in str(evaluated.command.sidecars[0].content)
    assert _rad_model(evaluated)["kv-cache-dtype"] == "fp8"


def test_invalid_radiance_override_skips_only_that_entry(tmp_path: Path) -> None:
    overrides_path = tmp_path / "overrides.yaml"
    overrides_path.write_text("entries:\n  bad-rad:\n    kv_cache_dtype: q4_0\n")
    overrides = OverridesStore(overrides_path).load()
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            _rad_entry("StillDeadcode/bad-rad"),
            _rad_entry("StillDeadcode/good-rad"),
        ],
    )
    recipes = Recipes(default=_recipe(), matchable=[])
    options = _radiance_options(tmp_path)

    report = evaluate_all_report(catalog, recipes, overrides=overrides, options=options)

    assert set(report.configs) == {"good-rad"}
    assert len(report.errors) == 1
    assert report.errors[0].entry_id == "bad-rad"
    assert "kv_cache_dtype" in report.errors[0].message

    entries = build_config(catalog, recipes, overrides=overrides, options=options)
    assert [entry_id for entry_id, _data in entries] == ["good-rad"]


def test_llama_server_entry_is_unchanged_by_the_engine_branch(tmp_path: Path) -> None:
    recipe = _recipe(
        parallel=2,
        ctx_size=4096,
        radiance={"tp": 4, "kv_cache_dtype": "fp8"},
    )
    files = detect_file_sets(_entry())[0]
    evaluated = evaluate_recipe(
        recipe,
        files,
        entry_id="test",
        name="Test",
        options=BuildOptions(repo_root=tmp_path),
    )
    assert evaluated.model_kind == ModelKind.GGUF
    assert evaluated.cmd.startswith(
        str((tmp_path / "vendor/llama.cpp/build/bin/llama-server").resolve())
    )
    assert "--parallel 2" in evaluated.cmd
    assert "-c 4096" in evaluated.cmd
    assert "--tp" not in evaluated.cmd
    assert "--kv-cache-dtype" not in evaluated.cmd
    assert "docker run" not in evaluated.cmd


# ---------------------------------------------------------------------------
# A split family: one entry per variant
# ---------------------------------------------------------------------------

SHARD_1 = "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf"
SHARD_2 = "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf"


def _sharded_entry(
    *filenames: str,
    name: str = "unsloth/Qwen4-35B-A3B-GGUF",
    extra_pieces: list[ModelPiece] | None = None,
) -> ModelEntry:
    pieces = [
        ModelPiece(
            role="main",
            filename=filename,
            path=Path(f"/tmp/vault/{name}/{Path(filename).name}"),
            bytes=1_000_000_000,
        )
        for filename in filenames
    ]
    pieces.extend(extra_pieces or [])
    return ModelEntry(
        name=name,
        source="huggingface",
        pieces=pieces,
        total_bytes=1_000_000_000 * len(pieces),
        directory=f"/tmp/vault/{name}",
        notes=[],
        extra={},
    )


def _sharded_catalog(entry: ModelEntry | None = None) -> Catalog:
    return Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[entry if entry is not None else _sharded_entry(SHARD_1, SHARD_2)],
    )


def _sharded_options(tmp_path: Path) -> BuildOptions:
    return BuildOptions(repo_root=tmp_path, engine_options=(_engine_option("/opt/llama-server"),))


def test_a_sharded_entry_is_one_file_set() -> None:
    file_sets = detect_file_sets(_sharded_entry(SHARD_1, SHARD_2))

    assert len(file_sets) == 1
    assert len(file_sets[0].shards) == 2
    assert file_sets[0].family == "Qwen4-35B-A3B-UD-Q4_K_M"


def test_the_entry_id_of_a_sharded_family_is_the_stem(tmp_path: Path) -> None:
    matches = list(
        walk_models(
            _sharded_catalog(),
            Recipes(default=_recipe(), matchable=[]),
            options=_sharded_options(tmp_path),
        )
    )

    assert [match.entry_id for match in matches] == ["qwen4-35b-a3b-ud-q4-k-m"]


def test_the_display_name_of_a_sharded_family_is_the_variant(tmp_path: Path) -> None:
    configs = evaluate_all(
        _sharded_catalog(),
        Recipes(default=_recipe(), matchable=[]),
        options=_sharded_options(tmp_path),
    )

    assert configs["qwen4-35b-a3b-ud-q4-k-m"].name == "Qwen4-35B-A3B-UD-Q4_K_M"


def test_an_override_on_the_legacy_per_shard_id_reaches_the_family(tmp_path: Path) -> None:
    overrides = {"qwen4-35b-a3b-ud-q4-k-m-00001-of-00002": {"ctx_size": 4096}}

    configs = evaluate_all(
        _sharded_catalog(),
        Recipes(default=_recipe(), matchable=[]),
        overrides,
        options=_sharded_options(tmp_path),
    )

    assert configs["qwen4-35b-a3b-ud-q4-k-m"].knobs["ctx_size"] == 4096


def test_an_override_on_the_family_id_reaches_the_family(tmp_path: Path) -> None:
    overrides = {"qwen4-35b-a3b-ud-q4-k-m": {"ctx_size": 4096}}

    configs = evaluate_all(
        _sharded_catalog(),
        Recipes(default=_recipe(), matchable=[]),
        overrides,
        options=_sharded_options(tmp_path),
    )

    assert configs["qwen4-35b-a3b-ud-q4-k-m"].knobs["ctx_size"] == 4096


def test_the_recipe_that_matches_the_repo_serves_the_family(tmp_path: Path) -> None:
    entry = _sharded_entry(
        "Qwen3.8-27B-MXFP4-00001-of-00002.gguf",
        "Qwen3.8-27B-MXFP4-00002-of-00002.gguf",
        name="org/Qwen3.8-27B-MXFP4",
    )

    matches = list(
        walk_models(
            _sharded_catalog(entry),
            Recipes.load(BUNDLED_RECIPES_PATH),
            options=BuildOptions(repo_root=tmp_path),
        )
    )

    assert matches
    assert all(match.recipe.name.startswith("qwen-3.8-27b-") for match in matches)


# ---------------------------------------------------------------------------
# The golden: a single-file model renders exactly as it did
# ---------------------------------------------------------------------------

GOLDEN_BLOB = "6f9a1c2e3d4b5a6c7d8e9f0a1b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d3e4f"

GOLDEN_CONFIG = f"""healthCheckTimeout: 60
logLevel: info
generated_at: '2026-01-01T00:00:00+00:00'
root: /vault
models:
  single-model-gguf-q4-k-m:
    name: Single-Model-GGUF-Q4_K_M
    cmd: |
      /opt/llama-server/llama-server \\
        --model /vault/org/Single-Model-GGUF/blobs/{GOLDEN_BLOB} \\
        --fit-ctx 131072 --parallel 1 \\
        --kv-unified \\
        --jinja \\
        -fa on \\
        --ctx-checkpoints 4 \\
        --cache-ram 16384 \\
        --port ${{PORT}} \\
        --host 127.0.0.1 \\
        --temp 0.7 --top-p 0.95
    proxy: http://127.0.0.1:${{PORT}}
    ttl: 0
    resolved_from: default
    env:
    - CUDA_VISIBLE_DEVICES=0
"""


def _golden_catalog() -> Catalog:
    return Catalog(
        root="/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                name="org/Single-Model-GGUF",
                source="huggingface",
                pieces=[
                    ModelPiece(
                        role="main",
                        filename="Single-Model-GGUF-Q4_K_M.gguf",
                        path=Path(f"/vault/org/Single-Model-GGUF/blobs/{GOLDEN_BLOB}"),
                        bytes=1_000_000_000,
                    )
                ],
                total_bytes=1_000_000_000,
                directory="/vault/org/Single-Model-GGUF",
                notes=[],
                extra={},
            )
        ],
    )


def _golden_recipes() -> Recipes:
    return Recipes(
        default=Recipe(
            name="default",
            engine="llama-server",
            knobs={
                "sampling": {"temp": 0.7, "top_p": 0.95},
                "ctx_min": 131072,
                "parallel": 1,
            },
            reasoning_effort=["none", "low", "high"],
        ),
        matchable=[],
    )


def _golden_options() -> BuildOptions:
    return BuildOptions(
        repo_root=Path("/repo"),
        engine_options=(_engine_option("/opt/llama-server/llama-server"),),
        device=GpuDevice(vendor="nvidia", index=0, label="RTX 2060"),
    )


def test_the_config_of_a_single_file_model_is_byte_identical() -> None:
    """The 99% case did not move: the generated config is the same bytes."""
    entries = build_config(
        _golden_catalog(),
        _golden_recipes(),
        options=_golden_options(),
    )
    payload = emit_payload(
        entries,
        root="/vault",
        generated_at="2026-01-01T00:00:00+00:00",
    )

    text = yaml.safe_dump(payload, sort_keys=False, default_flow_style=False, width=10000)

    assert text == GOLDEN_CONFIG


def _golden_untagged_recipes() -> Recipes:
    """The same recipe, naming no engine: the engine that runs the model renders it."""
    return Recipes(
        default=Recipe(
            name="default",
            knobs={
                "sampling": {"temp": 0.7, "top_p": 0.95},
                "ctx_min": 131072,
                "parallel": 1,
            },
            reasoning_effort=["none", "low", "high"],
        ),
        matchable=[],
    )


def test_the_config_of_an_untagged_single_file_model_is_byte_identical() -> None:
    """The recipe names no engine: the engine the option runs is the engine that renders."""
    entries = build_config(
        _golden_catalog(),
        _golden_untagged_recipes(),
        options=_golden_options(),
    )
    payload = emit_payload(
        entries,
        root="/vault",
        generated_at="2026-01-01T00:00:00+00:00",
    )

    text = yaml.safe_dump(payload, sort_keys=False, default_flow_style=False, width=10000)

    assert text == GOLDEN_CONFIG


# ---------------------------------------------------------------------------
# Two engines for one kind: the engine that runs is the engine that renders
# ---------------------------------------------------------------------------


class _SecondEngine(EngineModule):
    """A second engine for the gguf kind: the llamacpp2 hypothetical."""

    engine_type = "llamacpp2"
    model_kinds = ("gguf",)

    def knob_spec(self) -> EngineKnobSpec:
        # The engine declares a knob the llama-server also has: the
        # recipe's knob must not reach this engine.
        return EngineKnobSpec(
            knobs=(EngineKnob(name="ctx_min", label="Fit context", kind="int", minimum=0),)
        )

    def render(self, request: EngineRenderRequest) -> EngineCommand:
        model = request.files.main if request.files is not None else None
        return EngineCommand(cmd=f"llamacpp2 --model {model}")

    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo:
        return AgentModelInfo()


@pytest.fixture
def two_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register a second engine that serves the gguf kind."""
    engines.engine_module("llama-server")  # the discovery before the patch
    monkeypatch.setitem(engines._REGISTRY._modules, "llamacpp2", _SecondEngine())


def _second_engine_option() -> EngineOption:
    """The second engine's option: the artefact the cascade may pick."""
    return EngineOption(
        name="llamacpp2-cuda",
        engine_type="llamacpp2",
        key="llamacpp2-cuda",
        backend="cuda",
        model_kinds=("gguf",),
        identity=EngineIdentity(
            deployment=Deployment.CONTAINER, ref="ghcr.io/someone/llamacpp2:server-cuda"
        ),
        order=1,
    )


def test_the_untagged_recipe_survives_two_engines_for_one_kind(
    two_engines: None, tmp_path: Path
) -> None:
    """The recipe names no engine: the kind's engines are two, and that is no error."""
    options = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option("/opt/llama-server"), _second_engine_option()),
    )

    config = _evaluate(_recipe(name="default"), options)

    assert config.engine_type == "llama-server"


def test_the_module_follows_the_selected_option(two_engines: None, tmp_path: Path) -> None:
    """The engine that runs the model is the engine that renders it."""
    options = BuildOptions(
        repo_root=tmp_path,
        engine_options=(_engine_option("/opt/llama-server"), _second_engine_option()),
        service_engine_keys={"gguf": "llamacpp2-cuda"},
    )

    config = _evaluate(_recipe(name="default"), options)

    selection = config.engine_selection
    assert selection is not None
    assert selection.option is not None
    assert selection.option.engine_type == "llamacpp2"
    assert config.engine_type == "llamacpp2"
    assert config.cmd == "llamacpp2 --model /tmp/vault/test/foo/m.gguf"


# ---------------------------------------------------------------------------
# One entry per family: the family is served by one engine
# ---------------------------------------------------------------------------


def _family_catalog(name: str = "org/Qwen4-35B-A3B") -> Catalog:
    """One catalog entry: one model family."""
    return Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[_gguf_entry(name)],
    )


def _one_engine_recipes() -> Recipes:
    """One recipe for the family."""
    return Recipes(
        default=Recipe(name="default"),
        matchable=[Recipe(name="qwen4-35b", match="qwen4", engine="llama-server")],
    )


def _two_engine_recipes() -> Recipes:
    """One family, two recipes: one per engine."""
    return Recipes(
        default=Recipe(name="default"),
        matchable=[
            Recipe(name="qwen4-35b", match="qwen4", engine="llama-server"),
            Recipe(name="qwen4-35b-llamacpp2", match="qwen4", engine="llamacpp2"),
        ],
    )


def _two_engine_options(tmp_path: Path, **overrides: Any) -> BuildOptions:
    """The options of two engines that serve the gguf kind."""
    values: dict[str, Any] = {
        "repo_root": tmp_path,
        "engine_options": (_engine_option("/opt/llama-server"), _second_engine_option()),
    }
    values.update(overrides)
    return BuildOptions(**values)


def test_a_single_engine_family_produces_one_entry(tmp_path: Path) -> None:
    """One recipe for the family: one entry."""
    entries = build_config(
        _family_catalog(),
        _one_engine_recipes(),
        options=BuildOptions(
            repo_root=tmp_path,
            engine_options=(_engine_option("/opt/llama-server"),),
        ),
    )

    assert len(entries) == 1


def test_a_two_engine_family_produces_one_entry(two_engines: None, tmp_path: Path) -> None:
    """Two engines for one family: one entry, not two.

    The family's weights are served once, by one engine (ADR-060).
    """
    entries = build_config(
        _family_catalog(),
        _two_engine_recipes(),
        options=_two_engine_options(tmp_path),
    )

    assert len(entries) == 1


def test_the_cascade_picks_the_engine_that_serves_the_family(
    two_engines: None, tmp_path: Path
) -> None:
    """The operator's choice for the kind decides which engine serves the family."""
    entries = build_config(
        _family_catalog(),
        _two_engine_recipes(),
        options=_two_engine_options(tmp_path, service_engine_keys={"gguf": "llamacpp2-cuda"}),
    )

    assert len(entries) == 1
    _entry_id, payload = entries[0]
    assert "llamacpp2" in str(payload["cmd"])


def test_the_siblings_of_one_engine_still_both_emit(tmp_path: Path) -> None:
    """Two use-case variants on one engine: two entries.

    The siblings are the same family on the same engine (a thinking and
    an instruct variant). They are not the two-engines-for-one-family
    case, and they both serve the family (ADR-060).
    """
    recipes = Recipes(
        default=Recipe(name="default"),
        matchable=[
            Recipe(name="qwen3.6-thinking", match="qwen3.6", engine="llama-server"),
            Recipe(name="qwen3.6-instruct", match="qwen3.6", engine="llama-server"),
        ],
    )
    entries = build_config(
        _family_catalog("org/Qwen3.6-35B-A3B"),
        recipes,
        options=BuildOptions(
            repo_root=tmp_path,
            engine_options=(_engine_option("/opt/llama-server"),),
        ),
    )

    assert len(entries) == 2


def test_the_resolver_picks_one_recipe_for_a_two_engine_family(
    two_engines: None, tmp_path: Path
) -> None:
    """The resolver itself drops the recipe of the engine that lost."""
    path = tmp_path / "recipes.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "recipes": {
                    "default": {"knobs": {"ctx_min": 8192}},
                    "qwen4-35b": {"match": "qwen4", "engine": "llama-server"},
                    "qwen4-35b-llamacpp2": {"match": "qwen4", "engine": "llamacpp2"},
                }
            }
        )
    )
    recipes = Recipes.load(path)

    with pytest.warns(UserWarning) as record:
        resolved = recipes.resolve("org/Qwen4-35B-A3B")

    assert [recipe.name for recipe in resolved.matched] == ["qwen4-35b"]
    assert any("qwen4-35b-llamacpp2" in str(item.message) for item in record)


def test_the_legacy_path_reports_an_ignored_engine_override(tmp_path: Path) -> None:
    """No engine option serves the kind: the override cannot be honoured.

    The legacy path keeps the managed binaries out of the cascade, so
    an override naming one is ignored — and says so.
    """
    report = evaluate_all_report(
        _family_catalog(),
        Recipes(default=Recipe(name="default"), matchable=[]),
        overrides={"qwen4-35b-a3b": {"engine": "cuda"}},
        options=BuildOptions(repo_root=tmp_path),
    )

    assert not report.errors
    config = report.configs["qwen4-35b-a3b"]
    selection = config.engine_selection
    assert selection is not None
    assert selection.option is None
    warnings = " ".join(selection.warnings)
    assert "cuda" in warnings
    assert "ignored" in warnings


def test_the_override_wins_and_the_recipe_knobs_are_dropped(
    two_engines: None, tmp_path: Path
) -> None:
    """A per-model override naming another engine: it wins.

    The recipe's knobs belong to the engine that was not selected, so
    they are dropped, and the clash is reported (ADR-060).
    """
    recipes = Recipes(
        default=Recipe(name="default"),
        matchable=[
            Recipe(
                name="qwen4-35b",
                match="qwen4",
                engine="llama-server",
                knobs={"ctx_min": 131072, "kv_cache": "q8_0"},
                reasoning_effort=["low", "high"],
            )
        ],
    )
    report = evaluate_all_report(
        _family_catalog(),
        recipes,
        overrides={"qwen4-35b-a3b": {"engine": "llamacpp2-cuda"}},
        options=_two_engine_options(tmp_path),
    )

    assert not report.errors
    config = report.configs["qwen4-35b-a3b"]
    assert config.engine_type == "llamacpp2"
    assert config.cmd.startswith("llamacpp2 ")
    # The recipe's knobs belong to the llama-server engine: they are gone.
    assert config.knobs.get("ctx_min") is None
    assert "kv_cache" not in config.knobs
    # The recipe's engine-agnostic fields are not knobs: they stay.
    assert config.reasoning_effort == ["low", "high"]
    selection = config.engine_selection
    assert selection is not None
    assert selection.source == "override"
    warnings = " ".join(selection.warnings)
    assert "qwen4-35b" in warnings
    assert "llama-server" in warnings
    assert "llamacpp2" in warnings
    assert "kv_cache" in warnings


# ---------------------------------------------------------------------------
# The projector and the draft belong to a family
# ---------------------------------------------------------------------------


def _mmproj(filename: str) -> ModelPiece:
    return ModelPiece(
        role="mmproj",
        filename=filename,
        path=Path(f"/tmp/vault/{Path(filename).name}"),
        bytes=1,
    )


def _mtp(filename: str) -> ModelPiece:
    return ModelPiece(
        role="mtp",
        filename=filename,
        path=Path(f"/tmp/vault/{Path(filename).name}"),
        bytes=1,
    )


def test_a_projector_in_the_family_directory_serves_that_family() -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        extra_pieces=[_mmproj("UD-Q4_K_M/mmproj-Q4_K_M.gguf")],
    )

    files = detect_file_sets(entry)[0]

    assert files.mmproj is not None
    assert files.mmproj_name == "mmproj-Q4_K_M.gguf"


def test_the_repo_root_projector_serves_every_family() -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf",
        extra_pieces=[_mmproj("mmproj-BF16.gguf")],
    )

    file_sets = detect_file_sets(entry)

    assert len(file_sets) == 2
    assert all(files.mmproj is not None for files in file_sets)
    assert all(files.mmproj_name == "mmproj-BF16.gguf" for files in file_sets)


def test_the_first_projector_by_name_serves_the_families() -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        extra_pieces=[_mmproj("mmproj-F32.gguf"), _mmproj("mmproj-BF16.gguf")],
    )

    files = detect_file_sets(entry)[0]

    assert files.mmproj_name == "mmproj-BF16.gguf"


def test_the_draft_serves_the_family_whose_quantisation_it_names() -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf",
        extra_pieces=[_mtp("MTP/mtp-Qwen4-35B-A3B-Q4_K.gguf")],
    )

    file_sets = {files.family: files for files in detect_file_sets(entry)}

    assert file_sets["Qwen4-35B-A3B-UD-Q4_K_M"].draft is not None
    assert file_sets["Qwen4-35B-A3B-UD-Q5_K_M"].draft is None


def test_no_draft_is_attached_when_the_match_is_not_unambiguous() -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf",
        extra_pieces=[_mtp("MTP/mtp-Something-Else-Q8_0.gguf"), _mtp("MTP/mtp-Other-Q6_K.gguf")],
    )

    file_sets = detect_file_sets(entry)

    assert len(file_sets) == 2
    assert all(files.draft is None for files in file_sets)


def test_a_single_family_takes_the_single_draft() -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        extra_pieces=[_mtp("MTP/mtp-Something-Else.gguf")],
    )

    files = detect_file_sets(entry)[0]

    assert files.draft is not None
    assert files.draft_name == "mtp-Something-Else.gguf"


def test_a_family_without_a_draft_emits_no_draft_flags(tmp_path: Path) -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf",
        extra_pieces=[_mtp("MTP/mtp-Qwen4-35B-A3B-Q4_K.gguf")],
    )

    configs = evaluate_all(
        _sharded_catalog(entry),
        Recipes(default=_recipe(spec={"type": "draft-mtp", "n_max": 2}), matchable=[]),
        options=_sharded_options(tmp_path),
    )

    assert "--spec-type draft-mtp" in configs["qwen4-35b-a3b-ud-q4-k-m"].cmd
    assert "--spec-type" not in configs["qwen4-35b-a3b-ud-q5-k-m"].cmd
