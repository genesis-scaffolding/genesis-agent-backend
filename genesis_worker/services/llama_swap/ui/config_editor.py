"""Inspect the live config + per-model overrides, all from the data model.

The UI never parses cmd back out. It calls
:func:`evaluate_model_config` (recipe + overrides + files → structured
fields) and renders directly from those. The per-model override form is
generated from the engine's knob spec, so it can only offer knobs the
engine accepts.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from genesis_worker.contracts.host import ComputeDevice, CpuDevice, GpuDevice
from genesis_worker.services.llama_swap.engines import engine_module
from genesis_worker.services.llama_swap.engines.base import ModelKind
from genesis_worker.services.llama_swap.engines.radiance import container_model_path
from genesis_worker.services.llama_swap.generate_config import EvaluatedConfig, FieldSource
from genesis_worker.services.llama_swap.ui._knob_form import render_knob_form

SERVICE_NAME = "llama_swap"

worker = st.session_state["worker"]
svc = worker.service(SERVICE_NAME)


def _device_choice_label(device: ComputeDevice) -> str:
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
        return CpuDevice()
    return None


# ---------------------------------------------------------------------------
# Helpers (defined first so the page loop can call them by name)
# ---------------------------------------------------------------------------


def _badge(source: FieldSource) -> str:
    return {
        FieldSource.OVERRIDE: "override",
        FieldSource.RECIPE: "recipe",
        FieldSource.DEFAULT: "default",
        FieldSource.SERVICE: "service",
        FieldSource.COMPUTED: "computed",
    }.get(source, "")


def _effort_badge(cfg: EvaluatedConfig) -> str:
    """Badge for the effective reasoning_effort row.

    ``computed`` here means nothing was recorded (no recipe, no
    override): the exporter's default vocabulary applies, so the badge
    reads ``default (exporter)`` rather than the plain ``computed``.
    """
    source = FieldSource.COMPUTED
    if cfg.reasoning_effort:
        source = cfg.provenance.get("reasoning_effort", FieldSource.COMPUTED)
    if source == FieldSource.COMPUTED:
        return "default (exporter)"
    return _badge(source)


def _effort_value(cfg: EvaluatedConfig) -> str:
    return ", ".join(cfg.reasoning_effort) if cfg.reasoning_effort else "(default)"


def _effort_rows(cfg: EvaluatedConfig) -> list[tuple[str, str, str]]:
    return [("Reasoning effort", _effort_value(cfg), _effort_badge(cfg))]


def _engine_label(cfg: EvaluatedConfig) -> str:
    """The engine that serves this model: its option key and deployment."""
    selection = cfg.engine_selection
    option = selection.option if selection is not None else None
    if option is None:
        return "legacy binary"
    deployment = option.deployment.value if option.deployment is not None else "unknown"
    if option.identity is None:
        return f"{option.key or option.name} ({deployment}, not installed)"
    return f"{option.key or option.name} ({deployment})"


def _render_effective(cfg: EvaluatedConfig) -> None:
    """The resolved knobs, with the layer each value came from."""
    rows: list[tuple[str, str, str]] = []
    spec = engine_module(cfg.engine_type).knob_spec()
    for knob in spec.knobs:
        if knob.name not in cfg.knobs:
            continue
        value = cfg.knobs[knob.name]
        rows.append(
            (
                knob.label,
                _format_value(value),
                _badge(cfg.provenance.get(knob.name, FieldSource.COMPUTED)),
            )
        )
    rows.extend(_effort_rows(cfg))
    if cfg.device is not None:
        rows.append(
            (
                "Device",
                _device_choice_label(cfg.device),
                _badge(cfg.provenance.get("device", FieldSource.COMPUTED)),
            )
        )
    if cfg.env:
        rows.append(("Env (per-model)", "\n".join(cfg.env), ""))
    rows.append(("Hardcoded flags (always)", " ".join(cfg.hardcoded_flags), ""))

    st.dataframe(
        [{"Field": k, "Value": v, "Source": badge} for k, v, badge in rows],
        hide_index=True,
        width="stretch",
    )


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value)
    if isinstance(value, dict):
        return ", ".join(f"{key}={item}" for key, item in sorted(value.items()))
    return str(value)


def _render_override_form(
    svc: Any, entry_id: str, cfg: EvaluatedConfig, current_overrides: dict
) -> None:
    """The per-model override form: the engine's knobs plus the core's own."""
    with st.expander("Override"):
        st.caption(
            "Edit a field to override the recipe value. "
            "Clearing a field reverts to the recipe default."
        )

        new_overrides: dict[str, Any] = {}
        spec = engine_module(cfg.engine_type).knob_spec()
        new_overrides.update(
            render_knob_form(
                spec,
                key_prefix=f"ov-{entry_id}",
                current=current_overrides,
                effective=cfg.knobs,
            )
        )

        # --- Device ---
        # Per-model compute device pin (ADR-039 §3). ``None`` = inherit
        # from the service-level ``effective_default_device`` (the
        # persisted value or the smart auto-pick). The dropdown shows
        # detected GPUs *and* ``CpuDevice`` (synthesised, since CPU
        # isn't a "detected device" but is always a valid choice).
        # "(use service default)" is the explicit None option so
        # operators can revert to the head honcho; the current
        # selection previews what that resolves to so the operator
        # sees the effective pick even when it is implicit.
        gpus = svc.host_info.hardware.devices
        # Always include CPU as a selectable entry, even when GPUs are
        # present. CPU isn't in ``Hardware.devices`` so we inject it
        # here; the user can pick it as an explicit override of the
        # GPU smart pick (or as the only option on a device-less host).
        dropdown_choices: tuple = (*gpus, CpuDevice())
        device_labels = ["(use service default)"] + [
            _device_choice_label(d) for d in dropdown_choices
        ]
        # Read the canonical ``device`` key first, fall back to the
        # legacy ``gpu`` alias for backward compat with pre-refactor
        # overrides.yaml.
        current_device = _coerce_device(
            current_overrides.get("device") or current_overrides.get("gpu")
        )
        if current_device is None:
            current_device_idx = 0
            effective = svc.effective_default_device
            st.caption(f"Service default resolves to: {_device_choice_label(effective)}")
        else:
            current_label = _device_choice_label(current_device)
            current_device_idx = (
                device_labels.index(current_label) if current_label in device_labels else 0
            )
        device_choice = st.selectbox(
            "Device",
            device_labels,
            index=current_device_idx,
            key=f"ov-{entry_id}-device",
        )
        if device_choice != "(use service default)":
            chosen_device = next(
                (d for d in dropdown_choices if _device_choice_label(d) == device_choice),
                None,
            )
            if chosen_device is not None:
                new_overrides["device"] = chosen_device

        # --- Engine ---
        # The engine option that serves this model. The choice is
        # honoured even when it does not match the host's accelerator.
        # Only the options that serve this model's kind are offered: the
        # cascade rejects an override that names one that does not.
        kind = cfg.model_kind.value
        engine_options = [option for option in svc.engine_options() if kind in option.model_kinds]
        engine_keys = [option.key for option in engine_options if option.key]
        engine_labels = ["(use cascade)", *engine_keys]
        current_engine = current_overrides.get("engine")
        if (
            isinstance(current_engine, str)
            and current_engine
            and current_engine not in engine_labels
        ):
            # An override naming an option that does not serve this kind:
            # keep it visible so the operator can see it and clear it.
            engine_labels.append(current_engine)
        engine_index = (
            engine_labels.index(current_engine)
            if isinstance(current_engine, str) and current_engine in engine_labels
            else 0
        )
        engine_choice = st.selectbox(
            "Engine",
            engine_labels,
            index=engine_index,
            key=f"ov-{entry_id}-engine",
            help="Which engine option serves this model.",
        )
        if engine_choice != "(use cascade)":
            new_overrides["engine"] = engine_choice

        # --- Reasoning Effort (accepted vocabulary, pi export) ---
        effort_val = st.text_input(
            "Reasoning effort (comma-separated accepted levels)",
            value=", ".join(
                current_overrides.get("reasoning_effort") or cfg.reasoning_effort or []
            ),
            key=f"ov-{entry_id}-effort",
        )
        effort_parsed = [part.strip() for part in effort_val.split(",") if part.strip()]
        # Cleared input reverts to the recipe default (the key is dropped);
        # a non-empty value that differs from the effective one overrides.
        if effort_parsed and (
            "reasoning_effort" in current_overrides or effort_parsed != (cfg.reasoning_effort or [])
        ):
            new_overrides["reasoning_effort"] = effort_parsed

        cols = st.columns([1, 1])
        with cols[0]:
            if st.button("Save override", key=f"ov-{entry_id}-save"):
                svc.save_overrides_for_entry(entry_id, new_overrides)
                ok = worker.regenerate_service_config(SERVICE_NAME)
                if ok:
                    st.success("Saved + regenerated.")
                else:
                    st.info("Saved (config already up to date).")
                st.rerun()
        with cols[1]:
            if st.button("Clear override", key=f"ov-{entry_id}-clear"):
                svc.save_overrides_for_entry(entry_id, {})
                worker.regenerate_service_config(SERVICE_NAME)
                st.success("Override cleared.")
                st.rerun()


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

st.title("Config editor")
st.caption("Inspect the live config + override individual model fields.")
st.markdown(f"`{svc.config_path}`")

for deprecation in svc.option_deprecations:
    st.warning(deprecation)

regen_key = "regen-config-editor"
ready = svc.is_ready_to_serve()
if not ready:
    st.warning(
        svc.engine_install_hint()
        or "No llama-server engine is available. Install an engine option via the "
        "Binaries page or set the legacy fallback to a valid path."
    )
if svc.radiance_image_ref() is None:
    st.info(
        "Radiance models are disabled. Enable the radiance installable on the "
        "Binaries page to generate radiance entries."
    )
if st.button("↻ Regenerate config", key=regen_key, disabled=not ready):
    ok = worker.regenerate_service_config(SERVICE_NAME)
    st.success("Regenerated") if ok else st.info("Already up to date")
    st.rerun()

catalog = worker.catalog()
report = svc.evaluate_model_config_report(catalog)
configs = report.configs
overrides_store = svc.list_overrides()

for error in report.errors:
    st.error(f"Skipped `{error.entry_id}` ({error.name}): {error.message}")

for entry_id, cfg in configs.items():
    selection = cfg.engine_selection
    if selection is None:
        continue
    for warning in selection.warnings:
        st.warning(f"`{entry_id}` ({cfg.name}): {warning}")

if not configs:
    st.error(
        "No models evaluated. The catalog + recipes produced no entries. "
        "Rescan the catalog from the dashboard."
    )
    st.stop()

last_gen = svc.last_generated_at()
if last_gen is None or last_gen != catalog.generated_at:
    st.warning(
        f"Config is stale (last generated `{last_gen or 'never'}`). "
        "Regenerate to pick up new models."
    )

with st.container(border=True):
    st.subheader("Models")
    for entry_id, cfg in configs.items():
        target = _engine_label(cfg)
        label = (
            f"{entry_id}  →  {target}"
            if cfg.matched_recipe is None
            else f"{entry_id}  →  {target}   (recipe: {cfg.matched_recipe})"
        )
        with st.expander(label):
            st.subheader(cfg.name)

            st.markdown("**Files** _(auto-detected)_")
            if cfg.files.main:
                if cfg.model_kind == ModelKind.RAD:
                    st.markdown(f"- host model:      `{cfg.files.main}`")
                    st.markdown(f"- container model: `{container_model_path(cfg.files.filename)}`")
                elif len(cfg.files.shards) > 1:
                    st.markdown(f"- family:  `{cfg.files.family}`")
                    for shard in cfg.files.shards:
                        st.markdown(
                            f"- shard {shard.number}/{len(cfg.files.shards)}: `{shard.path}`"
                        )
                else:
                    st.markdown(f"- model:    `{cfg.files.main}`")
            if cfg.files.mmproj:
                st.markdown(f"- mmproj:   `{cfg.files.mmproj}`")
            if cfg.files.draft:
                st.markdown(f"- draft:    `{cfg.files.draft}`")
            if cfg.files.weight_bytes:
                st.caption(f"weight: {cfg.files.weight_bytes / 1e9:.2f} GB")

            st.divider()

            st.markdown("**Effective configuration**")
            _render_effective(cfg)

            st.divider()

            _render_override_form(svc, entry_id, cfg, overrides_store.get(entry_id, {}))

            st.divider()

            with st.expander("Raw cmd + env"):
                st.code(cfg.cmd)
                if cfg.env:
                    st.markdown("**Env (injected before exec):**")
                    for entry in cfg.env:
                        st.code(entry, language="bash")
