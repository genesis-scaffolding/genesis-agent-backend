"""The generic knob form: one widget per knob kind, from the engine's spec.

The form is generated from the same spec the validator uses, so a knob
cannot be shown that the engine would reject. A knob the operator leaves
alone is not written, so the recipe's value stands.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import streamlit as st
import yaml

from genesis_worker.services.llama_swap.engines.knobs import EngineKnob, EngineKnobSpec

# The option that means "no value": the cascade decides.
CASCADE = "(use cascade)"


def render_knob_form(
    spec: EngineKnobSpec,
    *,
    key_prefix: str,
    current: Mapping[str, Any],
    effective: Mapping[str, Any],
) -> dict[str, Any]:
    """Render the knobs of one engine; return the override values set.

    ``current`` is the entry's existing override, ``effective`` the values
    the engine resolved for it.
    """
    values: dict[str, Any] = {}
    for knob in spec.knobs:
        if not knob.per_model:
            continue
        override_value = current.get(knob.name)
        effective_value = effective.get(knob.name)
        initial = override_value if override_value is not None else effective_value
        new = _render_widget(knob, initial, key_prefix=key_prefix)
        if new is None:
            continue
        if knob.name in current or new != _comparable(knob, effective_value):
            values[knob.name] = new
    return values


def _comparable(knob: EngineKnob, value: Any) -> Any:
    """The effective value as the widget compares against it."""
    if knob.kind == "bool":
        return bool(value)
    return value


def _render_widget(knob: EngineKnob, initial: Any, *, key_prefix: str) -> Any:
    """One widget for one knob. ``None`` means "not set"."""
    key = f"{key_prefix}-{knob.name}"
    label = knob.label if initial is None else f"{knob.label} (effective: {initial})"
    kind = knob.kind
    if kind == "int":
        value = st.number_input(
            label,
            min_value=int(knob.minimum) if knob.minimum is not None else None,
            max_value=int(knob.maximum) if knob.maximum is not None else None,
            value=int(initial) if isinstance(initial, int) else None,
            step=1,
            key=key,
            help=knob.help,
        )
        return int(value) if value is not None else None
    if kind == "float":
        value = st.number_input(
            label,
            min_value=knob.minimum,
            max_value=knob.maximum,
            value=float(initial) if isinstance(initial, (int, float)) else None,
            step=0.05,
            key=key,
            help=knob.help,
        )
        return float(value) if value is not None else None
    if kind == "bool":
        return bool(st.checkbox(label, value=bool(initial), key=key, help=knob.help))
    if kind == "select":
        options = [CASCADE, *knob.vocabulary]
        index = options.index(initial) if isinstance(initial, str) and initial in options else 0
        choice = st.selectbox(
            label,
            options,
            index=index,
            key=key,
            help="\n\n".join(
                f"{value}: {knob.hints[value]}" for value in knob.vocabulary if value in knob.hints
            )
            or knob.help,
        )
        return None if choice == CASCADE else choice
    if kind in ("mapping", "model"):
        text = st.text_area(
            label,
            value=_dump(initial),
            key=key,
            height=100,
            help=knob.help,
        )
        return _parse_mapping(text)
    if kind == "list":
        text = st.text_area(
            label,
            value="\n".join(str(item) for item in initial)
            if isinstance(initial, (list, tuple))
            else "",
            key=key,
            height=80,
            help=knob.help,
        )
        items = [line.strip() for line in text.splitlines() if line.strip()]
        return items or None
    # str and path
    value = st.text_input(
        label,
        value=str(initial) if initial is not None else "",
        key=key,
        help=knob.help,
    )
    return value.strip() or None


def _dump(value: Any) -> str:
    """The value as YAML, for the mapping widgets."""
    if not value:
        return ""
    return yaml.safe_dump(dict(value), sort_keys=False)


def _parse_mapping(text: str) -> dict[str, Any] | None:
    """The text as a mapping. ``None`` when it is not one."""
    raw = (text or "").strip()
    if not raw:
        return {}
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError:
        st.error("The value must be a YAML mapping.")
        return None
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        st.error("The value must be a YAML mapping.")
        return None
    return {str(key): item for key, item in parsed.items()}


__all__ = ["CASCADE", "render_knob_form"]
