"""Tests for the pi-agent ``models.json`` emitter.

The exporter reads straight off :class:`EvaluatedConfig`; tests
construct synthetic configs and exercise the structured-pipeline path.
No on-disk ``config.yaml`` is involved.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece
from genesis_worker.services.llama_swap.export_pi_config import (
    DEFAULT_CONTEXT_WINDOW,
    FALLBACK_PROVIDER_NAME,
    build_provider_from_configs,
    write_models_json,
)
from genesis_worker.services.llama_swap.generate_config import EvaluatedConfig

# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------


def _cfg(
    entry_id: str = "m",
    *,
    name: str | None = None,
    ctx_min: int | None = None,
    ctx_size: int | None = None,
    mmproj: bool = False,
    chat_template_kwargs: dict | None = None,
    reasoning_effort: list[str] | None = None,
) -> EvaluatedConfig:
    """Build a synthetic EvaluatedConfig for pi-export tests.

    The fields exercised here are the ones the pi exporter reads.
    Everything else is left at sensible defaults.
    """
    from genesis_worker.services.llama_swap.engines.base import AgentModelInfo
    from genesis_worker.services.llama_swap.generate_config import DetectedFileSet

    kwargs = chat_template_kwargs or {}
    return EvaluatedConfig(
        name=name or entry_id,
        entry_id=entry_id,
        matched_recipe=None,
        files=DetectedFileSet(
            main=Path("/tmp/m.gguf"),
            filename=f"{entry_id}.gguf",
            mmproj=Path("/tmp/p.gguf") if mmproj else None,
            draft=None,
            is_mtp=False,
            weight_bytes=0,
        ),
        knobs={},
        provenance={},
        cmd="",
        agent=AgentModelInfo(
            context_window=ctx_size if ctx_size is not None else ctx_min,
            has_vision=mmproj,
            reasoning_vocabulary=tuple(reasoning_effort or ()),
            thinking_disabled=kwargs.get("enable_thinking") is False,
        ),
        reasoning_effort=reasoning_effort,
    )


def _provider(configs: dict) -> dict:
    """Wrap ``build_provider_from_configs`` and pick out the inner provider dict."""
    out = build_provider_from_configs(configs)
    assert "providers" in out
    assert len(out["providers"]) == 1
    return next(iter(out["providers"].values()))


# ---------------------------------------------------------------------------
# build_provider_from_configs() shape
# ---------------------------------------------------------------------------


def test_build_provider_returns_providers_dict() -> None:
    inner = _provider({"m1": _cfg("m1")})
    assert inner["api"] == "openai-completions"
    assert inner["apiKey"] == "local"
    assert inner["compat"]["supportsDeveloperRole"] is False
    assert inner["compat"]["supportsReasoningEffort"] is True
    assert inner["compat"]["maxTokensField"] == "max_tokens"


def test_build_provider_explicit_provider_is_verbatim() -> None:
    """An explicit provider name is the key a gateway holds the node under —
    it must not be slugged."""
    out = build_provider_from_configs({}, provider="My Box 2")
    assert next(iter(out["providers"])) == "My Box 2"


def test_build_provider_derived_key_is_slugged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an explicit provider the key comes from this host's name."""
    monkeypatch.setattr("socket.gethostname", lambda: "My Box 2")
    out = build_provider_from_configs({})
    assert next(iter(out["providers"])) == "my-box-2"


def test_build_provider_derived_key_falls_back_when_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "---")
    out = build_provider_from_configs({})
    # _slug("---") is empty -> FALLBACK_PROVIDER_NAME
    assert next(iter(out["providers"])) == FALLBACK_PROVIDER_NAME


def test_build_provider_explicit_provider_prefixes_model_ids() -> None:
    out = build_provider_from_configs(
        {"qwen-27B": _cfg("qwen-27B", name="Qwen 27B")}, provider="p3"
    )
    inner = out["providers"]["p3"]
    assert inner["models"][0]["id"] == "p3/qwen-27B"
    assert inner["models"][0]["name"] == "p3/Qwen 27B"


def test_build_provider_explicit_provider_keeps_metadata_verbatim() -> None:
    """Prefixing touches id and name only — the metadata is copied as-is."""
    standalone = _provider({"m": _cfg("m", ctx_size=40960, mmproj=True)})
    addressed = build_provider_from_configs(
        {"m": _cfg("m", ctx_size=40960, mmproj=True)}, provider="p3"
    )["providers"]["p3"]
    for field in ("contextWindow", "input", "maxTokens", "reasoning", "cost"):
        assert addressed["models"][0][field] == standalone["models"][0][field]


def test_build_provider_without_provider_keeps_bare_ids() -> None:
    """The standalone shape (no provider) keeps bare model ids."""
    inner = _provider({"m": _cfg("m")})
    assert inner["models"][0]["id"] == "m"
    assert inner["models"][0]["name"] == "m"


def test_build_provider_default_base_url() -> None:
    """Default base_url falls back to the worker's hostname (not 127.0.0.1),
    so pi-agent on another machine reaches llama-swap."""
    inner = _provider({"m": _cfg("m")})
    assert inner["baseUrl"].endswith("/v1")
    assert "127.0.0.1" not in inner["baseUrl"]


def test_build_provider_explicit_base_url() -> None:
    out = build_provider_from_configs({}, base_url="http://example.com:9000")
    inner = next(iter(out["providers"].values()))
    assert inner["baseUrl"] == "http://example.com:9000/v1"


def test_build_provider_base_url_strips_and_appends_v1() -> None:
    out = build_provider_from_configs({}, base_url="http://example.com:9000/")
    inner = next(iter(out["providers"].values()))
    assert inner["baseUrl"] == "http://example.com:9000/v1"


def test_build_provider_env_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PI_BASE_URL", "http://envhost:1234")
    inner = _provider({"m": _cfg("m")})
    assert inner["baseUrl"] == "http://envhost:1234/v1"


def test_build_provider_env_base_url_with_v1_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the env var already ends with /v1, don't double-append."""
    monkeypatch.setenv("PI_BASE_URL", "http://envhost:1234/v1")
    inner = _provider({"m": _cfg("m")})
    assert inner["baseUrl"] == "http://envhost:1234/v1"


def test_build_provider_empty_configs_emits_empty_models_list() -> None:
    inner = _provider({})
    assert inner["models"] == []


# ---------------------------------------------------------------------------
# Model field derivation
# ---------------------------------------------------------------------------


def test_model_id_and_name() -> None:
    inner = _provider({"alpha-1": _cfg("alpha-1", name="Alpha One")})
    models = inner["models"]
    assert len(models) == 1
    assert models[0]["id"] == "alpha-1"
    assert models[0]["name"] == "Alpha One"


def test_model_defaults_name_to_id_when_missing() -> None:
    inner = _provider({"naked": _cfg("naked", name="naked")})
    assert inner["models"][0]["name"] == "naked"


def test_model_context_window_from_ctx_size() -> None:
    """When ctx_size is set, it wins (the user-set cap)."""
    inner = _provider({"m": _cfg("m", ctx_size=40960)})
    assert inner["models"][0]["contextWindow"] == 40960


def test_model_context_window_from_ctx_min_when_no_ctx_size() -> None:
    inner = _provider({"m": _cfg("m", ctx_min=65536)})
    assert inner["models"][0]["contextWindow"] == 65536


def test_model_context_window_prefers_ctx_size_over_ctx_min() -> None:
    """The cap (-c) beats the floor (--fit-ctx) when both are set."""
    inner = _provider({"m": _cfg("m", ctx_min=131072, ctx_size=40960)})
    assert inner["models"][0]["contextWindow"] == 40960


def test_model_context_window_falls_back_to_default() -> None:
    """Neither set: DEFAULT_CONTEXT_WINDOW (84k)."""
    inner = _provider({"m": _cfg("m")})
    assert inner["models"][0]["contextWindow"] == DEFAULT_CONTEXT_WINDOW
    assert DEFAULT_CONTEXT_WINDOW == 84000


def test_model_input_image_when_mmproj() -> None:
    inner = _provider({"m": _cfg("m", mmproj=True)})
    assert inner["models"][0]["input"] == ["text", "image"]


def test_model_input_text_only_when_no_mmproj() -> None:
    inner = _provider({"m": _cfg("m", mmproj=False)})
    assert inner["models"][0]["input"] == ["text"]


def test_model_max_tokens_constant() -> None:
    inner = _provider({"m": _cfg("m")})
    assert inner["models"][0]["maxTokens"] == 16384


def test_model_cost_zeros() -> None:
    inner = _provider({"m": _cfg("m")})
    cost = inner["models"][0]["cost"]
    assert cost == {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}


def test_model_reasoning_default_true() -> None:
    inner = _provider({"m": _cfg("m")})
    assert inner["models"][0]["reasoning"] is True


def test_model_reasoning_false_when_enable_thinking_false() -> None:
    inner = _provider({"m": _cfg("m", chat_template_kwargs={"enable_thinking": False})})
    assert inner["models"][0]["reasoning"] is False


def test_model_reasoning_false_when_instruct_in_id() -> None:
    inner = _provider({"qwen-instruct": _cfg("qwen-instruct")})
    assert inner["models"][0]["reasoning"] is False


def test_model_reasoning_true_with_heretic_guardrail() -> None:
    """An unrelated chat_template_kwargs value doesn't disable reasoning."""
    inner = _provider({"m": _cfg("m", chat_template_kwargs={"preserve_thinking": True})})
    assert inner["models"][0]["reasoning"] is True


# ---------------------------------------------------------------------------
# thinkingLevelMap (reasoning effort export)
# ---------------------------------------------------------------------------

QWEN_VOCAB = ["none", "minimal", "low", "high", "xhigh"]


def _map(entry_id: str = "m", **kw) -> dict | None:
    inner = _provider({entry_id: _cfg(entry_id, **kw)})
    return inner["models"][0].get("thinkingLevelMap")


def test_thinking_level_map_from_recorded_vocabulary() -> None:
    assert _map(reasoning_effort=QWEN_VOCAB) == {
        "off": "none",
        "minimal": "none",
        "low": "low",
        "high": "high",
        "xhigh": "xhigh",
        "medium": "high",
    }


def test_thinking_level_map_interpolates_medium_to_high() -> None:
    """A vocabulary with ``high`` but no ``medium`` maps medium to high."""
    assert _map(reasoning_effort=["none", "low", "high"]) == {
        "off": "none",
        "minimal": "none",
        "low": "low",
        "medium": "high",
        "high": "high",
        "xhigh": None,
    }


def test_thinking_level_map_never_emits_raw_medium() -> None:
    """A raw ``medium`` in the vocabulary is ignored; ``medium`` only
    ever appears as an interpolation to ``high``."""
    level_map = _map(reasoning_effort=["none", "medium", "high"]) or {}
    assert level_map["medium"] == "high"


def test_thinking_level_map_never_emits_max() -> None:
    """``max`` is not mapped even when the vocabulary contains it;
    pi clamps max->xhigh itself."""
    assert "max" not in (_map(reasoning_effort=["none", "low", "high", "xhigh", "max"]) or {})
    assert "max" not in (_map() or {})


def test_thinking_level_map_absent_when_unrecorded() -> None:
    """No recorded vocabulary: no map at all — the exporter never guesses
    a vocabulary (ADR-060)."""
    assert _map() is None


def test_thinking_level_map_absent_when_not_reasoning_enable_thinking_false() -> None:
    assert (
        "thinkingLevelMap"
        not in _provider(
            {
                "m": _cfg(
                    "m",
                    chat_template_kwargs={"enable_thinking": False},
                    reasoning_effort=QWEN_VOCAB,
                )
            }
        )["models"][0]
    )


def test_thinking_level_map_absent_when_not_reasoning_instruct_id() -> None:
    assert (
        "thinkingLevelMap"
        not in _provider({"qwen-instruct": _cfg("qwen-instruct", reasoning_effort=QWEN_VOCAB)})[
            "models"
        ][0]
    )


def test_thinking_level_map_off_word_detection() -> None:
    assert (_map(reasoning_effort=["off", "low", "high"]) or {})["off"] == "off"
    assert (_map(reasoning_effort=["minimal", "low", "high"]) or {})["off"] == "minimal"
    assert (_map(reasoning_effort=["none", "low", "high"]) or {})["off"] == "none"


def test_thinking_level_map_hides_off_without_off_word() -> None:
    """No off-word in the vocabulary: ``off``/``minimal`` are hidden with
    explicit ``null`` while the levels that exist stay exported (ADR-060)."""
    assert _map(reasoning_effort=["low", "medium", "high", "xhigh"]) == {
        "off": None,
        "minimal": None,
        "low": "low",
        "medium": "high",
        "high": "high",
        "xhigh": "xhigh",
    }


def test_thinking_level_map_null_for_absent_levels() -> None:
    """Levels absent from the vocabulary are ``null``, not omitted."""
    assert _map(reasoning_effort=["none", "low"]) == {
        "off": "none",
        "minimal": "none",
        "low": "low",
        "medium": None,
        "high": None,
        "xhigh": None,
    }


# ---------------------------------------------------------------------------
# write_models_json
# ---------------------------------------------------------------------------


def test_write_models_json_creates_new_file(tmp_path: Path) -> None:
    target = tmp_path / "models.json"
    provider = {"providers": {"x": {"baseUrl": "http://h/v1", "models": []}}}
    assert write_models_json(target, provider) is True
    assert target.is_file()
    assert json_loads(target) == provider


def test_write_models_json_preserves_mtime_when_unchanged(tmp_path: Path) -> None:
    target = tmp_path / "models.json"
    provider = {"providers": {}}
    # Initial write primes the file with the emitter's exact format.
    write_models_json(target, provider)
    mtime_before = target.stat().st_mtime_ns
    assert write_models_json(target, provider) is False
    mtime_after = target.stat().st_mtime_ns
    assert mtime_after == mtime_before


def test_write_models_json_overwrites_when_changed(tmp_path: Path) -> None:
    target = tmp_path / "models.json"
    target.write_text('{"providers": {}}\n')
    provider = {"providers": {"x": {"baseUrl": "http://h/v1", "models": []}}}
    assert write_models_json(target, provider) is True
    assert json_loads(target) == provider


def json_loads(path: Path) -> dict:
    import json

    return json.loads(path.read_text())


# ---------------------------------------------------------------------------
# A split family: one model in the export
# ---------------------------------------------------------------------------

SHARD_1 = "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf"
SHARD_2 = "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf"


def _sharded_entry(*filenames: str, projector: bool = False) -> ModelEntry:
    pieces = [
        ModelPiece(
            role="main",
            filename=filename,
            path=Path(f"/tmp/vault/unsloth/{Path(filename).name}"),
            bytes=1_000_000_000,
        )
        for filename in filenames
    ]
    if projector:
        pieces.append(
            ModelPiece(
                role="mmproj",
                filename="mmproj-BF16.gguf",
                path=Path("/tmp/vault/unsloth/mmproj-BF16.gguf"),
                bytes=1,
            )
        )
    return ModelEntry(
        name="unsloth/Qwen4-35B-A3B-GGUF",
        source="huggingface",
        pieces=pieces,
        total_bytes=1_000_000_000 * len(pieces),
        directory="/tmp/vault/unsloth",
        notes=[],
        extra={},
    )


def _export_of(entry: ModelEntry, tmp_path: Path) -> dict:
    from genesis_worker.services.llama_swap.generate_config import BuildOptions, evaluate_all
    from genesis_worker.services.llama_swap.recipes import Recipe, Recipes

    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[entry],
    )
    configs = evaluate_all(
        catalog,
        Recipes(default=Recipe(name="default"), matchable=[]),
        options=BuildOptions(repo_root=tmp_path),
    )
    return _provider(configs)


def test_the_export_lists_one_model_for_a_sharded_family(tmp_path: Path) -> None:
    inner = _export_of(_sharded_entry(SHARD_1, SHARD_2), tmp_path)

    assert [model["id"] for model in inner["models"]] == ["qwen4-35b-a3b-ud-q4-k-m"]


def test_the_projector_serves_every_family_of_the_entry(tmp_path: Path) -> None:
    entry = _sharded_entry(
        SHARD_1,
        SHARD_2,
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
        "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf",
        projector=True,
    )

    inner = _export_of(entry, tmp_path)

    assert [model["id"] for model in inner["models"]] == [
        "qwen4-35b-a3b-ud-q4-k-m",
        "qwen4-35b-a3b-ud-q5-k-m",
    ]
    assert all(model["input"] == ["text", "image"] for model in inner["models"])
