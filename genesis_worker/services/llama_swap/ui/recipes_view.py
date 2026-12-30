"""View the merged recipe store: bundled + user override file, with reload.

Layout mirrors config_editor.py: sources at top, a reload button, one
expander per recipe.
"""

from __future__ import annotations

from typing import Any

import streamlit as st
import yaml
from pydantic import ValidationError

from genesis_worker.services.llama_swap.engines import engine_module
from genesis_worker.services.llama_swap.recipes import Recipe
from genesis_worker.services.llama_swap.ui._knob_form import render_knob_form

SERVICE_NAME = "llama_swap"

worker = st.session_state["worker"]
svc = worker.service(SERVICE_NAME)


# ---------------------------------------------------------------------------
# Helpers (defined first so the page loop can call them by name)
# ---------------------------------------------------------------------------


def _badge(source: str) -> str:
    return {"bundled": "bundled", "override": "override"}.get(source, "bundled")


def _recipe_knob_delta(recipe: Recipe) -> dict[str, Any]:
    """The knobs the operator changed in the recipe's knob form.

    The form is generated from the engine's own knob spec, so it offers
    the engine's vocabulary and nothing else. It returns the knobs that
    differ from the recipe's own values, so an untouched widget changes
    nothing.

    A recipe that names no engine has no form: its knobs apply to
    every engine that declares them and stay in the YAML body.
    """
    engine_type = recipe.engine
    if engine_type is None:
        return {}
    spec = engine_module(engine_type).knob_spec()
    delta = render_knob_form(
        spec,
        key_prefix=f"recipe-{recipe.name}",
        current={},
        effective=recipe.knobs,
    )
    # An untouched mapping widget reads back as an empty mapping. That is
    # "not set", not a value — unless the recipe carried one.
    return {name: value for name, value in delta.items() if value != {} or name in recipe.knobs}


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

st.title("Recipes")
st.caption("Bundled recipes + your override file. Reload to pick up file edits.")

for source, path in svc.recipe_sources:
    note = "" if source == "bundled" or path.exists() else "  (not present)"
    st.markdown(f"`{source}: {path}`{note}")

reload_key = "reload-recipes-view"
if st.button("↻ Reload recipes", key=reload_key):
    svc.reload_recipes()
    st.success("Reloaded")
    st.rerun()

st.divider()
with st.container(border=True):
    st.subheader("Add new recipe")
    st.caption(
        "Create a recipe override. The overlay replaces bundled recipes wholesale per name. "
        "Use `match` for family detection; omit for default recipe. The engine's knobs go "
        "under `knobs:`."
    )
    new_name = st.text_input("Recipe name", key="new-recipe-name")
    template = (
        'match: ""\n'
        "engine: llama-server\n"
        "knobs:\n"
        "  binary: null\n"
        "  sampling:\n"
        "    temp: 0.8\n"
        "    top_p: 0.95\n"
        "    top_k: 40\n"
        "    min_p: 0.0\n"
        "    presence_penalty: 0.0\n"
        "    repeat_penalty: 1.0\n"
        "  chat_template_file: null\n"
        "  chat_template_kwargs: {}\n"
        "  parallel: null\n"
        "  spec: null\n"
        "  kv_cache: null\n"
        "  mmproj_offload: false\n"
        "  ctx_min: null\n"
        "  ctx_size: null\n"
        "  reasoning_budget: 0\n"
        '  reasoning_budget_message: ""\n'
    )
    new_yaml = st.text_area(
        "Recipe YAML body",
        value=template,
        key="new-recipe-yaml",
        height=240,
    )
    if st.button("Add recipe", key="add-recipe"):
        if not new_name:
            st.error("Name is required")
        else:
            try:
                parsed = yaml.safe_load(new_yaml) or {}
                if not isinstance(parsed, dict):
                    raise TypeError("YAML root must be a mapping")
                svc.save_recipe_override(new_name, parsed)
                st.success(f"Recipe {new_name} added")
                st.rerun()
            except (yaml.YAMLError, ValidationError, OSError, TypeError) as exc:
                st.error(f"Add failed: {exc}")

recipes = svc.list_recipes()
items: list[tuple[str, Recipe]] = []
if recipes.default is not None:
    items.append(("default", recipes.default))
items.extend(("matchable", r) for r in recipes.matchable)
if not items:
    st.info("No recipes found.")
    st.stop()

with st.container(border=True):
    st.subheader("Recipes")
    for kind, recipe in items:
        label = f"{recipe.name}  ({kind})  ({_badge(recipe.source)})"
        with st.expander(label):
            st.code(
                yaml.safe_dump(recipe.model_dump(exclude={"source"}), sort_keys=False),
                language="yaml",
            )
            with st.expander("Override / Edit"):
                st.caption(
                    "Edit the recipe body. Saving writes the whole recipe to the overlay file, replacing the bundled version."
                )
                default_yaml = yaml.safe_dump(
                    recipe.model_dump(exclude={"source", "name"}), sort_keys=False
                )
                edit_yaml = st.text_area(
                    "Recipe YAML",
                    value=default_yaml,
                    key=f"edit-{recipe.name}",
                    height=240,
                )
                knob_delta = _recipe_knob_delta(recipe)
                if recipe.engine is None:
                    st.info(
                        "This recipe names no engine type, so its knobs apply to every "
                        "engine that declares them. Edit them in the YAML body."
                    )
                else:
                    st.caption(
                        f"The {recipe.engine} knobs, in the engine's own vocabulary. "
                        "Where the form and the YAML body disagree, the form wins."
                    )
                col1, col2 = st.columns(2)
                with col1:
                    if st.button("Save override", key=f"save-{recipe.name}"):
                        try:
                            parsed = yaml.safe_load(edit_yaml) or {}
                            if not isinstance(parsed, dict):
                                raise TypeError("YAML root must be a mapping")
                            knobs = dict(parsed.get("knobs") or {})
                            knobs.update(knob_delta)
                            if knobs:
                                parsed["knobs"] = knobs
                            svc.save_recipe_override(recipe.name, parsed)
                            st.success("Saved")
                            st.rerun()
                        except (yaml.YAMLError, ValidationError, OSError, TypeError) as exc:
                            st.error(f"Save failed: {exc}")
                with col2:
                    if st.button("Delete override", key=f"del-{recipe.name}"):
                        try:
                            svc.delete_recipe_override(recipe.name)
                            st.success("Override removed")
                            st.rerun()
                        except (yaml.YAMLError, ValidationError, OSError) as exc:
                            st.error(f"Delete failed: {exc}")
