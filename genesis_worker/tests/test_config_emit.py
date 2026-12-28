"""Tests for config.yaml generation (build pipeline + PyYAML emit + write-if-changed).

Pure unit tests: the build pipeline, the override path, and the
write-if-changed behaviour. The parity check against the live
``config.yaml`` was removed: it's been validated end-to-end.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece
from genesis_worker.services.llama_swap.engines.base import (
    Deployment,
    EngineIdentity,
    EngineOption,
)
from genesis_worker.services.llama_swap.generate_config import (
    LINKS_KEY,
    SIDECAR_KEY,
    BuildOptions,
    build_config,
    emit_payload,
    make_display_name,
    short_source_label,
    write_config,
)
from genesis_worker.services.llama_swap.recipes import Recipe, Recipes


def test_short_source_label_known_sources() -> None:
    """Known sources produce deterministic short labels (first 3 alnum chars)."""
    assert short_source_label("huggingface") == "hug"
    assert short_source_label("lmstudio") == "lms"


def test_short_source_label_handles_new_sources() -> None:
    """A future source gets a deterministic short label without hardcoding."""
    assert short_source_label("comfyui") == "com"
    assert short_source_label("model_scope") == "mod"
    assert short_source_label("civitai") == "civ"
    assert short_source_label("Civit-AI") == "civ"


def test_short_source_label_empty_returns_sentinel() -> None:
    """Empty string returns a sentinel."""
    assert short_source_label("") == "x"
    assert short_source_label("___") == "x"


def test_make_display_name_strips_gguf_and_appends_variant() -> None:
    """Piece filename with .gguf extension: extension stripped, variant appended."""
    name = make_display_name(
        "acme/qwen36-gguf.gguf",  # piece filename
        Recipe(name="qwen3.6-thinking", match="qwen3.6"),
        multi_match=True,
    )
    assert name == "qwen36-gguf (thinking)"


def test_write_config_writes_when_changed(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    entries = [
        (
            "x",
            {
                "name": "X",
                "cmd": "echo hi\n",
                "proxy": "http://127.0.0.1:${PORT}",
                "ttl": 0,
                "resolved_from": "default",
            },
        )
    ]
    wrote = write_config(out, entries, root="", generated_at="x")
    assert wrote is True
    assert out.is_file()
    assert "echo hi" in out.read_text()


def test_write_config_preserves_mtime_on_noop(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    # Pre-write the literal-block form PyYAML produces for cmd, including
    # the ``generated_at`` and ``root`` fields added in spec-002 chunk 1.
    out.write_text(
        "healthCheckTimeout: 60\n"
        "logLevel: info\n"
        "generated_at: x\n"
        "root: ''\n"
        "models:\n"
        "  x:\n"
        "    name: X\n"
        "    cmd: |\n"
        "      echo hi\n"
        "    proxy: http://127.0.0.1:${PORT}\n"
        "    ttl: 0\n"
        "    resolved_from: default\n"
    )

    mtime_before = out.stat().st_mtime_ns

    entries = [
        (
            "x",
            {
                "name": "X",
                "cmd": "echo hi\n",
                "proxy": "http://127.0.0.1:${PORT}",
                "ttl": 0,
                "resolved_from": "default",
            },
        )
    ]
    # Force the same emission by feeding identical content.
    import time

    time.sleep(0.01)
    wrote = write_config(out, entries, root="", generated_at="x")
    assert wrote is False
    assert out.stat().st_mtime_ns == mtime_before


# ---------------------------------------------------------------------------
# Radiance entries
# ---------------------------------------------------------------------------


def _radiance_catalog() -> Catalog:
    return Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                name="StillDeadcode/qwen3.8-27b-mxfp4",
                source="huggingface",
                pieces=[
                    ModelPiece(
                        role="main",
                        filename="qwen3.8-27b-mxfp4.rad",
                        path=Path("/tmp/vault/models--StillDeadcode--qwen3.8-27b-mxfp4/blobs/sha"),
                        bytes=19_000_000_000,
                    )
                ],
                total_bytes=19_000_000_000,
                directory="/tmp/vault/models--StillDeadcode--qwen3.8-27b-mxfp4",
                notes=[],
                extra={},
            )
        ],
    )


def _radiance_entries(tmp_path: Path) -> list[tuple[str, dict]]:
    options = BuildOptions(
        repo_root=tmp_path,
        engine_extra={
            "radiance": {
                "image_ref": "stilldeadcode/radiance:latest",
                "config_dir": tmp_path / "radiance",
            }
        },
    )
    recipes = Recipes(
        default=Recipe(name="default"),
        matchable=[Recipe(name="radiance-qwen3-8-27b-mxfp4", match="qwen3.8-27b-mxfp4")],
    )
    return build_config(_radiance_catalog(), recipes, options=options)


def test_rad_entry_emits_cmd_stop_and_check_endpoint(tmp_path: Path) -> None:
    entries = _radiance_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    model = payload["models"]["qwen3-8-27b-mxfp4"]
    assert model["cmdStop"] == "docker stop --time 60 ${MODEL_ID}"
    assert model["checkEndpoint"] == "/v1/models"
    assert model["proxy"] == "http://127.0.0.1:${PORT}"


def test_rad_entry_emits_unload_timeout_longer_than_the_stop_grace(tmp_path: Path) -> None:
    entries = _radiance_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    model = payload["models"]["qwen3-8-27b-mxfp4"]
    assert model["unloadTimeout"] > 60


def test_rad_entry_emits_no_env_array(tmp_path: Path) -> None:
    entries = _radiance_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    model = payload["models"]["qwen3-8-27b-mxfp4"]
    assert "env" not in model


def test_rad_entry_payload_hides_the_sidecar(tmp_path: Path) -> None:
    entries = _radiance_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    model = payload["models"]["qwen3-8-27b-mxfp4"]
    assert not [key for key in model if key.startswith("_radiance")]


def test_write_config_writes_the_radiance_file_it_mounts(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    entries = _radiance_entries(tmp_path)

    assert write_config(out, entries, root="/tmp", generated_at="x") is True

    sidecar = tmp_path / "radiance" / "qwen3-8-27b-mxfp4.yaml"
    assert sidecar.is_file()
    document = yaml.safe_load(sidecar.read_text())
    assert list(document["models"]) == ["qwen3-8-27b-mxfp4"]
    assert document["models"]["qwen3-8-27b-mxfp4"]["kv-cache-dtype"] == "i8"
    assert f"-v {sidecar}:/etc/radiance/radiance.yaml:ro" in out.read_text()


def test_write_config_reports_a_change_when_only_the_radiance_file_changed(
    tmp_path: Path,
) -> None:
    out = tmp_path / "config.yaml"
    entries = _radiance_entries(tmp_path)
    write_config(out, entries, root="/tmp", generated_at="x")

    changed = [(entry_id, dict(data)) for entry_id, data in entries]
    sidecar = tmp_path / "radiance" / "qwen3-8-27b-mxfp4.yaml"
    sidecars = [dict(item) for item in changed[0][1][SIDECAR_KEY]]
    sidecars[0]["content"] = sidecar.read_text() + "\n# changed\n"
    changed[0][1][SIDECAR_KEY] = sidecars

    assert write_config(out, changed, root="/tmp", generated_at="x") is True
    assert sidecar.read_text().endswith("# changed\n")


def test_rad_entry_hash_moves_when_the_knobs_change(tmp_path: Path) -> None:
    entries = _radiance_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    first = payload["models"]["qwen3-8-27b-mxfp4"]["radiance_config_hash"]

    options = BuildOptions(
        repo_root=tmp_path,
        engine_knobs={"radiance": {"max_model_len": 65536}},
        engine_extra={
            "radiance": {
                "image_ref": "stilldeadcode/radiance:latest",
                "config_dir": tmp_path / "radiance",
            }
        },
    )
    recipes = Recipes(
        default=Recipe(name="default"),
        matchable=[Recipe(name="radiance-qwen3-8-27b-mxfp4", match="qwen3.8-27b-mxfp4")],
    )
    payload = emit_payload(
        build_config(_radiance_catalog(), recipes, options=options),
        root="/tmp",
        generated_at="x",
    )
    second = payload["models"]["qwen3-8-27b-mxfp4"]["radiance_config_hash"]

    assert first
    assert second
    assert first != second


def test_emitted_global_health_check_timeout_follows_the_option() -> None:
    payload = emit_payload(
        [],
        root="/tmp",
        generated_at="x",
        health_check_timeout_s=777,
    )
    assert payload["healthCheckTimeout"] == 777


def test_llama_server_entry_payload_is_unchanged(tmp_path: Path) -> None:
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                name="org/test",
                source="huggingface",
                pieces=[
                    ModelPiece(
                        role="main",
                        filename="test.gguf",
                        path=Path("/tmp/vault/test.gguf"),
                        bytes=1,
                    )
                ],
                total_bytes=1,
                directory="/tmp/vault/test",
                notes=[],
                extra={},
            )
        ],
    )
    entries = build_config(
        catalog,
        Recipes(default=Recipe(name="default"), matchable=[]),
        options=BuildOptions(repo_root=tmp_path),
    )
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    model = payload["models"]["test"]
    assert model["proxy"] == "http://127.0.0.1:${PORT}"
    assert model["ttl"] == 0
    assert "cmdStop" not in model
    assert "checkEndpoint" not in model
    assert "unloadTimeout" not in model
    assert "env" not in model


def _emit_one(tmp_path: Path, *, reasoning_effort: list[str] | None) -> str:
    """Emit one llama-server entry with/without a recorded vocabulary."""
    catalog = Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                name="org/test",
                source="huggingface",
                pieces=[
                    ModelPiece(
                        role="main",
                        filename="test.gguf",
                        path=Path("/tmp/vault/test.gguf"),
                        bytes=1,
                    )
                ],
                total_bytes=1,
                directory="/tmp/vault/test",
                notes=[],
                extra={},
            )
        ],
    )
    recipe = Recipe(name="default", reasoning_effort=reasoning_effort)
    entries = build_config(
        catalog,
        Recipes(default=recipe, matchable=[]),
        options=BuildOptions(repo_root=tmp_path),
    )
    return yaml.safe_dump(emit_payload(entries, root="/tmp", generated_at="x"))


def test_config_yaml_identical_with_and_without_reasoning_effort(tmp_path: Path) -> None:
    """The reasoning_effort field is pi-export metadata only: the
    llama-swap config.yaml must be byte-identical whether or not a
    vocabulary is recorded."""
    assert _emit_one(tmp_path, reasoning_effort=None) == _emit_one(
        tmp_path, reasoning_effort=["none", "low", "high", "xhigh"]
    )


# ---------------------------------------------------------------------------
# The model links: a split family is loaded from a directory of links
# ---------------------------------------------------------------------------

SHARD_1 = "Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf"
SHARD_2 = "Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf"
ENTRY_ID = "qwen4-35b-a3b-ud-q4-k-m"


def _sharded_catalog() -> Catalog:
    return Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                name="unsloth/Qwen4-35B-A3B-GGUF",
                source="huggingface",
                pieces=[
                    ModelPiece(
                        role="main",
                        filename=f"UD-Q4_K_M/{SHARD_1}",
                        path=Path("/tmp/vault/blobs/e726deb2"),
                        bytes=1_000,
                    ),
                    ModelPiece(
                        role="main",
                        filename=f"UD-Q4_K_M/{SHARD_2}",
                        path=Path("/tmp/vault/blobs/419b9385"),
                        bytes=1_000,
                    ),
                ],
                total_bytes=2_000,
                directory="/tmp/vault/models--unsloth--Qwen4-35B-A3B-GGUF",
                notes=[],
                extra={},
            )
        ],
    )


def _sharded_entries(tmp_path: Path) -> list[tuple[str, dict]]:
    options = BuildOptions(
        repo_root=tmp_path,
        model_dir=tmp_path / "models",
        engine_options=(
            EngineOption(
                name="llama-server-cuda",
                engine_type="llama-server",
                key="cuda",
                backend="cuda",
                model_kinds=("gguf",),
                identity=EngineIdentity(deployment=Deployment.BINARY, ref="/opt/llama-server"),
            ),
        ),
    )
    return build_config(
        _sharded_catalog(),
        Recipes(default=Recipe(name="default"), matchable=[]),
        options=options,
    )


def test_a_split_family_is_one_entry(tmp_path: Path) -> None:
    entries = _sharded_entries(tmp_path)
    assert [entry_id for entry_id, _data in entries] == [ENTRY_ID]


def test_the_entry_loads_the_first_shard_of_the_link_directory(tmp_path: Path) -> None:
    entries = _sharded_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    cmd = payload["models"][ENTRY_ID]["cmd"]
    assert f"--model {tmp_path / 'models' / ENTRY_ID / SHARD_1}" in cmd


def test_the_payload_hides_the_links(tmp_path: Path) -> None:
    entries = _sharded_entries(tmp_path)
    payload = emit_payload(entries, root="/tmp", generated_at="x")
    assert LINKS_KEY not in payload["models"][ENTRY_ID]


def test_write_config_writes_the_model_links(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    entries = _sharded_entries(tmp_path)

    assert (
        write_config(out, entries, root="/tmp", generated_at="x", model_dir=tmp_path / "models")
        is True
    )

    link = tmp_path / "models" / ENTRY_ID / SHARD_1
    assert link.is_symlink()
    assert link.resolve() == Path("/tmp/vault/blobs/e726deb2")
    assert (tmp_path / "models" / ENTRY_ID / SHARD_2).is_symlink()


def test_write_config_leaves_a_correct_link_alone(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    entries = _sharded_entries(tmp_path)
    write_config(out, entries, root="/tmp", generated_at="x", model_dir=tmp_path / "models")
    link = tmp_path / "models" / ENTRY_ID / SHARD_1
    inode = link.lstat().st_ino

    write_config(out, entries, root="/tmp", generated_at="x", model_dir=tmp_path / "models")

    assert link.lstat().st_ino == inode


def test_write_config_replaces_a_link_that_points_elsewhere(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    entries = _sharded_entries(tmp_path)
    link = tmp_path / "models" / ENTRY_ID / SHARD_1
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to("/tmp/vault/blobs/stale")

    write_config(out, entries, root="/tmp", generated_at="x", model_dir=tmp_path / "models")

    assert link.resolve() == Path("/tmp/vault/blobs/e726deb2")


def test_write_config_prunes_the_link_directories_of_models_that_are_gone(
    tmp_path: Path,
) -> None:
    out = tmp_path / "config.yaml"
    entries = _sharded_entries(tmp_path)
    stale = tmp_path / "models" / "gone"
    stale.mkdir(parents=True)

    write_config(out, entries, root="/tmp", generated_at="x", model_dir=tmp_path / "models")

    assert not stale.exists()
    assert (tmp_path / "models" / ENTRY_ID).is_dir()


def test_write_config_leaves_a_directory_that_is_not_a_link_directory(tmp_path: Path) -> None:
    """A directory with real files in it is the operator's own."""
    out = tmp_path / "config.yaml"
    entries = _sharded_entries(tmp_path)
    mine = tmp_path / "models" / "mine"
    mine.mkdir(parents=True)
    (mine / "model.gguf").write_text("weights")

    with pytest.warns(UserWarning):
        write_config(out, entries, root="/tmp", generated_at="x", model_dir=tmp_path / "models")

    assert (mine / "model.gguf").is_file()
    assert (tmp_path / "models" / ENTRY_ID).is_dir()
