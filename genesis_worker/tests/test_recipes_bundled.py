"""The bundled recipes: the migration changed the shape, not the effect.

``GOLDEN`` was captured before the knob migration — every recipe's
payload, the knobs it resolves to, and a digest of the command it
renders. The migration moved the payload under ``knobs:`` and renamed
the engine tag; the effect must not move.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from genesis_worker.services.llama_swap.engines import radiance as radiance_module
from genesis_worker.services.llama_swap.engines.base import DetectedFileSet, ModelKind
from genesis_worker.services.llama_swap.engines.llama_server import DATA_DIR
from genesis_worker.services.llama_swap.generate_config import (
    BuildOptions,
    EvaluatedConfig,
    evaluate_recipe,
)
from genesis_worker.services.llama_swap.recipes import BUNDLED_RECIPES_PATH, Recipe, Recipes

GOLDEN = {
    "default": {
        "cmd": "ff6174051ccaf1de",
        "knobs": {
            "ctx_min": 131072,
            "parallel": 1,
            "sampling": {"temp": 0.8, "top_k": 40, "top_p": 0.95},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "ctx_min": 131072,
            "parallel": 1,
            "sampling": {"temp": 0.8, "top_k": 40, "top_p": 0.95},
        },
    },
    "qwen3.6-thinking": {
        "cmd": "f5cfb8ca45729909",
        "knobs": {
            "chat_template_kwargs": {"preserve_thinking": True},
            "reasoning_budget": 12288,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"preserve_thinking": True},
            "ctx_min": 131072,
            "parallel": 1,
            "reasoning_budget": 12288,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
    },
    "qwen3.6-instruct": {
        "cmd": "38ab682764b9e5ce",
        "knobs": {
            "chat_template_kwargs": {"enable_thinking": False},
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
            "spec": {"n_max": 2, "p_min": 0.75, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"enable_thinking": False},
            "ctx_min": 131072,
            "parallel": 1,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
            "spec": {"n_max": 2, "p_min": 0.75, "type": "draft-mtp"},
        },
    },
    "qwen3.6-27b-thinking": {
        "cmd": "5bb286ef417492cf",
        "knobs": {
            "chat_template_kwargs": {"preserve_thinking": True},
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"preserve_thinking": True},
            "ctx_min": 131072,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
    },
    "qwen3.6-27b-instruct": {
        "cmd": "4f7deccec81514d3",
        "knobs": {
            "chat_template_kwargs": {"enable_thinking": False},
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
            "spec": {"n_max": 2, "p_min": 0.75, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"enable_thinking": False},
            "ctx_min": 131072,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
            "spec": {"n_max": 2, "p_min": 0.75, "type": "draft-mtp"},
        },
    },
    "qwen3.6-27b-uncensored-heretic-thinking": {
        "cmd": "55cd34b4d67994aa",
        "knobs": {
            "chat_template_kwargs": {"preserve_thinking": True},
            "ctx_min": 40960,
            "kv_cache": "q4_0",
            "mmproj_offload": True,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"preserve_thinking": True},
            "ctx_min": 40960,
            "kv_cache": "q4_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
    },
    "qwen3.6-27b-uncensored-heretic-instruct": {
        "cmd": "2331bfec671eba22",
        "knobs": {
            "chat_template_kwargs": {"enable_thinking": False},
            "ctx_min": 40960,
            "kv_cache": "q4_0",
            "mmproj_offload": True,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
            "spec": {"n_max": 2, "p_min": 0.75, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"enable_thinking": False},
            "ctx_min": 40960,
            "kv_cache": "q4_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
            "spec": {"n_max": 2, "p_min": 0.75, "type": "draft-mtp"},
        },
    },
    "qwen-3.8-27b-assistant": {
        "cmd": "eb302409d281720f",
        "knobs": {
            "chat_template_kwargs": {"enable_thinking": False},
            "ctx_min": 65536,
            "kv_cache": "q8_0",
            "mmproj_offload": False,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"enable_thinking": False},
            "ctx_min": 65536,
            "kv_cache": "q8_0",
            "mmproj_offload": False,
            "parallel": 1,
            "reasoning_budget": 0,
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 1.5,
                "temp": 0.7,
                "top_k": 20,
                "top_p": 0.8,
            },
        },
    },
    "qwen-3.8-27b-agent-fast": {
        "cmd": "162d77ceb977f920",
        "knobs": {
            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "medium"},
            "ctx_min": 32768,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "medium"},
            "ctx_min": 32768,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
    },
    "qwen-3.8-27b-agent-long": {
        "cmd": "a91d6e1414fbf215",
        "knobs": {
            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "medium"},
            "ctx_min": 98304,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "medium"},
            "ctx_min": 98304,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
        },
    },
    "qwen-3.8-27b-agent-xhigh": {
        "cmd": "b46ddfe9e601b3fe",
        "knobs": {
            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "xhigh"},
            "ctx_min": 98304,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_kwargs": {"preserve_thinking": True, "reasoning_effort": "xhigh"},
            "ctx_min": 98304,
            "kv_cache": "q8_0",
            "mmproj_offload": True,
            "parallel": 1,
            "reasoning_budget": 16384,
            "reasoning_budget_message": "Final answer:",
            "sampling": {
                "min_p": 0.0,
                "presence_penalty": 0.0,
                "repeat_penalty": 1.0,
                "temp": 1.0,
                "top_k": 20,
                "top_p": 0.95,
            },
        },
    },
    "gemma4": {
        "cmd": "6f10b2de4db4d5fe",
        "knobs": {
            "chat_template_file": "gemma-4-chat-template.jinja",
            "reasoning_budget": 8192,
            "reasoning_budget_message": "Final answer:",
            "sampling": {"temp": 1.0, "top_k": 64, "top_p": 0.95},
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "chat_template_file": "gemma-4-chat-template.jinja",
            "ctx_min": 131072,
            "parallel": 1,
            "reasoning_budget": 8192,
            "reasoning_budget_message": "Final answer:",
            "sampling": {"temp": 1.0, "top_k": 64, "top_p": 0.95},
            "spec": {"n_max": 2, "type": "draft-mtp"},
        },
    },
    "ornith": {
        "cmd": "01520b2d83862914",
        "knobs": {"sampling": {"temp": 0.6, "top_k": 20, "top_p": 0.95}},
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "ctx_min": 131072,
            "parallel": 1,
            "sampling": {"temp": 0.6, "top_k": 20, "top_p": 0.95},
        },
    },
    "bonsai": {
        "cmd": "4b1cbd76d9357f23",
        "knobs": {
            "binary": "vendor/prism-llama.cpp/build/bin/llama-server",
            "ctx_min": 150000,
            "kv_cache": "q8_0",
            "sampling": {"temp": 0.7, "top_k": 20, "top_p": 0.95},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/prism-llama.cpp/build/bin/llama-server",
            "ctx_min": 150000,
            "kv_cache": "q8_0",
            "parallel": 1,
            "sampling": {"temp": 0.7, "top_k": 20, "top_p": 0.95},
        },
    },
    "rocinante-xl": {
        "cmd": "e450d7e5aaca1d5f",
        "knobs": {
            "ctx_min": 16384,
            "kv_cache": "q8_0",
            "sampling": {"repeat_penalty": 1.05, "temp": 0.75, "top_k": 100, "top_p": 0.92},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "ctx_min": 16384,
            "kv_cache": "q8_0",
            "parallel": 1,
            "sampling": {"repeat_penalty": 1.05, "temp": 0.75, "top_k": 100, "top_p": 0.92},
        },
    },
    "lfm2": {
        "cmd": "d925bdfa63ae79b6",
        "knobs": {
            "ctx_min": 131072,
            "reasoning_budget": 4096,
            "reasoning_budget_message": "Final answer:",
            "sampling": {"repeat_penalty": 1.1, "temp": 0.1, "top_k": 50},
        },
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "ctx_min": 131072,
            "parallel": 1,
            "reasoning_budget": 4096,
            "reasoning_budget_message": "Final answer:",
            "sampling": {"repeat_penalty": 1.1, "temp": 0.1, "top_k": 50},
        },
    },
    "muse-glimmer": {
        "cmd": "934a273bcdd54020",
        "knobs": {"ctx_min": 40960, "sampling": {"temp": 1.0, "top_k": 64, "top_p": 0.95}},
        "resolved": {
            "binary": "/golden/repo/vendor/llama.cpp/build/bin/llama-server",
            "ctx_min": 40960,
            "parallel": 1,
            "sampling": {"temp": 1.0, "top_k": 64, "top_p": 0.95},
        },
    },
    "radiance-qwen": {"cmd": "65b93f63e3eaeb42", "knobs": {}, "resolved": {}},
    "radiance-qwen3-8-27b-mxfp4": {
        "cmd": "65b93f63e3eaeb42",
        "knobs": {
            "gpu_headroom_mib": 96,
            "kv_cache_dtype": "i8",
            "max_model_len": 32768,
            "max_num_seqs": 8,
            "tp": 1,
        },
        "resolved": {
            "gpu_headroom_mib": 96,
            "kv_cache_dtype": "i8",
            "max_model_len": 32768,
            "max_num_seqs": 8,
            "tp": 1,
        },
    },
}


REPO_ROOT = Path("/golden/repo")

GGUF_FILES = DetectedFileSet(
    main=Path("/golden/models/model.gguf"),
    filename="model.gguf",
    mmproj=None,
    draft=None,
    is_mtp=False,
    weight_bytes=10_000_000_000,
    model_kind=ModelKind.GGUF,
)

RAD_FILES = DetectedFileSet(
    main=Path("/golden/models/model.rad"),
    filename="model.rad",
    mmproj=None,
    draft=None,
    is_mtp=False,
    weight_bytes=10_000_000_000,
    model_kind=ModelKind.RAD,
)


@pytest.fixture(autouse=True)
def _stub_group_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's render groups: fixed, so the command is deterministic."""
    monkeypatch.setattr(radiance_module, "resolve_group_gids", lambda names: ())


def _normalise(text: str) -> str:
    """The machine-specific part of a command is a placeholder."""
    return text.replace(str(DATA_DIR), "<data>")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _evaluate(recipe: Recipe, default: Recipe | None) -> EvaluatedConfig:
    is_rad = recipe.engine == "radiance"
    options = BuildOptions(
        repo_root=REPO_ROOT,
        engine_extra={
            "radiance": {
                "image_ref": "stilldeadcode/radiance:latest",
                "config_dir": Path("/golden/config"),
            }
        },
    )
    return evaluate_recipe(
        recipe,
        RAD_FILES if is_rad else GGUF_FILES,
        entry_id="golden",
        name="Golden",
        default_recipe=default,
        options=options,
        overrides={},
    )


def _resolved(knobs: dict) -> dict:
    return {key: value for key, value in knobs.items() if value not in (None, {}, [], "")}


# ---------------------------------------------------------------------------
# The bundled recipes
# ---------------------------------------------------------------------------


def test_the_bundled_recipes_ship_with_the_plugin() -> None:
    assert BUNDLED_RECIPES_PATH.is_file()
    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    assert recipes.default is not None
    assert recipes.default.engine is None
    assert recipes.matchable
    assert {recipe.engine for recipe in recipes.matchable} == {
        "llama-server",
        "radiance",
    }


def test_a_tagged_bundled_recipe_dumps_to_yaml() -> None:
    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    tagged = next(recipe for recipe in recipes.matchable if recipe.engine is not None)

    dumped = yaml.safe_dump(tagged.model_dump(exclude={"source"}))

    engine = tagged.engine
    assert engine is not None
    assert f"engine: {engine}" in dumped


# ---------------------------------------------------------------------------
# The golden: the migration changed the shape, not the effect
# ---------------------------------------------------------------------------


def test_every_bundled_recipe_carries_the_golden_payload() -> None:
    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    assert recipes.default is not None
    by_name = {recipe.name: recipe for recipe in recipes.matchable}
    by_name[recipes.default.name] = recipes.default
    for name, entry in GOLDEN.items():
        assert by_name[name].knobs == entry["knobs"], name


def test_every_bundled_recipe_resolves_to_the_golden_knobs() -> None:
    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    assert recipes.default is not None
    by_name = {recipe.name: recipe for recipe in recipes.matchable}
    by_name[recipes.default.name] = recipes.default
    for name, entry in GOLDEN.items():
        evaluated = _evaluate(by_name[name], recipes.default)
        assert _resolved(dict(evaluated.knobs)) == entry["resolved"], name


def test_every_bundled_recipe_renders_the_golden_command() -> None:
    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    assert recipes.default is not None
    by_name = {recipe.name: recipe for recipe in recipes.matchable}
    by_name[recipes.default.name] = recipes.default
    for name, entry in GOLDEN.items():
        evaluated = _evaluate(by_name[name], recipes.default)
        assert _digest(_normalise(evaluated.cmd)) == entry["cmd"], name
