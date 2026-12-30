"""Landing page for the llama-swap service."""

from __future__ import annotations

from typing import Any

import streamlit as st

from genesis_worker.contracts import InstallState
from genesis_worker.contracts.host import ComputeDevice, CpuDevice, GpuDevice
from genesis_worker.services.llama_swap.engines import engine_modules_for_kind
from genesis_worker.services.llama_swap.engines.base import Deployment, EngineOption
from genesis_worker.services.llama_swap.engines.llama_server import LlamaServerEngine
from genesis_worker.services.llama_swap.engines.selection import (
    EngineSelection,
    select_engine_option,
)
from genesis_worker.services.llama_swap.generate_config import DEFAULT_HARDCODED_FLAGS
from genesis_worker.utils.ui._nav import switch_to
from genesis_worker.utils.ui._service_controls import render_service_controls
from genesis_worker.utils.ui._tail_log import render_tail_log

SERVICE_NAME = "llama_swap"

worker = st.session_state["worker"]
svc = worker.service(SERVICE_NAME)


def _device_choice_label(device: ComputeDevice) -> str:
    """Display label for a compute device in a selectbox."""
    if isinstance(device, CpuDevice):
        return "CPU (no GPU)"
    if isinstance(device, GpuDevice):
        return f"{device.label}  ({device.vendor}, idx {device.index})"
    raise TypeError(f"unknown device type: {type(device)}")


def _coerce_device(raw: Any) -> ComputeDevice | None:
    """Hydrate an overrides-style dict into a ComputeDevice, or return None.

    Discriminator: presence of ``vendor`` → GpuDevice; otherwise
    CpuDevice (the empty-dict case from yaml roundtrip).
    """
    if raw is None:
        return None
    if isinstance(raw, ComputeDevice):
        return raw
    if isinstance(raw, dict):
        if "vendor" in raw:
            try:
                return GpuDevice(**raw)
            except (TypeError, ValueError):
                return None
        # No vendor → CPU.
        return CpuDevice()
    return None


st.title(svc.display_name)

# --- Service info + Configuration ------------------------------------------
with st.container(border=True):
    st.header("Service info")
    render_service_controls(
        svc, worker.service_status(SERVICE_NAME), key_prefix="status-llama_swap"
    )

    st.divider()

    st.subheader("Configuration")
    config_path = svc.config_path
    st.markdown(f"`{config_path}`")
    last_gen = svc.last_generated_at()

    for deprecation in svc.option_deprecations:
        st.warning(deprecation)

    if config_path.exists():
        if last_gen:
            st.write(f"✓ generated {last_gen}")
        else:
            st.write("✓ present")
    else:
        st.warning("⚠ not generated — auto-generation will read the catalog and recipes")

    cols = st.columns(2)
    with cols[0]:
        ready = svc.is_ready_to_serve()
        if not ready:
            st.warning(
                "No llama-server engine is available yet, so the config cannot be "
                "generated. The Engine section below says what to install."
            )
        if st.button("↻ Regenerate config", key="status-regen", disabled=not ready):
            ok = worker.regenerate_service_config(SERVICE_NAME)
            if ok:
                st.success("regenerated")
            else:
                st.info("already up to date")
            st.rerun()

    with cols[1]:
        config_editor = next(p for p in svc.ui_pages if p.label == "Config editor")
        if st.button("Manage config →", key="status-manage"):
            switch_to(config_editor)


# --- Engine ---------------------------------------------------------------
# The service-level engine choice, one per model kind (ADR-060): "for
# GGUF models I want the CUDA build", "for radiance models I want
# radiance". The kinds do not share accelerators, so one global choice
# cannot serve them both.
#
# Each kind gets its own dropdown, listing the engine options that
# serve it — the selection key, the engine type, the deployment (host
# binary or container) and the accelerator the option wants — plus
# "auto", which leaves the choice to the cascade: the hardware affinity
# picks the option and the page says why.
AUTO = "auto"

# The model kinds the legacy engine serves: the operator's own
# hand-built llama-server serves those models while no managed variant
# is configured.
LEGACY_ENGINE_KINDS = LlamaServerEngine.model_kinds

# Why the cascade landed on the option it did.
_WHY = {
    "override": "the per-model override chose it",
    "recipe": "the recipe's engine tag narrowed the candidates",
    "service": "the service-level choice for this model kind",
    "default": "the hardware affinity chose it",
}


def _kind_label(kind: str) -> str:
    """The name of a model-kind group: the engine that serves it names the kind.

    The label comes from the engine module, not from a table in the UI:
    the kind is a property of the weight file, and the engine names it.
    """
    modules = engine_modules_for_kind(kind)
    if not modules:
        return kind.upper()
    return modules[0].kind_label(kind)


def _option_label(option: EngineOption) -> str:
    """The dropdown entry: key, engine type, deployment, backend.

    The label is stable: it does not carry the install state, so the
    dropdown's value survives a pull or an uninstall.
    """
    deployment = option.deployment.value if option.deployment is not None else "unknown"
    return (
        f"{option.key or option.name} — {option.engine_type} · {deployment}"
        f" · {option.backend or 'any'}"
    )


def _key_for_label(label: str) -> str | None:
    """The selection key the dropdown entry names."""
    for option in svc.engine_options():
        if option.key and _option_label(option) == label:
            return option.key
    return None


def _options_by_kind() -> dict[str, list[EngineOption]]:
    """The engine options, grouped by the model kinds they serve."""
    grouped: dict[str, list[EngineOption]] = {}
    for option in svc.engine_options():
        for kind in option.model_kinds:
            grouped.setdefault(kind, []).append(option)
    return grouped


def _why(selection: EngineSelection) -> str:
    """One line: where the choice came from."""
    return _WHY.get(selection.source, selection.source)


def _container_gpu_warning(option: EngineOption | None) -> str | None:
    """The warning when a container engine needs a GPU the host cannot give it.

    A CUDA container without the NVIDIA Container Toolkit starts and runs
    on the CPU: it does not fail, it silently degrades. The host snapshot
    says whether the daemon can hand a GPU to a container (the legacy
    ``nvidia`` runtime or the CDI specs).
    """
    if option is None or option.deployment != Deployment.CONTAINER:
        return None
    hardware = svc.host_info.hardware
    if option.backend == "cuda" and not (hardware.nvidia_runtime or hardware.nvidia_cdi):
        return (
            "The CUDA engine runs as a container, and this host's Docker daemon "
            "exposes no NVIDIA GPU to containers — the NVIDIA Container Toolkit is "
            "missing. The container will start and run on the CPU."
        )
    return None


def _persist_engine_choice(kind: str, key: str | None) -> None:
    """Persist the engine choice in the service's override sidecar."""
    values = dict(worker.read_service_overrides(SERVICE_NAME))
    values["service_engine_keys"] = dict(svc.service_engine_keys())
    if kind in LEGACY_ENGINE_KINDS:
        values["llama_server_variant"] = "auto" if key is None else key
    worker.write_service_overrides(SERVICE_NAME, values)


def _on_engine_change(kind: str) -> None:
    """Apply the operator's engine choice for one model kind."""
    choice = st.session_state[f"status-engine-{kind}"]
    key = None if choice == AUTO else _key_for_label(choice)
    if key is None and choice != AUTO:
        st.error(f"The engine choice {choice!r} names no available option.")
        return
    try:
        svc.set_service_engine_key(kind, key)
    except ValueError as exc:
        st.error(str(exc))
        return
    _persist_engine_choice(kind, key)
    try:
        worker.regenerate_service_config(SERVICE_NAME)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        st.warning(f"The config was not regenerated: {exc}")


with st.container(border=True):
    st.subheader("Engine")
    st.caption(
        "Which engine option serves each kind of model — one choice per kind. "
        "An entry reads: the selection key, the engine type, the deployment "
        "(host binary or container), the accelerator it wants. "
        "'auto' leaves the choice to the hardware affinity. A recipe's engine "
        "tag or a per-model override still decides the option for a given model."
    )
    grouped = _options_by_kind()
    if not grouped:
        st.info("No engine option is enabled. Add one on the Binaries page.")
    for kind, kind_options in sorted(grouped.items()):
        # Only the options that carry a selection key can be chosen: the
        # service-level choice names a key.
        selectable = [option for option in kind_options if option.key]
        labels = [AUTO, *(_option_label(option) for option in selectable)]

        current_key = svc.service_engine_key(kind)
        index = 0
        if current_key is not None:
            index = next(
                (
                    position
                    for position, option in enumerate(selectable, start=1)
                    if option.key == current_key
                ),
                0,
            )
        if current_key is not None and index == 0:
            st.warning(
                f"The saved engine choice {current_key!r} names no available option; "
                "the cascade decides until you choose another."
            )

        legacy_active = kind in LEGACY_ENGINE_KINDS and svc.llama_server_variant is None
        selection = select_engine_option(
            model_kind=kind,
            options=svc.engine_options(),
            device=svc.effective_default_device,
            override_key=None,
            recipe_type=None,
            service_keys=svc.service_engine_keys(),
        )
        option = selection.option
        kind_name = _kind_label(kind)

        st.selectbox(
            f"Engine for {kind_name} models",
            labels,
            index=index,
            key=f"status-engine-{kind}",
            on_change=_on_engine_change,
            args=(kind,),
            help=(
                "The engine option that serves these models. "
                "'auto' lets the hardware affinity pick, and the resolved engine below says why."
            ),
        )

        if legacy_active:
            st.info(
                "Your own llama-server build serves these models (the legacy path). "
                "Choose an engine option — or 'auto' — to switch to the managed engines."
            )
            continue

        if option is None:
            st.warning(selection.error or f"No engine option serves {kind_name} models.")
            continue
        if selection.error:
            st.warning(selection.error)
        deployment = option.deployment.value if option.deployment is not None else "unknown"
        where = f"`{option.key or option.name}` ({option.engine_type}, {deployment})"
        identity = option.identity
        if identity is not None:
            st.success(f"Resolved: {where} → `{identity.ref}`")
        else:
            st.warning(f"Resolved: {where} — not installed")
        st.caption(f"Why: {_why(selection)}.")
        for warning in selection.warnings:
            st.warning(warning)
        gpu_warning = _container_gpu_warning(option)
        if gpu_warning:
            st.warning(gpu_warning)


# --- Default device --------------------------------------------------------
# Per-machine device pin (ADR-039). When ``default_device`` is unset,
# the framework auto-picks deterministically (NVIDIA 0 → AMD 0 → Intel 0
# → CPU); when set, that specific device is pinned and the matching
# variant binary is required (fail loud at config-regen time).
#
# CPU is *always* a selectable entry in the dropdown, synthesised from
# ``CpuDevice()``. Hosts with no GPUs get a single-entry dropdown;
# hosts with GPUs see the GPUs *and* CPU — picking CPU is an explicit
# override of the GPU smart pick. CPU isn't a "detected device" so it
# doesn't live in ``Hardware.devices``; the dropdown injects it here.
def _dropdown_devices(devices: tuple) -> tuple:
    return (*devices, CpuDevice())


def _on_default_device_change() -> None:
    raw = st.session_state["status-default-device"]
    device = _coerce_device(raw)
    svc.set_default_device(device)
    worker.regenerate_service_config(SERVICE_NAME)


with st.container(border=True):
    st.subheader("Default device")
    gpus = svc.host_info.hardware.devices
    choices = _dropdown_devices(gpus)
    device_labels = [_device_choice_label(d) for d in choices]
    current_device = svc.effective_default_device
    current_label = _device_choice_label(current_device)
    current_idx = device_labels.index(current_label) if current_label in device_labels else 0
    choice = st.selectbox(
        "default device",
        device_labels,
        index=current_idx,
        key="status-default-device",
        on_change=_on_default_device_change,
    )
    chosen = next(
        (d for d in choices if _device_choice_label(d) == choice),
        None,
    )
    if chosen is not None:
        if isinstance(chosen, CpuDevice):
            st.caption("Pinned to CPU. Requires `llama-server-cpu` to be installed.")
        else:
            st.caption(
                f"Pinned to {chosen.vendor} idx {chosen.index}. "
                f"Requires `llama-server-{chosen.variant}` to be installed."
            )


# --- Server flags (always-injected cmd flags) ------------------------------
# Service-level override of the flags the config generator appends to
# every llama-server cmd (kv-unified / jinja / flash-attn / checkpoint +
# prompt-cache sizing / port + host). The defaults live in code
# (``DEFAULT_HARDCODED_FLAGS``); a non-empty edit here replaces the whole
# set. ``--kv-unified`` / ``--jinja`` / ``-fa on`` / ``--port ${PORT}`` /
# ``--host 127.0.0.1`` are effectively non-optional (llama-swap owns the
# port bind, and the recipes presume the unified KV); the flags worth
# re-tuning per machine are the checkpoint / cache-ram pair (the
# multi-user memory policy). Persistence follows the ADR-041 pattern: in-memory set
# + per-service JSON sidecar via the worker, then regenerate.
def _on_save_server_flags() -> None:
    raw = st.session_state.get("status-server-flags") or ""
    flags = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    svc.set_hardcoded_flags(flags)
    values = worker.read_service_overrides(SERVICE_NAME)
    values.pop("hardcoded_flags", None)
    if flags:
        values["hardcoded_flags"] = flags
    worker.write_service_overrides(SERVICE_NAME, values)
    ok = worker.regenerate_service_config(SERVICE_NAME)
    if ok:
        st.success("Saved + regenerated. Restart llama-swap to apply.")
    else:
        st.info("Saved (config already up to date). Restart llama-swap to apply.")
    st.rerun()


with st.container(border=True):
    st.subheader("Server flags")
    st.caption(
        "Flags always injected into every generated llama-server cmd. "
        "One per line. Leave empty to use the framework defaults. "
        "Keep `--port ${PORT}` and `--host 127.0.0.1` — llama-swap owns the bind. "
        "Typical tune: `--ctx-checkpoints N` (checkpoint count; 0 disables) "
        "and `--cache-ram MiB` (RAM prompt-cache budget)."
    )
    current = (
        svc.hardcoded_flags if svc.hardcoded_flags is not None else list(DEFAULT_HARDCODED_FLAGS)
    )
    using_override = svc.hardcoded_flags is not None
    st.text_area(
        "Server flags",
        value="\n".join(current),
        key="status-server-flags",
        height=200,
        help="Defaults (shown when no override is saved): " + ", ".join(DEFAULT_HARDCODED_FLAGS),
    )
    if using_override:
        st.caption(f"Custom override active ({len(svc.hardcoded_flags)} flags).")  # type: ignore[arg-type]
    else:
        st.caption("No override saved — framework defaults in effect.")
    flag_cols = st.columns(2)
    with flag_cols[0]:
        if st.button("Save", key="status-server-flags-save", use_container_width=True):
            _on_save_server_flags()
    with flag_cols[1]:
        if st.button(
            "Revert to defaults", key="status-server-flags-revert", use_container_width=True
        ):
            svc.set_hardcoded_flags(None)
            values = worker.read_service_overrides(SERVICE_NAME)
            values.pop("hardcoded_flags", None)
            worker.write_service_overrides(SERVICE_NAME, values)
            ok = worker.regenerate_service_config(SERVICE_NAME)
            if ok:
                st.success("Reverted + regenerated. Restart llama-swap to apply.")
            else:
                st.info("Reverted (config already up to date).")
            st.rerun()


# --- Binaries --------------------------------------------------------------

with st.container(border=True):
    st.subheader("Binaries")

    for installable in svc.installs():
        version = installable.installed_version() or "—"
        state = "installed" if installable.state() == InstallState.INSTALLED else "not installed"
        cols = st.columns([3, 2, 1])
        with cols[0]:
            st.markdown(f"**{installable.name}**")
        with cols[1]:
            st.write(f"{state} · {version}")
        with cols[2]:
            binaries_page = next(p for p in svc.ui_pages if p.label == "Binaries")
            if st.button("Manage →", key=f"status-binaries-{installable.name}"):
                switch_to(binaries_page)


# --- Console ---------------------------------------------------------------
with st.container(border=True):
    st.subheader("Console")
    render_tail_log(svc, n_bytes=8 * 1024, key="llama_swap")
