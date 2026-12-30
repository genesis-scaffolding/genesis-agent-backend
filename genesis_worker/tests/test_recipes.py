"""Tests for recipes schema, loader, and longest-match resolver."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from genesis_worker.services.llama_swap.recipes import (
    BUNDLED_RECIPES_PATH,
    Recipe,
    Recipes,
    merge_recipes,
)


def test_bundled_default_recipe_has_no_binary() -> None:
    """spec-007: the default recipe's binary field is removed; the framework
    resolves the binary from the installable state instead."""
    body = yaml.safe_load(BUNDLED_RECIPES_PATH.read_text())
    default = body["recipes"]["default"]
    assert "binary" not in default, (
        "default recipe should not pin a binary; the framework manages it. "
        f"Found: {default.get('binary')!r}"
    )


@pytest.fixture
def recipes_yaml(tmp_path: Path) -> Path:
    """A representative recipes.yaml covering the shadowing + sibling cases."""
    body = {
        "recipes": {
            "default": {
                "knobs": {
                    "binary": "vendor/llama.cpp/build/bin/llama-server",
                    "ctx_min": 131072,
                    "parallel": 1,
                    "sampling": {"temp": 0.8, "top_p": 0.95, "top_k": 40},
                },
            },
            "qwen3.6-thinking": {
                "match": "qwen3.6",
                "knobs": {
                    "sampling": {"temp": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0},
                    "chat_template_kwargs": {"preserve_thinking": True},
                    "spec": {"type": "draft-mtp", "n_max": 2},
                    "reasoning_budget": 12288,
                },
            },
            "qwen3.6-instruct": {
                "match": "qwen3.6",
                "knobs": {
                    "sampling": {"temp": 0.7, "top_p": 0.8, "top_k": 20, "presence_penalty": 1.5},
                    "chat_template_kwargs": {"enable_thinking": False},
                    "spec": {"type": "draft-mtp", "n_max": 2, "p_min": 0.75},
                    "reasoning_budget": 0,
                },
            },
            "qwen3.6-27b-thinking": {
                "match": "qwen3.6-27b",
                "knobs": {
                    "sampling": {"temp": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0},
                    "kv_cache": "q8_0",
                    "mmproj_offload": True,
                },
            },
            "bonsai": {
                "match": "bonsai",
                "knobs": {
                    "binary": "vendor/prism-llama.cpp/build/bin/llama-server",
                    "sampling": {"temp": 0.7, "top_p": 0.95, "top_k": 20},
                    "kv_cache": "q8_0",
                    "ctx_min": 150000,
                },
            },
            "lfm2": {
                "match": "lfm2",
                "knobs": {
                    "sampling": {"temp": 0.1, "top_k": 50, "repeat_penalty": 1.1},
                    "ctx_min": 131072,
                },
            },
        },
    }
    path = tmp_path / "recipes.yaml"
    path.write_text(yaml.safe_dump(body))
    return path


def test_load_splits_default_and_matchable(recipes_yaml: Path) -> None:
    r = Recipes.load(recipes_yaml)
    assert r.default is not None
    assert r.default.name == "default"
    assert {m.name for m in r.matchable} == {
        "qwen3.6-thinking",
        "qwen3.6-instruct",
        "qwen3.6-27b-thinking",
        "bonsai",
        "lfm2",
    }


def test_resolve_qwen36_35b_emits_both_siblings(recipes_yaml: Path) -> None:
    r = Recipes.load(recipes_yaml)
    res = r.resolve("unsloth/Qwen3.6-35B-A3B-GGUF")
    assert {m.name for m in res.matched} == {"qwen3.6-thinking", "qwen3.6-instruct"}
    assert res.winner_keyword == "qwen36"


def test_resolve_qwen36_27b_shadows_qwen36(recipes_yaml: Path) -> None:
    """A more specific match wins; siblings within that scope still apply."""
    r = Recipes.load(recipes_yaml)
    res = r.resolve("unsloth/Qwen3.6-27B-MTP-GGUF")
    # qwen3.6-27b-thinking matches "qwen3.6-27b" which is a substring of "qwen3.6".
    # substring shadowing: qwen36 is shadowed by qwen3627b, so only qwen3.6-27b-thinking matches.
    assert {m.name for m in res.matched} == {"qwen3.6-27b-thinking"}
    assert res.winner_keyword == "qwen3627b"


def test_resolve_bonsai_uses_bonsai_recipe(recipes_yaml: Path) -> None:
    r = Recipes.load(recipes_yaml)
    res = r.resolve("prism-ml/Ternary-Bonsai-27B-gguf")
    assert res.winner_keyword == "bonsai"
    assert res.winner_recipe is not None
    assert res.winner_recipe.name == "bonsai"
    assert res.winner_recipe.knobs["binary"] == "vendor/prism-llama.cpp/build/bin/llama-server"


def test_resolve_unknown_falls_back_to_default(recipes_yaml: Path) -> None:
    r = Recipes.load(recipes_yaml)
    res = r.resolve("acme/rocinante-16b")
    assert res.winner_keyword == "default"
    assert res.winner_recipe is not None
    assert res.winner_recipe.name == "default"


def test_resolve_handles_dots_and_underscores(recipes_yaml: Path) -> None:
    """Normalization strips dots/underscores/hyphens so qwen3.6 still matches Qwen-3.6."""
    r = Recipes.load(recipes_yaml)
    res = r.resolve("acme/Qwen_3-6_22B-GGUF")
    assert res.winner_keyword == "qwen36"


def test_resolve_uses_default_when_no_recipes_match(tmp_path: Path) -> None:
    path = tmp_path / "recipes.yaml"
    path.write_text(yaml.safe_dump({"recipes": {"default": {"knobs": {"ctx_min": 8192}}}}))
    r = Recipes.load(path)
    res = r.resolve("anything")
    assert res.winner_keyword == "default"


def test_load_stamps_source(tmp_path: Path, recipes_yaml: Path) -> None:
    base = Recipes.load(recipes_yaml)
    assert base.default is not None
    assert base.default.source == "bundled"
    assert all(r.source == "bundled" for r in base.matchable)
    overlay = Recipes.load(recipes_yaml, source="override")
    assert overlay.default is not None
    assert overlay.default.source == "override"
    assert all(r.source == "override" for r in overlay.matchable)


def test_merge_recipes_overrides_by_name_and_appends_new(tmp_path: Path) -> None:
    base = Recipes.load(
        _recipes_yaml(
            tmp_path / "base.yaml",
            {
                "default": {"knobs": {"ctx_min": 8192}},
                "alpha": {"match": "alpha", "knobs": {"ctx_min": 1}},
                "beta": {"match": "beta", "knobs": {"ctx_min": 2}},
            },
        )
    )
    overlay = Recipes.load(
        _recipes_yaml(
            tmp_path / "overlay.yaml",
            {
                "alpha": {"match": "alpha", "knobs": {"ctx_min": 99}},
                "gamma": {"match": "gamma", "knobs": {"ctx_min": 3}},
            },
        ),
        source="override",
    )
    merged = merge_recipes(base, overlay)
    by_name = {r.name: r for r in merged.matchable}
    assert [r.name for r in merged.matchable] == ["alpha", "beta", "gamma"]
    assert by_name["alpha"].knobs["ctx_min"] == 99
    assert by_name["alpha"].source == "override"
    assert by_name["beta"].knobs["ctx_min"] == 2
    assert by_name["beta"].source == "bundled"
    assert by_name["gamma"].source == "override"


def test_merge_recipes_overlay_default_replaces(tmp_path: Path) -> None:
    base = Recipes.load(
        _recipes_yaml(tmp_path / "base.yaml", {"default": {"knobs": {"ctx_min": 1}}})
    )
    overlay = Recipes.load(
        _recipes_yaml(tmp_path / "overlay.yaml", {"default": {"knobs": {"ctx_min": 2}}}),
        source="override",
    )
    merged = merge_recipes(base, overlay)
    assert merged.default is not None
    assert merged.default.knobs["ctx_min"] == 2
    assert merged.default.source == "override"


def test_merge_recipes_keeps_base_default_when_overlay_has_none(tmp_path: Path) -> None:
    base = Recipes.load(
        _recipes_yaml(tmp_path / "base.yaml", {"default": {"knobs": {"ctx_min": 1}}})
    )
    overlay = Recipes.load(
        _recipes_yaml(tmp_path / "overlay.yaml", {"solo": {"match": "solo"}}),
        source="override",
    )
    merged = merge_recipes(base, overlay)
    assert merged.default is not None
    assert merged.default.knobs["ctx_min"] == 1
    assert merged.default.source == "bundled"


def test_resolve_preserves_source(tmp_path: Path) -> None:
    base = Recipes.load(
        _recipes_yaml(tmp_path / "base.yaml", {"default": {"knobs": {"ctx_min": 1}}})
    )
    overlay = Recipes.load(
        _recipes_yaml(tmp_path / "overlay.yaml", {"solo": {"match": "solo"}}),
        source="override",
    )
    merged = merge_recipes(base, overlay)
    winner = merged.resolve("Solo-7B").winner_recipe
    assert winner is not None and winner.source == "override"
    winner = merged.resolve("unmatched").winner_recipe
    assert winner is not None and winner.source == "bundled"


def _recipes_yaml(path: Path, recipes: dict) -> Path:
    path.write_text(yaml.safe_dump({"recipes": recipes}))
    return path


def test_recipe_ignores_unknown_fields() -> None:
    """Unknown YAML keys in a recipe are silently dropped (forward compat).

    A future recipes.yaml may add fields the current schema doesn't know
    about; we want loading to succeed so older workers can still parse
    newer recipes.
    """
    from pydantic import ValidationError

    # Recipe() doesn't accept unknown kwargs at construction (pydantic is
    # strict on __init__). Use model_validate to test the YAML-loading path.
    try:
        Recipe.model_validate({"name": "x", "match": "x", "future_field": "ok"})
    except ValidationError:
        pytest.fail("model_validate should accept unknown fields, not raise")


def test_bundled_radiance_qwen_recipe_records_the_vocabulary() -> None:
    """The family-level radiance recipe records the template's accepted
    vocabulary; match "qwen" covers qwen 3.8 27B and qwen 4 35B."""
    from genesis_worker.services.llama_swap.engines.base import ModelKind

    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    recipe = next(r for r in recipes.matchable if r.name == "radiance-qwen")
    assert recipe.engine == "radiance"
    assert recipe.match == "qwen"
    assert recipe.reasoning_effort == ["none", "minimal", "low", "high", "xhigh"]

    resolved = recipes.resolve("StillDeadcode/Qwen4-35B-A3B.rad", model_kind=ModelKind.RAD)
    assert resolved.winner_recipe is recipe
    assert (resolved.winner_recipe.reasoning_effort if resolved.winner_recipe else None) == [
        "none",
        "minimal",
        "low",
        "high",
        "xhigh",
    ]
