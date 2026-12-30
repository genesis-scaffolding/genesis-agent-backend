"""The knob machinery: the validation, the layer resolver, the recipe rules.

The vocabulary a knob accepts is the engine's own: the spec is the only
source of truth, so ``kv_cache: "i8"`` is rejected by llama-server and
``kv_cache_dtype: "q8_0"`` by radiance.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis_worker.services.llama_swap.engines.base import DetectedFileSet, ModelKind
from genesis_worker.services.llama_swap.engines.knobs import (
    EngineKnob,
    EngineKnobSpec,
    FieldSource,
    KnobLayers,
    KnobValidationError,
    resolve_knobs,
    select_knobs,
    validate_knobs,
)
from genesis_worker.services.llama_swap.generate_config import BuildOptions, evaluate_recipe
from genesis_worker.services.llama_swap.recipes import Recipe

# ---------------------------------------------------------------------------
# The spec
# ---------------------------------------------------------------------------


def _spec() -> EngineKnobSpec:
    return EngineKnobSpec(
        knobs=(
            EngineKnob(name="count", label="Count", kind="int", minimum=1, maximum=8),
            EngineKnob(name="ratio", label="Ratio", kind="float", minimum=0.0, maximum=1.0),
            EngineKnob(name="flag", label="Flag", kind="bool"),
            EngineKnob(name="name", label="Name", kind="str"),
            EngineKnob(name="path", label="Path", kind="path"),
            EngineKnob(
                name="kv_cache",
                label="KV cache",
                kind="select",
                vocabulary=("q8_0", "q4_0"),
                hints={"q8_0": "8-bit"},
            ),
            EngineKnob(name="sampling", label="Sampling", kind="mapping"),
            EngineKnob(name="flags", label="Flags", kind="list"),
            EngineKnob(
                name="spec",
                label="Spec",
                kind="model",
                fields=(
                    EngineKnob(name="type", label="Type", kind="str"),
                    EngineKnob(name="n_max", label="Drafts", kind="int", minimum=1),
                ),
            ),
        )
    )


# ---------------------------------------------------------------------------
# The validation
# ---------------------------------------------------------------------------


def test_an_unknown_knob_is_an_error() -> None:
    with pytest.raises(KnobValidationError) as excinfo:
        validate_knobs(_spec(), {"nope": 1}, source="test")
    assert "nope" in str(excinfo.value)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"count": "three"}, "count"),
        ({"count": 0}, "count"),
        ({"count": 9}, "count"),
        ({"ratio": "half"}, "ratio"),
        ({"ratio": 2.0}, "ratio"),
        ({"flag": "yes"}, "flag"),
        ({"name": 5}, "name"),
        ({"path": 5}, "path"),
        ({"kv_cache": "i8"}, "kv_cache"),
        ({"sampling": ["temp"]}, "sampling"),
        ({"flags": "--threads 8"}, "flags"),
        ({"spec": {"type": "draft-mtp", "nope": 1}}, "spec"),
        ({"spec": {"type": "draft-mtp", "n_max": 0}}, "n_max"),
    ],
)
def test_a_value_the_spec_rejects_is_an_error(payload: dict, expected: str) -> None:
    with pytest.raises(KnobValidationError) as excinfo:
        validate_knobs(_spec(), payload, source="test")
    assert expected in str(excinfo.value)


def test_the_vocabulary_error_names_the_allowed_values() -> None:
    with pytest.raises(KnobValidationError) as excinfo:
        validate_knobs(_spec(), {"kv_cache": "i8"}, source="test")
    message = str(excinfo.value)
    assert "q8_0" in message
    assert "q4_0" in message
    assert "i8" in message


@pytest.mark.parametrize(
    "payload",
    [
        {"count": 4},
        {"ratio": 0.5},
        {"flag": True},
        {"name": "gemma"},
        {"path": "/opt/llama-server"},
        {"kv_cache": "q4_0"},
        {"sampling": {"temp": 0.7}},
        {"flags": ["--threads 8"]},
        {"spec": {"type": "draft-mtp", "n_max": 2}},
    ],
)
def test_a_value_the_spec_accepts_passes(payload: dict) -> None:
    validate_knobs(_spec(), payload, source="test")


def test_select_knobs_drops_what_the_spec_does_not_declare() -> None:
    assert select_knobs(_spec(), {"count": 4, "nope": 1}) == {"count": 4}


# ---------------------------------------------------------------------------
# The layer resolver
# ---------------------------------------------------------------------------


def _layers(**overrides: dict) -> KnobLayers:
    values: dict[str, dict] = {
        "override": {},
        "recipe": {},
        "default_recipe": {},
        "service": {},
        "computed": {},
    }
    values.update(overrides)
    return KnobLayers(**values)  # type: ignore[arg-type]


def test_the_resolver_walks_the_layers_in_order() -> None:
    spec = EngineKnobSpec(knobs=(EngineKnob(name="count", label="Count", kind="int"),))
    resolved = resolve_knobs(
        spec,
        _layers(
            override={"count": 1},
            recipe={"count": 2},
            default_recipe={"count": 3},
            service={"count": 4},
            computed={"count": 5},
        ),
    )
    assert resolved.values["count"] == 1
    assert resolved.provenance["count"] == FieldSource.OVERRIDE


@pytest.mark.parametrize(
    ("layer", "source"),
    [
        ("recipe", FieldSource.RECIPE),
        ("default_recipe", FieldSource.DEFAULT),
        ("service", FieldSource.SERVICE),
        ("computed", FieldSource.COMPUTED),
    ],
)
def test_each_layer_names_itself_in_the_provenance(layer: str, source: FieldSource) -> None:
    spec = EngineKnobSpec(knobs=(EngineKnob(name="count", label="Count", kind="int"),))
    resolved = resolve_knobs(spec, _layers(**{layer: {"count": 7}}))
    assert resolved.values["count"] == 7
    assert resolved.provenance["count"] == source


def test_a_none_value_falls_through_to_the_next_layer() -> None:
    spec = EngineKnobSpec(knobs=(EngineKnob(name="count", label="Count", kind="int"),))
    resolved = resolve_knobs(spec, _layers(override={"count": None}, recipe={"count": 2}))
    assert resolved.values["count"] == 2
    assert resolved.provenance["count"] == FieldSource.RECIPE


def test_a_knob_the_default_recipe_does_not_carry_resolves_to_nothing() -> None:
    spec = EngineKnobSpec(
        knobs=(
            EngineKnob(name="count", label="Count", kind="int"),
            EngineKnob(name="ratio", label="Ratio", kind="float"),
        )
    )
    resolved = resolve_knobs(spec, _layers(default_recipe={"count": 3}))
    assert resolved.values == {"count": 3}


def test_a_knob_that_does_not_cascade_to_the_default_recipe_ignores_it() -> None:
    """The sampling dict is replaced wholesale, so the default's is not inherited."""
    spec = EngineKnobSpec(
        knobs=(
            EngineKnob(
                name="sampling",
                label="Sampling",
                kind="mapping",
                cascades_to_default=False,
            ),
        )
    )
    resolved = resolve_knobs(spec, _layers(default_recipe={"sampling": {"temp": 0.8}}))
    assert "sampling" not in resolved.values


def test_the_resolver_only_returns_the_knobs_the_spec_declares() -> None:
    spec = EngineKnobSpec(knobs=(EngineKnob(name="count", label="Count", kind="int"),))
    resolved = resolve_knobs(spec, _layers(computed={"count": 1, "nope": 2}))
    assert set(resolved.values) == {"count"}


# ---------------------------------------------------------------------------
# The recipe rules
# ---------------------------------------------------------------------------


def _files() -> DetectedFileSet:
    return DetectedFileSet(
        main=Path("/tmp/model.gguf"),
        filename="model.gguf",
        mmproj=None,
        draft=None,
        is_mtp=False,
        weight_bytes=1_000_000_000,
        model_kind=ModelKind.GGUF,
    )


def _evaluate(recipe: Recipe, overrides: dict | None = None):
    return evaluate_recipe(
        recipe,
        _files(),
        entry_id="test",
        name="Test",
        options=BuildOptions(repo_root=Path("/tmp")),
        overrides=overrides or {},
    )


def test_a_tagged_recipe_with_a_knob_the_engine_does_not_declare_is_an_error() -> None:
    recipe = Recipe(name="test", engine="llama-server", knobs={"nope": 1})
    with pytest.raises(KnobValidationError) as excinfo:
        _evaluate(recipe)
    assert "nope" in str(excinfo.value)


def test_an_untagged_recipe_with_a_knob_the_engine_does_not_declare_is_ignored() -> None:
    recipe = Recipe(name="test", knobs={"nope": 1, "kv_cache": "q8_0"})
    evaluated = _evaluate(recipe)
    assert evaluated.knobs.get("kv_cache") == "q8_0"


def test_a_tagged_recipe_with_a_value_the_engine_rejects_is_an_error() -> None:
    recipe = Recipe(name="test", engine="llama-server", knobs={"kv_cache": "i8"})
    with pytest.raises(KnobValidationError) as excinfo:
        _evaluate(recipe)
    assert "kv_cache" in str(excinfo.value)


def test_an_override_with_an_unknown_key_is_an_error_naming_the_key() -> None:
    recipe = Recipe(name="test", engine="llama-server")
    with pytest.raises(KnobValidationError) as excinfo:
        _evaluate(recipe, overrides={"nope": 1})
    assert "nope" in str(excinfo.value)


def test_an_override_with_a_value_the_engine_rejects_is_an_error() -> None:
    recipe = Recipe(name="test", engine="llama-server")
    with pytest.raises(KnobValidationError) as excinfo:
        _evaluate(recipe, overrides={"kv_cache": "i8"})
    assert "kv_cache" in str(excinfo.value)


def test_the_override_wins_over_the_recipe() -> None:
    recipe = Recipe(name="test", engine="llama-server", knobs={"kv_cache": "q8_0"})
    evaluated = _evaluate(recipe, overrides={"kv_cache": "q4_0"})
    assert evaluated.knobs["kv_cache"] == "q4_0"
    assert evaluated.provenance["kv_cache"] == FieldSource.OVERRIDE


def test_the_service_slice_fills_the_gap_the_recipe_left() -> None:
    recipe = Recipe(name="test", engine="llama-server")
    options = BuildOptions(
        repo_root=Path("/tmp"),
        engine_knobs={"llama-server": {"kv_cache": "q4_0"}},
    )
    evaluated = evaluate_recipe(
        recipe,
        _files(),
        entry_id="test",
        name="Test",
        options=options,
    )
    assert evaluated.knobs["kv_cache"] == "q4_0"
    assert evaluated.provenance["kv_cache"] == FieldSource.SERVICE


def test_the_service_slice_with_a_value_the_engine_rejects_is_an_error() -> None:
    recipe = Recipe(name="test", engine="llama-server")
    options = BuildOptions(
        repo_root=Path("/tmp"),
        engine_knobs={"llama-server": {"kv_cache": "i8"}},
    )
    with pytest.raises(KnobValidationError):
        evaluate_recipe(
            recipe,
            _files(),
            entry_id="test",
            name="Test",
            options=options,
        )


def test_the_legacy_nested_radiance_override_is_folded_in() -> None:
    """A node's pre-registry override block still applies."""
    recipe = Recipe(name="test", engine="radiance")
    options = BuildOptions(
        repo_root=Path("/tmp"),
        engine_extra={
            "radiance": {
                "image_ref": "stilldeadcode/radiance:latest",
                "config_dir": Path("/tmp/radiance"),
            }
        },
    )
    files = DetectedFileSet(
        main=Path("/tmp/model.rad"),
        filename="model.rad",
        mmproj=None,
        draft=None,
        is_mtp=False,
        weight_bytes=1_000_000_000,
        model_kind=ModelKind.RAD,
    )
    evaluated = evaluate_recipe(
        recipe,
        files,
        entry_id="test",
        name="Test",
        options=options,
        overrides={"radiance": {"tp": 4}},
    )
    assert evaluated.knobs["tp"] == 4
