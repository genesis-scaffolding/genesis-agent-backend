"""The pure engine-selection cascade: the whole decision space in one table."""

from __future__ import annotations

from dataclasses import replace

import pytest

from genesis_worker.contracts.host import CpuDevice, GpuDevice
from genesis_worker.services.llama_swap.engines.base import (
    Deployment,
    EngineIdentity,
    EngineOption,
)
from genesis_worker.services.llama_swap.engines.selection import (
    EngineSelection,
    select_engine_option,
)

NVIDIA = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
AMD = GpuDevice(vendor="amd", index=0, label="Vulkan device 0")
INTEL = GpuDevice(vendor="intel", index=0, label="Vulkan device 0")
CPU = CpuDevice()


def _option(
    name: str,
    key: str,
    backend: str,
    *,
    engine_type: str = "llama-server",
    model_kinds: tuple[str, ...] = ("gguf",),
    installed: bool = True,
    order: int = 0,
) -> EngineOption:
    """An engine option, installed unless the test says otherwise."""
    identity = (
        EngineIdentity(deployment=Deployment.BINARY, ref=f"/opt/{name}") if installed else None
    )
    return EngineOption(
        name=name,
        engine_type=engine_type,
        key=key,
        backend=backend,
        model_kinds=model_kinds,
        identity=identity,
        order=order,
    )


CUDA = _option("llama-server-cuda", "cuda", "cuda", order=0)
CPU_OPTION = _option("llama-server-cpu", "cpu", "cpu", order=1)
VULKAN = _option("llama-server-vulkan", "vulkan", "vulkan", order=2)
RADIANCE = _option(
    "radiance",
    "radiance",
    "rocm",
    engine_type="radiance",
    model_kinds=("rad",),
    order=3,
)
# A second engine for the gguf kind: the llamacpp2 hypothetical.
LLAMACPP2 = _option(
    "llamacpp2-cuda",
    "llamacpp2-cuda",
    "cuda",
    engine_type="llamacpp2",
    order=4,
)

ALL_OPTIONS = (CUDA, CPU_OPTION, VULKAN, RADIANCE)
TWO_ENGINES = (CUDA, LLAMACPP2)


def _select(
    *,
    model_kind: str = "gguf",
    options: tuple[EngineOption, ...] = ALL_OPTIONS,
    device=None,
    override_key: str | None = None,
    recipe_type: str | None = None,
    recipe_name: str | None = None,
    service_keys: dict[str, str] | None = None,
) -> EngineSelection:
    return select_engine_option(
        model_kind=model_kind,
        options=options,
        device=device,
        override_key=override_key,
        recipe_type=recipe_type,
        recipe_name=recipe_name,
        service_keys=service_keys or {},
    )


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_kind", "device", "override", "recipe_type", "service_key", "expected", "source"),
    [
        ("gguf", NVIDIA, None, None, None, CUDA, "default"),
        ("gguf", NVIDIA, None, None, "cpu", CPU_OPTION, "service"),
        ("gguf", NVIDIA, "cpu", None, "cuda", CPU_OPTION, "override"),
        ("gguf", NVIDIA, None, "llama-server", None, CUDA, "recipe"),
        ("gguf", AMD, None, None, None, VULKAN, "default"),
        ("rad", AMD, None, None, None, RADIANCE, "default"),
        ("gguf", CPU, None, None, None, CPU_OPTION, "default"),
        ("gguf", INTEL, None, None, None, VULKAN, "default"),
    ],
)
def test_the_cascade_picks_the_expected_option(
    model_kind: str,
    device,
    override: str | None,
    recipe_type: str | None,
    service_key: str | None,
    expected: EngineOption,
    source: str,
) -> None:
    selection = _select(
        model_kind=model_kind,
        device=device,
        override_key=override,
        recipe_type=recipe_type,
        service_keys={model_kind: service_key} if service_key else {},
    )
    assert selection.option == expected
    assert selection.source == source
    assert selection.error is None


def test_the_service_key_picks_among_the_recipe_narrowed_candidates() -> None:
    """A service key outside the recipe's candidates is ignored."""
    selection = _select(
        device=NVIDIA,
        recipe_type="llama-server",
        service_keys={"gguf": "radiance"},
    )
    assert selection.option == CUDA
    assert selection.source == "recipe"


def test_the_service_key_set_aside_by_the_recipe_warns() -> None:
    """The recipe's engine tag wins over the operator's per-kind choice, and says so."""
    with pytest.warns(UserWarning) as record:
        selection = _select(
            device=NVIDIA,
            options=TWO_ENGINES,
            recipe_type="llama-server",
            recipe_name="qwen4-35b",
            service_keys={"gguf": "llamacpp2-cuda"},
        )

    assert selection.option == CUDA
    assert selection.source == "recipe"
    assert selection.error is None
    assert selection.warnings
    message = selection.warnings[0]
    assert "qwen4-35b" in message
    assert "llama-server" in message
    assert "llamacpp2-cuda" in message
    assert "set aside" in message
    assert any("qwen4-35b" in str(item.message) for item in record)


def test_the_per_model_override_wins_over_the_recipe_and_is_reported() -> None:
    """The override names another engine: it wins, and the clash is reported.

    The per-model override is the operator's explicit choice for this
    model, so it wins over the recipe's engine tag. The recipe's
    engine-specific knobs belong to the engine that was not selected,
    so they are dropped (ADR-060).
    """
    with pytest.warns(UserWarning) as record:
        selection = _select(
            device=NVIDIA,
            options=TWO_ENGINES,
            override_key="llamacpp2-cuda",
            recipe_type="llama-server",
            recipe_name="qwen4-35b",
        )

    assert selection.option == LLAMACPP2
    assert selection.source == "override"
    assert selection.error is None
    assert selection.warnings
    message = selection.warnings[0]
    assert "qwen4-35b" in message
    assert "llama-server" in message
    assert "llamacpp2" in message
    assert any("qwen4-35b" in str(item.message) for item in record)


def test_an_override_of_the_recipe_engine_is_honoured() -> None:
    """An override naming an option of the recipe's own engine still wins."""
    selection = _select(
        device=NVIDIA,
        options=TWO_ENGINES,
        override_key="cuda",
        recipe_type="llama-server",
        recipe_name="qwen4-35b",
    )

    assert selection.option == CUDA
    assert selection.source == "override"
    assert selection.warnings == ()


def test_the_recipe_narrows_the_candidates_to_its_engine_type() -> None:
    """The recipe's engine tag drops the options of other engines."""
    selection = _select(device=NVIDIA, recipe_type="radiance")
    assert selection.option is None
    assert selection.error is not None
    assert "radiance" in selection.error


def test_an_override_beats_the_service_key() -> None:
    selection = _select(device=NVIDIA, override_key="cpu", service_keys={"gguf": "cuda"})
    assert selection.option == CPU_OPTION
    assert selection.source == "override"


def test_an_unknown_override_is_an_error() -> None:
    selection = _select(device=NVIDIA, override_key="nope")
    assert selection.option is None
    assert selection.error is not None
    assert "nope" in selection.error


def test_an_override_naming_an_ineligible_option_is_an_error() -> None:
    """The radiance option does not serve gguf models."""
    selection = _select(device=NVIDIA, override_key="radiance")
    assert selection.option is None
    assert selection.error is not None
    assert "gguf" in selection.error


def test_no_eligible_option_is_an_error_naming_the_option_to_install() -> None:
    """The affinity pick exists but is not installed → name it."""
    uninstalled = replace(CUDA, identity=None)
    selection = _select(device=NVIDIA, options=(uninstalled,))
    assert selection.option == uninstalled
    assert selection.error is not None
    assert "llama-server-cuda" in selection.error
    assert "Binaries" in selection.error


def test_no_affinity_eligible_option_is_an_error() -> None:
    """A rad model on an nvidia host: radiance is the amd engine."""
    selection = _select(model_kind="rad", device=NVIDIA)
    assert selection.option is None
    assert selection.error is not None
    assert "rad" in selection.error


def test_no_option_for_the_kind_is_an_error() -> None:
    """Nothing serves this model kind at all."""
    selection = _select(model_kind="gguf", options=(RADIANCE,), device=NVIDIA)
    assert selection.option is None
    assert selection.error is not None
    assert "gguf" in selection.error


def test_affinity_wins_over_the_install_state() -> None:
    """The cuda option is not installed, the cpu one is: cuda still wins."""
    uninstalled_cuda = replace(CUDA, identity=None)
    selection = _select(device=NVIDIA, options=(uninstalled_cuda, CPU_OPTION))
    assert selection.option == uninstalled_cuda
    assert selection.error is not None


def test_installed_wins_within_the_same_affinity() -> None:
    """Two options of the same affinity: the installed one wins."""
    uninstalled_cuda = replace(CUDA, identity=None)
    second_cuda = replace(
        CUDA,
        name="llama-server-cuda-13",
        key="cuda-13",
        order=1,
    )
    selection = _select(device=NVIDIA, options=(uninstalled_cuda, second_cuda))
    assert selection.option == second_cuda
    assert selection.error is None


def test_declaration_order_breaks_the_final_tie() -> None:
    """Two installed options of the same affinity: the first declared wins."""
    second = replace(CUDA, name="llama-server-cuda-13", key="cuda-13", order=1)
    selection = _select(device=NVIDIA, options=(CUDA, second))
    assert selection.option == CUDA


def test_an_explicit_choice_contradicting_the_hardware_is_honoured() -> None:
    """The user knows better than the detector; the choice carries a warning."""
    selection = _select(device=AMD, override_key="cuda")
    assert selection.option == CUDA
    assert selection.error is None
    assert selection.warnings


def test_a_service_choice_contradicting_the_hardware_is_honoured() -> None:
    selection = _select(device=AMD, service_keys={"gguf": "cuda"})
    assert selection.option == CUDA
    assert selection.error is None
    assert selection.warnings


def test_an_explicit_choice_that_is_not_installed_is_an_error() -> None:
    uninstalled = replace(CUDA, identity=None)
    selection = _select(device=NVIDIA, options=(uninstalled,), override_key="cuda")
    assert selection.error is not None
    assert "llama-server-cuda" in selection.error


# ---------------------------------------------------------------------------
# The pure-function guarantees
# ---------------------------------------------------------------------------


def test_the_same_inputs_always_give_the_same_output() -> None:
    first = _select(device=NVIDIA)
    second = _select(device=NVIDIA)
    assert first == second


def test_the_cascade_does_not_mutate_its_inputs() -> None:
    options = list(ALL_OPTIONS)
    before = [(option.name, option.key, option.order) for option in options]
    _select(device=NVIDIA, override_key="cpu")
    assert [(option.name, option.key, option.order) for option in options] == before
    assert options[0] is CUDA
