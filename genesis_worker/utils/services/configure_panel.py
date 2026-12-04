"""Auto-generated ``configure`` panel for declarative services.

The panel renders a Streamlit form from a service's ``config.option_specs``
(the ``OptionSpec`` dict the loader preserves from the YAML). Each
option gets the right widget for its declared type; ``ui_label``,
``ui_help``, and ``ui_group`` drive the visual layout. The map types
(``env_map``, ``mount_map``) are edited as free-form text, one
``key=value`` per line (ADR-059). Persisting calls into the worker
facade so the file format and rebuild flow stay in one place.

The panel is the front half of ADR-036: the user changes values
on the form, the panel writes them to the service's own override
file (``services/<name>.overrides.json`` — every option, scalars and
maps alike, ADR-057), then asks the worker to rebuild the in-memory
service instance. The running container, if any, is untouched until
the user clicks ``Apply & restart`` or restarts manually on the
service's start/stop controls.

Tests drive :func:`render_configure_panel` against a fake worker
that records calls; the form rendering itself uses ``streamlit``
mock helpers. See ``tests/test_configure_panel.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import streamlit as st
from pydantic import ValidationError

from ...contracts import InferenceService
from ..option_parsers import parse_extra_env, parse_extra_mounts
from ..ports.allocator import DYNAMIC_PORT_RANGE
from ..ports.markers import is_marker, marker_name
from .base import DeclarativeServiceBase
from .spec import OptionSpec

# Widget key prefix. Per-service, per-option, per-row keys avoid
# collisions when the same panel renders for two services or when
# Streamlit reruns share ``st.session_state`` across navigation.
_KEY_PREFIX = "configure"


def _widget_key(svc_name: str, option_name: str, suffix: str = "") -> str:
    return f"{_KEY_PREFIX}-{svc_name}-{option_name}-{suffix}"


def _section_key(svc_name: str, group: str) -> str:
    return f"{_KEY_PREFIX}-{svc_name}-section-{group}"


# --- widget rendering ------------------------------------------------------


def _render_auto_port(
    svc: DeclarativeServiceBase, name: str, spec: OptionSpec, current: Any
) -> Any:
    """Render a port option the framework can allocate (ADR-043).

    The effective port is shown read-only, and a checkbox decides who owns
    the port: ticked, the framework keeps allocating it and Apply writes
    nothing for this option (so the YAML default — the marker — survives);
    unticked, the number input's value is written and the port is pinned.

    The checkbox is also the way back: a pinned port renders it unticked,
    so the operator can hand the port back to the framework.
    """
    label = spec.ui_label or name
    help_text = spec.ui_help or None
    marker = marker_name(current) or ""
    effective = (
        svc.port_binder().allocated(marker)
        if marker
        else (current if isinstance(current, int) else None)
    )
    if marker:
        detail = f"host port {effective}" if effective is not None else "not allocated yet"
        st.caption(f"{label}: assigned automatically — {detail}")
    else:
        detail = f"host port {effective}" if effective is not None else "no port set"
        st.caption(f"{label}: pinned — {detail}")
    auto = st.checkbox(
        "Assign automatically",
        value=bool(marker),
        key=_widget_key(svc.name, name, "auto"),
        help=help_text,
    )
    if auto:
        return None
    # Untick the box to pin a port: seed with the port the framework would
    # have allocated, so pinning keeps the same port where possible.
    seed = effective if effective is not None else DYNAMIC_PORT_RANGE[0]
    return st.number_input(
        label,
        value=int(seed),
        min_value=1,
        max_value=65535,
        step=1,
        key=_widget_key(svc.name, name, "port"),
    )


def _render_scalar(svc: InferenceService, name: str, spec: OptionSpec, current: Any) -> Any:
    """Render a scalar (string / int / float / bool / port / path) widget.

    Returns the parsed value the form just submitted. Streamlit reruns
    the script on every interaction, so this is called once per
    rerun; the widget state survives via the explicit ``key`` we
    pass.
    """
    label = spec.ui_label or name
    help_text = spec.ui_help or None
    key = _widget_key(svc.name, name)

    if spec.type == "bool":
        return st.checkbox(label, value=bool(current), key=key, help=help_text)

    if spec.type == "port":
        # A port option may carry a ``$auto_port.<name>`` marker instead of
        # a number — the framework allocates it (ADR-043). It gets its own
        # widget; a ``number_input`` cannot seed from a marker. The widget
        # is chosen by the SPEC (the YAML declares an auto-port), so the
        # ownership checkbox stays reachable once the port is pinned.
        if isinstance(svc, DeclarativeServiceBase) and (
            is_marker(current) or is_marker(spec.default)
        ):
            return _render_auto_port(svc, name, spec, current)
        # ``port`` carries an int constraint; number_input with min/max
        # matches the constraint at the widget level. The pydantic
        # field re-validates at Apply time.
        return st.number_input(
            label,
            value=int(current) if isinstance(current, int) else 0,
            min_value=1,
            max_value=65535,
            step=1,
            key=key,
            help=help_text,
        )

    if spec.type == "int":
        return st.number_input(
            label,
            value=int(current) if isinstance(current, int) else 0,
            step=1,
            key=key,
            help=help_text,
        )

    if spec.type == "float":
        return st.number_input(
            label,
            value=float(current) if isinstance(current, (int, float)) else 0.0,
            step=0.1,
            format="%.4f",
            key=key,
            help=help_text,
        )

    if spec.type == "string":
        return st.text_input(
            label,
            value=str(current) if current is not None else "",
            key=key,
            help=help_text,
        )

    if spec.type == "path":
        return st.text_input(
            label,
            value=str(current) if current is not None else "",
            key=key,
            help=help_text,
        )

    return None  # Unknown scalar type; form skips it.


def _render_list(svc: InferenceService, name: str, spec: OptionSpec, current: Any) -> Any:
    """Render a list-typed widget. Comma-separated text for v1 simplicity."""
    label = spec.ui_label or name
    help_text = spec.ui_help or None
    key = _widget_key(svc.name, name)

    items = list(current) if isinstance(current, list) else []
    if spec.type == "list[string]":
        text = ", ".join(str(x) for x in items)
        edited = st.text_input(label, value=text, key=key, help=help_text)
        return [s.strip() for s in edited.split(",") if s.strip()]
    if spec.type == "list[int]":
        text = ", ".join(str(x) for x in items)
        edited = st.text_input(label, value=text, key=key, help=help_text)
        out: list[int] = []
        for chunk in edited.split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                out.append(int(chunk))
            except ValueError:
                st.warning(f"{name}: ignoring non-integer {chunk!r}")
        return out
    if spec.type == "list[path]":
        text = "\n".join(str(x) for x in items)
        edited = st.text_area(label, value=text, key=key, help=help_text)
        return [line for line in edited.splitlines() if line.strip()]
    return None


def _map_to_text(mapping: Mapping[str, Any]) -> str:
    """Render a map option's value as ``key=value`` lines."""
    return "\n".join(f"{k}={v}" for k, v in mapping.items())


def _render_map_area(
    svc: InferenceService,
    name: str,
    spec: OptionSpec,
    current: Any,
    *,
    hint: str,
    parse: Callable[[str], dict[str, str]],
    unit: str,
) -> dict[str, str]:
    """Edit a map option as free-form text, one ``key=value`` per line.

    ADR-059: the row editor kept its rows in session state and mutated
    them from buttons, which the dialog's fragment reruns could not
    survive. A text area owns a single string, so there is no row list
    to desynchronise and nothing to rerun.
    """
    label = spec.ui_label or name
    help_text = spec.ui_help or None
    key = _widget_key(svc.name, name, "text")
    existing = dict(current) if isinstance(current, Mapping) else {}
    if key not in st.session_state:
        # Seed from the current value (ctx.options merge → typed
        # options instance → the map is a ``dict``), so an empty text
        # area cannot wipe the saved map on Apply.
        st.session_state[key] = _map_to_text(existing)
    st.caption(hint)
    raw = st.text_area(label, key=key, height=200, help=help_text)
    parsed = parse(raw)
    st.caption(f"`{len(parsed)}` {unit} parsed.")
    return parsed


def _render_env_map(svc: InferenceService, name: str, spec: OptionSpec, current: Any) -> Any:
    """Text editor for ``env_map`` options — one ``KEY=VALUE`` per line."""
    return _render_map_area(
        svc,
        name,
        spec,
        current,
        hint=(
            "One `KEY=VALUE` per line. Matching quotes are stripped, unquoted spaces "
            "are preserved, `#` comments and blank lines are ignored."
        ),
        parse=parse_extra_env,
        unit="env var(s)",
    )


def _render_mount_map(svc: InferenceService, name: str, spec: OptionSpec, current: Any) -> Any:
    """Text editor for ``mount_map`` options — container path first."""
    return _render_map_area(
        svc,
        name,
        spec,
        current,
        hint=(
            "One `<container path>=<host path>` per line. Matching quotes are "
            "stripped, `#` comments and blank lines are ignored."
        ),
        parse=parse_extra_mounts,
        unit="mount(s)",
    )


def _render_option(svc: InferenceService, name: str, spec: OptionSpec, current: Any) -> Any:
    """Dispatch to the per-type widget. Returns the submitted value or ``None``."""
    if spec.type in {"string", "int", "float", "bool", "port", "path"}:
        return _render_scalar(svc, name, spec, current)
    if spec.type in {"list[string]", "list[int]", "list[path]"}:
        return _render_list(svc, name, spec, current)
    if spec.type == "env_map":
        return _render_env_map(svc, name, spec, current)
    if spec.type == "mount_map":
        return _render_mount_map(svc, name, spec, current)
    return None


# --- persistence -----------------------------------------------------------


def _persist(
    worker: Any,
    svc: DeclarativeServiceBase,
    scalars: Mapping[str, Any],
    maps: Mapping[str, Any],
) -> None:
    """Write the form values to the service's own override file.

    Every option of the service — scalars and maps alike — lands in
    ``<config_dir>/services/<name>.overrides.json``, keyed by the option
    name. That file is read live on every option-slice read, so the value
    reaches the service instance, the container and the form without a
    settings re-resolve (ADR-057).

    The flat ``user-overrides.env`` keeps the instance-wide keys. The
    per-service keys this panel used to write there are removed on the
    way: the panel owns them, and leaving a stale copy behind would
    shadow the operator's later hand edit (the sidecar wins on key
    collisions).

    Keys the panel does not render — an orchestrator-pushed option
    (ADR-046), a service's own state — are preserved: the panel replaces
    only the options it renders, so it can still *remove* one (unticking
    "assign automatically") without wiping the rest.
    """
    managed = set(svc.config.option_specs)
    current = worker.read_service_overrides(svc.name)
    preserved = {k: v for k, v in current.items() if k not in managed}
    worker.write_service_overrides(svc.name, {**preserved, **scalars, **maps})

    # The migration: drop the per-service keys the panel used to own in
    # the flat file. Every other key in it survives.
    prefix = f"GENESIS_SERVICES__{svc.name.upper()}__"
    flat_managed = {f"{prefix}{name.upper()}" for name in managed}
    remaining = {k: v for k, v in worker.read_user_overrides().items() if k not in flat_managed}
    worker.write_user_overrides(remaining)


def _live_options(worker: Any, svc: DeclarativeServiceBase) -> Mapping[str, Any]:
    """The service's on-disk option overrides, validated against its schema.

    The form seeds from the instance, which is a cache of the disk; an
    edit made outside this process (or in the API process) is invisible
    to it. This is the disk's answer. An unreadable or invalid override
    file produces an inline error and an empty overlay — the form falls
    back to the instance's values rather than crashing.
    """
    try:
        live = worker.read_service_overrides(svc.name)
    except Exception as exc:  # noqa: BLE001 — surface inline
        st.error(f"Could not read the on-disk options for {svc.name}: {exc}")
        return {}
    try:
        validated = svc.options_model(**live)
    except (TypeError, ValidationError) as exc:
        st.error(
            f"The on-disk options for {svc.name} are invalid — "
            f"the form shows the last known values: {exc}"
        )
        return {}
    fields = svc.options_model.model_fields
    return {name: getattr(validated, name) for name in live if name in fields}


# --- top-level --------------------------------------------------------------


def render_configure_panel(svc: InferenceService) -> None:
    """Render a ``Configure`` button that opens the form in a modal dialog.

    The status page stays focused on operational info (install /
    start / stop, container state, logs). The form is dense and
    only relevant when the operator wants to change settings, so it
    lives behind a modal trigger rather than dumping inline on the
    page (ADR-036).
    """
    if not isinstance(svc, DeclarativeServiceBase):
        st.info("This service does not expose a declarative options schema.")
        return
    option_specs: Mapping[str, OptionSpec] = svc.config.option_specs
    if not option_specs:
        st.info("This service exposes no user-editable options.")
        return

    if st.button(
        "Configure",
        key=_widget_key(svc.name, "open"),
        type="primary",
        use_container_width=True,
    ):
        _open_configure_dialog(svc)


@st.dialog("Configure", width="large")
def _open_configure_dialog(svc: InferenceService) -> None:
    """Modal form. Reads / writes the same persistence layer as before.

    The dialog owns the form widgets and the ``Apply`` /
    ``Apply & restart`` actions. Only an Apply persists anything: a
    typed-but-unapplied edit lives in the widgets' session state until
    the next full app run, never on disk. Closing the dialog therefore
    discards nothing that was applied, and nothing that was not.
    """
    worker = st.session_state["worker"]
    if not isinstance(svc, DeclarativeServiceBase):
        st.info("This service does not expose a declarative options schema.")
        return
    option_specs: Mapping[str, OptionSpec] = svc.config.option_specs
    current_options = svc.options
    # The instance is a cache of the disk (ADR-057); the sidecar is the
    # disk's answer for the options it overrides (ADR-057).
    live = _live_options(worker, svc)

    by_group: dict[str, list[tuple[str, OptionSpec]]] = {}
    for name, spec in option_specs.items():
        by_group.setdefault(spec.ui_group or "General", []).append((name, spec))

    scalars: dict[str, Any] = {}
    maps: dict[str, Any] = {}
    for group in sorted(by_group):
        st.subheader(group)
        for name, spec in by_group[group]:
            current = getattr(current_options, name, spec.default)
            if name in live:
                current = live[name]
            value = _render_option(svc, name, spec, current)
            if value is None:
                continue
            if spec.type in {"env_map", "mount_map"}:
                maps[name] = value
            else:
                scalars[name] = value

    cols = st.columns(2)
    with cols[0]:
        apply_clicked = st.button(
            "Apply",
            key=_widget_key(svc.name, "apply"),
            type="primary",
            use_container_width=True,
        )
    with cols[1]:
        apply_restart_clicked = st.button(
            "Apply & restart",
            key=_widget_key(svc.name, "apply-restart"),
            use_container_width=True,
        )

    if apply_clicked or apply_restart_clicked:
        _handle_apply(
            worker,
            svc,
            scalars,
            maps,
            also_restart=apply_restart_clicked,
        )


def _handle_apply(
    worker: Any,
    svc: DeclarativeServiceBase,
    scalars: Mapping[str, Any],
    maps: Mapping[str, Any],
    *,
    also_restart: bool,
) -> None:
    """Persist form values, rebuild the in-memory service, optionally restart.

    Order matters: if the user asked for a restart and the service is
    running, we **stop first** so the subsequent rebuild doesn't
    refuse (the rebuild check rejects rebuilds of running services).
    Then persist + rebuild, then start. If the start fails, the
    config stays persisted and the service stays stopped — no
    rollback (ADR-036, decision 4).

    Construct-first, swap-last: the persist + rebuild steps run
    before the restart. If persist or rebuild raises, the file may
    or may not be on disk; the running container keeps its old
    config until the user fixes the bad input and retries.
    """
    was_running = svc.is_running()

    # Stop first when we're going to restart and the service is
    # currently running — the rebuild refuses otherwise.
    if also_restart and was_running:
        try:
            worker.stop_service(svc.name)
        except Exception as exc:  # noqa: BLE001
            st.error(f"Could not stop the service before applying: {exc}")
            return

    try:
        _persist(worker, svc, scalars, maps)
        worker.rebuild_service(svc.name)
    except Exception as exc:  # noqa: BLE001 — surface inline
        st.error(f"Apply failed: {exc}")
        return

    if not also_restart:
        if was_running:
            st.success(
                "Saved. The service is still running with the old config — restart to apply."
            )
        else:
            st.success("Saved.")
        return

    try:
        worker.start_service(svc.name)
    except Exception as exc:  # noqa: BLE001
        st.error(
            f"Config saved; restart failed: {exc}. "
            "The service is stopped with the new config — start it manually."
        )
        return

    st.success("Saved and restarted.")
    st.rerun()


__all__ = ["render_configure_panel"]
