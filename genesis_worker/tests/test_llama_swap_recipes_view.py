"""The recipes view: the recipe editor renders the engine's own knob form.

The form is generated from the engine module's knob spec, so it offers
the engine's vocabulary (llama-server's KV cache types, radiance's
dtypes) and nothing else.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from streamlit.testing.v1 import AppTest

from genesis_worker import GenesisWorker
from genesis_worker.settings import PathsSettings, Settings

PAGE = Path(__file__).resolve().parents[1] / "services" / "llama_swap" / "ui" / "recipes_view.py"

RECIPE = "qwen3.6-thinking"


def _make_worker(tmp_path: Path) -> GenesisWorker:
    settings = Settings(
        paths=PathsSettings(
            data_dir=tmp_path / "data",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "log",
        )
    )
    return GenesisWorker(settings=settings)


def _open_page(tmp_path: Path) -> AppTest:
    at = AppTest.from_file(str(PAGE), default_timeout=60)
    at.session_state["worker"] = _make_worker(tmp_path)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_the_editor_renders_the_knob_form_of_the_recipes_engine(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    knob = at.selectbox(key=f"recipe-{RECIPE}-kv_cache")
    options = list(knob.options)
    # The engine's own vocabulary, not a hand-written list.
    assert "q8_0" in options
    assert "q4_0" in options
    assert "(use cascade)" in options


def test_the_recipe_without_an_engine_type_has_no_knob_form(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    infos = "\n".join(item.value for item in at.info)
    assert "names no engine type" in infos, infos
    assert all(sb.key != "recipe-default-kv_cache" for sb in at.selectbox)


def test_saving_the_form_writes_the_knob_to_the_overlay(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    at.selectbox(key=f"recipe-{RECIPE}-kv_cache").select("q4_0").run()
    assert not at.exception, [e.value for e in at.exception]

    at.button(key=f"save-{RECIPE}").click().run()
    assert not at.exception, [e.value for e in at.exception]

    svc = at.session_state["worker"].service("llama_swap")
    overlay = yaml.safe_load(svc.recipe_overlay_path.read_text())
    knobs = overlay["recipes"][RECIPE]["knobs"]
    assert knobs["kv_cache"] == "q4_0"
    # The recipe's own knobs survive the edit.
    assert knobs["sampling"]["temp"] == 1.0


def test_saving_without_a_change_keeps_the_recipe_as_it_is(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    at.button(key=f"save-{RECIPE}").click().run()
    assert not at.exception, [e.value for e in at.exception]

    svc = at.session_state["worker"].service("llama_swap")
    overlay = yaml.safe_load(svc.recipe_overlay_path.read_text())
    knobs = overlay["recipes"][RECIPE]["knobs"]
    assert "kv_cache" not in knobs
    assert knobs["sampling"]["temp"] == 1.0
