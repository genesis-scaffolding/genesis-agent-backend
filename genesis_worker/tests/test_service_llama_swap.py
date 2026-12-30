"""Tests for the LlamaSwapService surface: paths, stores, config generation.

Lifecycle behavior is exercised in :mod:`test_lifecycle` against a fake shim.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
import yaml

from genesis_worker import GenesisWorker
from genesis_worker.contracts.host import Hardware, HostInfo
from genesis_worker.services.llama_swap import LlamaSwapService
from genesis_worker.services.llama_swap.engines.base import Deployment, EngineOption
from genesis_worker.services.llama_swap.engines.llama_server import LlamaServerEngine
from genesis_worker.services.llama_swap.engines.radiance import RadianceEngine
from genesis_worker.services.llama_swap.generate_config import (
    is_config_stale,
    read_generated_at,
)
from genesis_worker.services.llama_swap.recipes import BUNDLED_RECIPES_PATH
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.installables import DockerImageRecord


@pytest.fixture(autouse=True)
def _stub_radiance_group_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "genesis_worker.services.llama_swap.engines.radiance.resolve_group_gids",
        lambda names: (),
    )


# ---------------------------------------------------------------------------
# Paths the service owns
# ---------------------------------------------------------------------------


def test_config_path_defaults_under_the_service_data_dir(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.config_path == tmp_path / "data" / "config.yaml"


def test_config_path_option_wins(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.yaml"
    svc = LlamaSwapService(service_ctx(tmp_path, options={"config_path": explicit}))
    assert svc.config_path == explicit


def test_overrides_live_next_to_config(tmp_path: Path) -> None:
    cfg = tmp_path / "nested" / "my-config.yaml"
    svc = LlamaSwapService(service_ctx(tmp_path, options={"config_path": cfg}))
    assert svc.overrides_path == cfg.parent / "overrides.yaml"


def test_recipe_sources_default_to_bundled_then_override(tmp_path: Path) -> None:
    """Bundled recipes always load first; the override defaults next to config (ADR-019)."""
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.recipe_sources == [
        ("bundled", BUNDLED_RECIPES_PATH),
        ("override", tmp_path / "data" / "recipes.yaml"),
    ]
    assert BUNDLED_RECIPES_PATH.is_file()
    assert svc.list_recipes().matchable


def test_recipes_path_option_wins(tmp_path: Path) -> None:
    custom = tmp_path / "override-recipes.yaml"
    custom.write_text("recipes:\n  default:\n    ctx_min: 1024\n")
    svc = LlamaSwapService(service_ctx(tmp_path, options={"recipes_path": custom}))
    assert svc.recipe_sources[1] == ("override", custom)
    assert svc.recipe_sources[0] == ("bundled", BUNDLED_RECIPES_PATH)
    assert svc.list_recipes().default is not None


def test_override_recipes_merge_over_bundled(tmp_path: Path) -> None:
    """A user override file adds recipes and wins name collisions (ADR-019)."""
    override = tmp_path / "data" / "recipes.yaml"
    override.parent.mkdir(parents=True)
    override.write_text(
        "recipes:\n"
        "  new-llm:\n"
        "    match: newllm\n"
        "    knobs:\n"
        "      ctx_min: 4096\n"
        "  default:\n"
        "    knobs:\n"
        "      ctx_min: 1024\n"
    )
    svc = LlamaSwapService(service_ctx(tmp_path))
    recipes = svc.list_recipes()
    by_name = {r.name: r for r in recipes.matchable}
    assert "new-llm" in by_name
    assert by_name["new-llm"].source == "override"
    assert by_name["new-llm"].knobs["ctx_min"] == 4096
    assert recipes.default is not None
    assert recipes.default.name == "default"
    assert recipes.default.source == "override"
    assert recipes.default.knobs["ctx_min"] == 1024


def test_missing_override_file_is_skipped(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    recipes = svc.list_recipes()
    assert all(r.source == "bundled" for r in recipes.matchable)


def test_reload_recipes_picks_up_edited_override(tmp_path: Path) -> None:
    override = tmp_path / "data" / "recipes.yaml"
    override.parent.mkdir(parents=True)
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert not any(r.name == "late-llm" for r in svc.list_recipes().matchable)
    override.write_text("recipes:\n  late-llm:\n    match: latellm\n")
    reloaded = svc.reload_recipes()
    assert any(r.name == "late-llm" for r in reloaded.matchable)


def test_malformed_override_recipes_raises_naming_file(tmp_path: Path) -> None:
    override = tmp_path / "data" / "recipes.yaml"
    override.parent.mkdir(parents=True)
    override.write_text("recipes: not a mapping\n  bad: [\n")
    svc = LlamaSwapService(service_ctx(tmp_path))
    with pytest.raises(RuntimeError, match=str(override)):
        svc.list_recipes()


def test_save_recipe_override_with_engine_tag_round_trips(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    name = "radiance-qwen3-8-27b-mxfp4"

    svc.save_recipe_override(name, {"engine": "radiance"})

    raw = yaml.safe_load(svc.recipe_overlay_path.read_text())
    assert raw["recipes"][name]["engine"] == "radiance"
    saved = svc.list_recipe_overrides()[name]
    assert saved.engine == "radiance"


# ---------------------------------------------------------------------------
# config.yaml timestamps
# ---------------------------------------------------------------------------


def test_read_generated_at_returns_field(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("generated_at: '2026-08-10T00:00:00+00:00'\nmodels: {}\n")
    assert read_generated_at(cfg) == "2026-08-10T00:00:00+00:00"


def test_read_generated_at_recognizes_legacy_comment_header(tmp_path: Path) -> None:
    """``bin/build-config.py`` writes the timestamp as a comment, not a field."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "# llama-swap config generated 2026-08-10T00:00:00+00:00\n"
        "healthCheckTimeout: 60\n"
        "models: {}\n"
    )
    assert read_generated_at(cfg) == "2026-08-10T00:00:00+00:00"


def test_read_generated_at_prefers_yaml_field_over_comment(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "# llama-swap config generated 2026-08-10T00:00:00+00:00\n"
        "generated_at: '2026-08-11T00:00:00+00:00'\n"
        "models: {}\n"
    )
    assert read_generated_at(cfg) == "2026-08-11T00:00:00+00:00"


def test_read_generated_at_returns_none_when_field_missing(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("healthCheckTimeout: 60\nmodels: {}\n")
    assert read_generated_at(cfg) is None


def test_read_generated_at_returns_none_when_missing_file(tmp_path: Path) -> None:
    assert read_generated_at(tmp_path / "absent.yaml") is None


def test_read_generated_at_returns_none_when_malformed(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(": not valid yaml :: :::\n")
    assert read_generated_at(cfg) is None


def test_is_config_stale_when_timestamp_differs(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("generated_at: 2026-08-10T00:00:00+00:00\nmodels: {}\n")
    assert is_config_stale(cfg, catalog_generated_at="2026-08-10T00:00:01+00:00") is True


def test_is_config_stale_false_when_timestamp_matches(tmp_path: Path) -> None:
    ts = "2026-08-10T00:00:00+00:00"
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"generated_at: '{ts}'\nmodels: {{}}\n")
    assert is_config_stale(cfg, catalog_generated_at=ts) is False


def test_is_config_stale_true_when_field_missing(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("models: {}\n")
    assert is_config_stale(cfg, catalog_generated_at="2026-08-10T00:00:00+00:00") is True


# ---------------------------------------------------------------------------
# regenerate_config
# ---------------------------------------------------------------------------


def test_regenerate_config_writes_generated_at_and_no_longer_stale(tmp_path: Path) -> None:
    """The service owns its paths and stores; the caller supplies only the catalog."""
    recipes = tmp_path / "recipes.yaml"
    recipes.write_text("recipes:\n  default:\n    match:\n    ctx_min: 1024\n")

    worker = GenesisWorker(Settings(paths=PathsSettings(vault_path=tmp_path)))
    catalog = worker.rescan_catalog()

    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={"recipes_path": recipes, "llama_server_variant": "cuda"},
        )
    )
    _install_variant(svc, "llama-server-cuda")
    assert svc.regenerate_config(catalog) is True

    assert svc.config_path.is_file()
    embedded = read_generated_at(svc.config_path)
    assert embedded is not None
    assert embedded == catalog.generated_at
    assert svc.last_generated_at() == embedded
    assert is_config_stale(svc.config_path, catalog_generated_at=embedded) is False
    assert yaml.safe_load(svc.config_path.read_text())["healthCheckTimeout"] == 600


def test_regenerate_config_is_a_no_op_when_nothing_changed(tmp_path: Path) -> None:
    recipes = tmp_path / "recipes.yaml"
    recipes.write_text("recipes:\n  default:\n    match:\n    ctx_min: 1024\n")
    worker = GenesisWorker(Settings(paths=PathsSettings(vault_path=tmp_path)))
    catalog = worker.rescan_catalog()

    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={"recipes_path": recipes, "llama_server_variant": "cuda"},
        )
    )
    _install_variant(svc, "llama-server-cuda")
    assert svc.regenerate_config(catalog) is True
    assert svc.regenerate_config(catalog) is False


def test_last_generated_at_returns_none_when_config_absent(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.last_generated_at() is None


def test_facade_regenerates_service_config(tmp_path: Path) -> None:
    """The framework drives generation through the contract, not the concrete class."""
    worker = GenesisWorker(
        Settings(
            paths=PathsSettings(vault_path=tmp_path, data_dir=tmp_path / "data"),
            services={
                "llama_swap": {
                    "recipes_path": BUNDLED_RECIPES_PATH,
                    "llama_server_variant": "cuda",
                }
            },
        )
    )
    svc = cast(LlamaSwapService, worker.service("llama_swap"))
    _install_variant(svc, "llama-server-cuda")
    assert worker.regenerate_service_config("llama_swap") is True
    assert (tmp_path / "data" / "llama-swap" / "config.yaml").is_file()


# ---------------------------------------------------------------------------
# tail_log
# ---------------------------------------------------------------------------


def test_tail_log_returns_empty_when_file_missing(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.tail_log() == ""


def test_tail_log_returns_full_content_when_smaller_than_limit(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    log = tmp_path / "log" / "llama-swap.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("hello\nworld\n")
    assert svc.tail_log(1024) == "hello\nworld\n"


def test_tail_log_returns_only_last_n_bytes(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    log = tmp_path / "log" / "llama-swap.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    # 200 bytes of content; ask for 50.
    log.write_bytes(b"x" * 100 + b"y" * 100)
    tail = svc.tail_log(50)
    assert len(tail) == 50
    assert tail == "y" * 50


def test_tail_log_replaces_invalid_utf8(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    log = tmp_path / "log" / "llama-swap.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"ok \xff garbage\n")
    # No exception, replacement char somewhere in the output.
    tail = svc.tail_log()
    assert "ok " in tail
    assert "garbage" in tail


# ---------------------------------------------------------------------------
# evaluate_model_config / list_overrides / save_overrides_for_entry
# ---------------------------------------------------------------------------


def test_evaluate_model_config_returns_empty_for_empty_catalog(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    _install_variant(svc, "llama-server-cuda")
    from genesis_worker.contracts.catalog import Catalog

    catalog = Catalog(
        root=str(tmp_path),
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[],
    )
    assert svc.evaluate_model_config(catalog) == {}


def test_list_overrides_returns_empty_when_store_missing(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.list_overrides() == {}


def test_save_overrides_for_entry_round_trips(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    svc.save_overrides_for_entry("foo", {"parallel": 5, "kv_cache": "q4_0"})
    assert svc.list_overrides() == {"foo": {"parallel": 5, "kv_cache": "q4_0"}}


def test_save_overrides_for_entry_clear_removes_only_that_entry(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    svc.save_overrides_for_entry("foo", {"parallel": 5})
    svc.save_overrides_for_entry("bar", {"kv_cache": "q4_0"})
    svc.save_overrides_for_entry("foo", {})
    assert svc.list_overrides() == {"bar": {"kv_cache": "q4_0"}}


# ---------------------------------------------------------------------------
# installs() and install-driven lifecycle (ADR-012)
# ---------------------------------------------------------------------------


def test_capabilities_reports_can_install(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.capabilities().can_install is True


def test_installs_returns_five_installables(tmp_path: Path) -> None:
    """Service exposes llama-swap, three llama-server variants, and radiance."""
    svc = LlamaSwapService(service_ctx(tmp_path))
    names = [i.name for i in svc.installs()]
    assert names == [
        "llama-swap",
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
    ]


def test_is_available_false_when_no_install(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.is_available() is False


def test_primary_installable_returns_llama_swap_install(tmp_path: Path) -> None:
    """The dashboard's install button drives the llama-swap binary, not a llama-server variant."""
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(service_ctx(tmp_path))
    primary = svc.primary_installable()
    assert isinstance(primary, GithubReleaseInstall)
    assert primary.name == "llama-swap"


def test_primary_installable_is_set_even_when_not_installed(tmp_path: Path) -> None:
    """The dashboard install button is gated by ``is_available()``, not by the installable existing."""
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert svc.is_available() is False
    assert svc.primary_installable() is not None


def test_is_available_true_when_llama_swap_installed(tmp_path: Path) -> None:
    """A laid-down v0.4.5 install with a real binary at the expected path."""
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(service_ctx(tmp_path))
    installable = svc.installs()[0]
    assert isinstance(installable, GithubReleaseInstall)
    version = "v0.4.5"
    install_root = installable._layout.installs_root / version  # noqa: SLF001 — testing internal layout
    install_root.mkdir(parents=True)
    binary = install_root / "llama-swap"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    installable._layout.set_current_symlink(version)  # noqa: SLF001
    assert svc.is_available() is True


def test_start_rejects_when_no_install(tmp_path: Path) -> None:
    """Without a binary, start() returns ok=False before any tmux activity."""
    svc = LlamaSwapService(service_ctx(tmp_path))
    result = svc.start()
    assert result.ok is False
    assert "not installed" in result.message


def test_llama_server_cuda_binary_path_resolves_nested_layout(tmp_path: Path) -> None:
    """ai-dock's tarball extracts to ``cuda-12.8/llama-server`` — glob finds it.

    The seed record is the official image now; an operator's override
    keeps the host binary, and the layout still resolves.
    """
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "installables": [
                    _release_record(
                        "llama-server-cuda",
                        "genesis-scaffolding/llama.cpp-cuda",
                        "llama.cpp-*-cuda-*-amd64.tar.gz",
                    )
                ]
            },
        )
    )
    installable = next(i for i in svc.installs() if i.name == "llama-server-cuda")
    assert isinstance(installable, GithubReleaseInstall)
    assert installable.record.binary_name == "llama-server"
    assert installable.name == "llama-server-cuda"

    version = "b10375"
    install_root = installable._layout.installs_root / version  # noqa: SLF001
    nested = install_root / "cuda-12.8"
    (nested / "bin").mkdir(parents=True)
    binary = nested / "llama-server"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    installable._layout.set_current_symlink(version)  # noqa: SLF001

    assert installable.binary_path() == binary


# ---------------------------------------------------------------------------
# Variant resolution: the Heart of spec-007
# ---------------------------------------------------------------------------


def _install_variant(svc: LlamaSwapService, name: str, version: str | None = None) -> str:
    """Record the named variant as installed; return the artefact ref.

    The framework-managed llama-server records are container images
    now, so "installed" means the image was pulled and its tag
    recorded.
    """
    for installable in svc.installs():
        if installable.name == name:
            record = next(
                item
                for item in svc.installable_records()
                if item.name == name and isinstance(item, DockerImageRecord)
            )
            tag = version or record.default_tag
            selection = installable._selection_path  # type: ignore[attr-defined]  # noqa: SLF001
            selection.parent.mkdir(parents=True, exist_ok=True)
            selection.write_text(tag)
            return f"{record.image}:{tag}"
    raise KeyError(name)


def _release_record(name: str, repo: str, asset_pattern: str) -> dict:
    """A user record that keeps the host binary: an override of a seed."""
    return {
        "kind": "github_release",
        "name": name,
        "engine": "llama-server",
        "repo": repo,
        "asset_pattern": asset_pattern,
        "binary_name": "llama-server",
    }


def _variant_for_name(svc: LlamaSwapService, name: str):
    """Return the installable instance for the named variant."""
    for installable in svc.installs():
        if installable.name == name:
            return installable
    raise KeyError(name)


def test_variant_resolution_explicit_installed(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    ref = _install_variant(svc, "llama-server-cuda")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref
    assert artefact.deployment == Deployment.CONTAINER


def test_variant_resolution_explicit_missing_returns_none(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    # No image pulled.
    assert svc._default_llama_server_artefact() is None  # noqa: SLF001


def test_variant_resolution_default_is_auto() -> None:
    """The default value of ``LlamaSwapOptions.llama_server_variant`` is ``"auto"``."""
    from genesis_worker.services.llama_swap.options import LlamaSwapOptions

    assert LlamaSwapOptions().llama_server_variant == "auto"


def test_variant_resolution_unset_returns_none(tmp_path: Path) -> None:
    """Explicit ``None`` → cascade falls back to legacy fallback."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    assert svc._default_llama_server_artefact() is None  # noqa: SLF001


def test_variant_resolution_auto_picks_cuda_when_nvidia(tmp_path: Path) -> None:
    svc = LlamaSwapService(_auto_ctx(tmp_path, vendor="nvidia"))
    ref = _install_variant(svc, "llama-server-cuda")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_variant_resolution_auto_picks_vulkan_when_amd(tmp_path: Path) -> None:
    """AMD device detected → smart pick returns AMD 0 → the vulkan image."""
    svc = LlamaSwapService(_auto_ctx(tmp_path, vendor="amd"))
    ref = _install_variant(svc, "llama-server-vulkan")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_variant_resolution_auto_falls_back_to_cpu(tmp_path: Path) -> None:
    """No devices detected → smart pick is CpuDevice → the cpu image."""
    svc = LlamaSwapService(_auto_ctx(tmp_path, vendor=None))
    ref = _install_variant(svc, "llama-server-cpu")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_variant_resolution_auto_fails_loud_when_required_binary_missing(
    tmp_path: Path,
) -> None:
    """Smart pick demands an image that isn't pulled → fail loud."""
    svc = LlamaSwapService(_auto_ctx(tmp_path, vendor=None))
    with pytest.raises(RuntimeError, match="requires llama-server-cpu"):
        svc._default_llama_server_artefact()  # noqa: SLF001


def _auto_ctx(tmp_path: Path, *, vendor: str | None):
    """ServiceContext with hardware + devices pre-set for variant-auto tests.

    ``vendor`` controls what device (if any) populates ``Hardware.devices``:
    ``"nvidia"`` → nvidia card, ``"amd"`` → amd card, ``None`` → empty.
    The smart pick then routes to the matching llama-server variant.
    """
    from dataclasses import replace

    from genesis_worker.contracts.host import GpuDevice

    if vendor == "nvidia":
        devices = (GpuDevice(vendor="nvidia", index=0, label="Test NVIDIA"),)
        nvidia = True
    elif vendor == "amd":
        devices = (GpuDevice(vendor="amd", index=0, label="Test AMD"),)
        nvidia = False
    else:
        devices = ()
        nvidia = False
    hw = Hardware(
        nvidia=nvidia,
        nvidia_count=len(devices) if nvidia else 0,
        devices=devices,
    )
    return service_ctx(
        tmp_path,
        options={"llama_server_variant": "auto"},
        host_info=replace(HostInfo.empty(), hardware=hw),
    )


def test_is_ready_to_serve_true_with_variant_installed(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    _install_variant(svc, "llama-server-cuda")
    assert svc.is_ready_to_serve() is True


def test_is_ready_to_serve_false_when_variant_missing_and_legacy_missing(tmp_path: Path) -> None:
    """Variant set, no install, no legacy path → not ready."""
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={"llama_server_variant": "cuda", "default_binary_rel": "/nonexistent/path"},
        )
    )
    assert svc.is_ready_to_serve() is False


def test_is_ready_to_serve_true_with_legacy_path_exists(tmp_path: Path) -> None:
    """Variant unset, legacy path exists → ready (legacy fallback works)."""
    legacy = tmp_path / "legacy-server"
    legacy.write_text("#!/bin/sh\nexit 0\n")
    legacy.chmod(0o755)
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={"llama_server_variant": None, "default_binary_rel": str(legacy)},
        )
    )
    assert svc.is_ready_to_serve() is True


def test_the_readiness_is_asked_per_kind(tmp_path: Path) -> None:
    """A kind no engine serves is not ready; the kind that is, is."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    _install_variant(svc, "llama-server-cuda")

    assert svc.is_ready_to_serve(["gguf"]) is True

    _disable_radiance(svc)

    assert svc.is_ready_to_serve(["rad"]) is False


def test_the_readiness_covers_the_kinds_the_node_is_configured_for(tmp_path: Path) -> None:
    """A kind the operator chose an engine for is part of the answer."""
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "llama_server_variant": "cuda",
                "service_engine_keys": {"rad": "radiance"},
            },
        )
    )
    _install_variant(svc, "llama-server-cuda")

    assert svc.is_ready_to_serve() is True

    _disable_radiance(svc)

    assert svc.is_ready_to_serve() is False


def _disable_radiance(svc: LlamaSwapService) -> None:
    """Turn the radiance engine off: no engine serves the rad kind any more."""
    svc.set_installable_records(
        [
            DockerImageRecord(
                name="radiance",
                label="Radiance engine (container)",
                enabled=False,
                engine="radiance",
                variant="radiance",
                backend="rocm",
                image="stilldeadcode/radiance",
            )
        ]
    )


def test_set_llama_server_variant_persists_in_service_options(tmp_path: Path) -> None:
    """Setting via the API updates the read-back property."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    assert svc.llama_server_variant is None
    svc.set_llama_server_variant("cuda")
    assert svc.llama_server_variant == "cuda"
    svc.set_llama_server_variant(None)
    assert svc.llama_server_variant is None


def test_set_llama_server_variant_rejects_unknown(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    with pytest.raises(ValueError, match="unknown variant"):
        svc.set_llama_server_variant("metaverse")


# ---------------------------------------------------------------------------
# default_device: per-machine compute device pin
# ---------------------------------------------------------------------------


def _devices_ctx(tmp_path: Path, *, devices):
    """ServiceContext with host_info.hardware.devices pre-populated."""
    from dataclasses import replace

    from genesis_worker.contracts.host import GpuDevice

    nvidia_devices = [d for d in devices if isinstance(d, GpuDevice) and d.vendor == "nvidia"]
    amd_devices = [d for d in devices if isinstance(d, GpuDevice) and d.vendor == "amd"]
    intel_devices = [d for d in devices if isinstance(d, GpuDevice) and d.vendor == "intel"]
    hw = Hardware(
        nvidia=bool(nvidia_devices),
        nvidia_count=len(nvidia_devices),
        amd=bool(amd_devices),
        amd_count=len(amd_devices),
        intel_igpu=bool(intel_devices),
        intel_count=len(intel_devices),
        devices=tuple(devices),
    )
    return service_ctx(
        tmp_path,
        options={"llama_server_variant": "auto"},
        host_info=replace(HostInfo.empty(), hardware=hw),
    )


def test_default_device_none_uses_smart_pick(tmp_path: Path) -> None:
    """default_device=None → smart auto-pick (NVIDIA 0) → the cuda image forced."""
    from genesis_worker.contracts.host import GpuDevice

    nvidia = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(nvidia,)))
    ref = _install_variant(svc, "llama-server-cuda")
    # The smart pick (NVIDIA 0) drives the variant selection.
    assert svc.effective_default_device == nvidia
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_default_device_nvidia_forces_cuda(tmp_path: Path) -> None:
    from genesis_worker.contracts.host import GpuDevice

    nvidia = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(nvidia,)))
    svc.set_default_device(nvidia)
    ref = _install_variant(svc, "llama-server-cuda")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_default_device_intel_forces_vulkan(tmp_path: Path) -> None:
    from genesis_worker.contracts.host import GpuDevice

    intel = GpuDevice(vendor="intel", index=0, label="Vulkan device 0")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(intel,)))
    svc.set_default_device(intel)
    ref = _install_variant(svc, "llama-server-vulkan")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_default_device_amd_forces_vulkan(tmp_path: Path) -> None:
    from genesis_worker.contracts.host import GpuDevice

    amd = GpuDevice(vendor="amd", index=0, label="Vulkan device 0")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(amd,)))
    svc.set_default_device(amd)
    ref = _install_variant(svc, "llama-server-vulkan")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref


def test_default_device_fails_loud_when_binary_missing(tmp_path: Path) -> None:
    """ADR-039 Q3: silent fallback would mask misconfiguration."""
    from genesis_worker.contracts.host import GpuDevice

    nvidia = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(nvidia,)))
    svc.set_default_device(nvidia)
    # Only the cpu image is pulled — cuda is required by default_device=nvidia.
    _install_variant(svc, "llama-server-cpu")
    with pytest.raises(RuntimeError, match="requires llama-server-cuda"):
        svc._default_llama_server_artefact()  # noqa: SLF001


def test_default_device_cpu_is_explicit_fallback(tmp_path: Path) -> None:
    """No GPUs detected → smart pick returns CpuDevice → llama-server-cpu chosen."""
    from genesis_worker.contracts.host import CpuDevice
    from genesis_worker.services.llama_swap.service import smart_default_compute_device

    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=()))
    assert isinstance(svc.effective_default_device, CpuDevice)
    ref = _install_variant(svc, "llama-server-cpu")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == ref
    # Smart pick is the CpuDevice singleton.
    assert smart_default_compute_device(()) == CpuDevice()


def test_set_default_device_rejects_stale_gpu(tmp_path: Path) -> None:
    """A GpuDevice not in host_info.hardware.devices is rejected up front."""
    from genesis_worker.contracts.host import GpuDevice

    real = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    stale = GpuDevice(vendor="nvidia", index=1, label="ghost")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(real,)))
    with pytest.raises(ValueError, match="not in host_info.hardware.devices"):
        svc.set_default_device(stale)


def test_set_default_device_accepts_cpu(tmp_path: Path) -> None:
    """CpuDevice always passes the freshness check (CPU is always available)."""
    from genesis_worker.contracts.host import CpuDevice

    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=()))
    svc.set_default_device(CpuDevice())
    assert isinstance(svc.default_device, CpuDevice)


def test_set_default_device_round_trips(tmp_path: Path) -> None:
    from genesis_worker.contracts.host import GpuDevice

    real = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(real,)))
    assert svc.default_device is None
    svc.set_default_device(real)
    assert svc.default_device == real
    svc.set_default_device(None)
    assert svc.default_device is None


def test_host_info_property_exposes_snapshot(tmp_path: Path) -> None:
    from dataclasses import replace

    from genesis_worker.contracts.host import GpuDevice

    nvidia = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    hw = Hardware(nvidia=True, nvidia_count=1, devices=(nvidia,))
    info = replace(HostInfo.empty(), hardware=hw)
    svc = LlamaSwapService(service_ctx(tmp_path, host_info=info))
    assert svc.host_info is info
    assert svc.host_info.hardware.devices == (nvidia,)


# ---------------------------------------------------------------------------
# smart_default_compute_device + effective_default_device (deterministic framework pick)
# ---------------------------------------------------------------------------


def test_smart_default_picks_nvidia_zero() -> None:
    """NVIDIA present → index 0 wins, regardless of other vendor order."""
    from genesis_worker.contracts.host import GpuDevice
    from genesis_worker.services.llama_swap.service import smart_default_compute_device

    intel = GpuDevice(vendor="intel", index=0, label="iGPU")
    nvidia = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    nvidia2 = GpuDevice(vendor="nvidia", index=1, label="A4000")
    assert smart_default_compute_device((intel, nvidia, nvidia2)) == nvidia


def test_smart_default_picks_amd_zero_when_no_nvidia() -> None:
    from genesis_worker.contracts.host import GpuDevice
    from genesis_worker.services.llama_swap.service import smart_default_compute_device

    amd = GpuDevice(vendor="amd", index=0, label="Radeon")
    amd2 = GpuDevice(vendor="amd", index=1, label="Radeon 2")
    intel = GpuDevice(vendor="intel", index=0, label="iGPU")
    assert smart_default_compute_device((intel, amd, amd2)) == amd


def test_smart_default_picks_intel_zero_when_only_intel() -> None:
    from genesis_worker.contracts.host import GpuDevice
    from genesis_worker.services.llama_swap.service import smart_default_compute_device

    intel = GpuDevice(vendor="intel", index=0, label="iGPU")
    intel2 = GpuDevice(vendor="intel", index=1, label="iGPU 2")
    assert smart_default_compute_device((intel, intel2)) == intel


def test_smart_default_returns_cpu_when_no_devices() -> None:
    """No GPUs → CpuDevice fallback (not None)."""
    from genesis_worker.contracts.host import CpuDevice
    from genesis_worker.services.llama_swap.service import smart_default_compute_device

    assert smart_default_compute_device(()) == CpuDevice()


def test_effective_default_device_returns_persisted_when_set(tmp_path: Path) -> None:
    """Persisted default_device wins over the smart pick."""
    from genesis_worker.contracts.host import GpuDevice

    nvidia0 = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    nvidia1 = GpuDevice(vendor="nvidia", index=1, label="A4000")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(nvidia0, nvidia1)))
    svc.set_default_device(nvidia1)
    assert svc.effective_default_device == nvidia1
    assert svc.default_device == nvidia1  # raw persisted value still available


def test_effective_default_device_falls_back_to_smart_pick(tmp_path: Path) -> None:
    """Persisted default_device=None → smart pick from host snapshot."""
    from genesis_worker.contracts.host import GpuDevice

    intel = GpuDevice(vendor="intel", index=0, label="iGPU")
    nvidia = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(intel, nvidia)))
    assert svc.default_device is None
    assert svc.effective_default_device == nvidia  # NVIDIA wins over Intel


def test_effective_default_device_returns_cpu_when_no_devices(tmp_path: Path) -> None:
    """Host with zero GPUs → CpuDevice, never None."""
    from genesis_worker.contracts.host import CpuDevice

    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=()))
    assert isinstance(svc.effective_default_device, CpuDevice)


def test_smart_default_drives_variant_when_no_persisted_device(tmp_path: Path) -> None:
    """No explicit default_device but AMD in host snapshot → the vulkan image is chosen."""
    from genesis_worker.contracts.host import GpuDevice

    amd = GpuDevice(vendor="amd", index=0, label="Radeon")
    svc = LlamaSwapService(_devices_ctx(tmp_path, devices=(amd,)))
    assert svc.default_device is None
    # Smart pick (AMD 0) forces variant=vulkan; the cpu image is also
    # installed but vulkan wins because it matches the smart-picked vendor.
    vulkan = _install_variant(svc, "llama-server-vulkan")
    _install_variant(svc, "llama-server-cpu")
    artefact = svc._default_llama_server_artefact()  # noqa: SLF001
    assert artefact is not None
    assert artefact.ref == vulkan


def test_evaluate_model_config_uses_the_framework_engine_for_qwen_recipe(
    tmp_path: Path, monkeypatch
) -> None:
    """A qwen3.6 entry evaluates to the framework-managed engine, not the legacy path."""
    from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece

    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    ref = _install_variant(svc, "llama-server-cuda")

    catalog = Catalog(
        root=str(tmp_path),
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                source="huggingface",
                name="org/qwen3.6-gguf",
                total_bytes=1_000_000_000,
                directory=str(tmp_path / "org" / "qwen3.6-gguf"),
                pieces=[
                    ModelPiece(
                        path=tmp_path / "qwen3-6-gguf.gguf",
                        filename="qwen3-6-gguf.gguf",
                        bytes=1_000_000_000,
                        role="main",
                    )
                ],
                notes=[],
                extra={},
            )
        ],
    )
    configs = svc.evaluate_model_config(catalog)
    # Entry ID from piece filename: "qwen3-6-gguf.gguf" → "qwen3-6-gguf"
    # qwen3.6 has multiple recipes (thinking + instruct), so the entry ID gets a suffix.
    assert "qwen3-6-gguf-thinking" in configs
    config = configs["qwen3-6-gguf-thinking"]
    # The container deployment: no binary knob, a docker run of the image.
    assert "binary" not in config.knobs
    assert config.cmd.startswith("docker run --init --rm")
    assert ref in config.cmd


def test_evaluate_model_config_falls_back_to_legacy_when_no_variant(
    tmp_path: Path,
) -> None:
    """No variant installed, no variant setting → legacy path is used."""
    from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece

    legacy = tmp_path / "legacy-server"
    legacy.write_text("#!/bin/sh\nexit 0\n")
    legacy.chmod(0o755)

    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={"llama_server_variant": None, "default_binary_rel": str(legacy)},
        )
    )

    catalog = Catalog(
        root=str(tmp_path),
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                source="huggingface",
                name="org/qwen3.6-gguf",
                total_bytes=1_000_000_000,
                directory=str(tmp_path / "org" / "qwen3.6-gguf"),
                pieces=[
                    ModelPiece(
                        path=tmp_path / "qwen3-6-gguf.gguf",
                        filename="qwen3-6-gguf.gguf",
                        bytes=1_000_000_000,
                        role="main",
                    )
                ],
                notes=[],
                extra={},
            )
        ],
    )
    configs = svc.evaluate_model_config(catalog)
    # Entry ID from piece filename; fallback to legacy binary
    assert "qwen3-6-gguf-thinking" in configs
    assert configs["qwen3-6-gguf-thinking"].knobs["binary"] == str(legacy)


def test_installs_returns_five_entries_duplicate(tmp_path: Path) -> None:
    """Sanity check: variant ordering on each construction."""
    svc = LlamaSwapService(service_ctx(tmp_path))
    names = [i.name for i in svc.installs()]
    assert set(names) == {
        "llama-swap",
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
    }


def test_upstream_llama_cpu_tag_pattern_matches_real_naming() -> None:
    """The cpu image offers the floating ``server`` tag and the pinned builds."""
    from genesis_worker.services.llama_swap.installables import load_seed_records
    from genesis_worker.utils.installables import DockerImageRecord

    record = next(
        item
        for item in load_seed_records()
        if isinstance(item, DockerImageRecord) and item.name == "llama-server-cpu"
    )
    assert record.default_tag == "server"
    assert record.tag_pattern == "server,server-b[0-9]*"


def test_upstream_llama_vulkan_tag_pattern_matches_real_naming() -> None:
    """The vulkan image offers the ``server-vulkan`` family."""
    from genesis_worker.services.llama_swap.installables import load_seed_records
    from genesis_worker.utils.installables import DockerImageRecord

    record = next(
        item
        for item in load_seed_records()
        if isinstance(item, DockerImageRecord) and item.name == "llama-server-vulkan"
    )
    assert record.default_tag == "server-vulkan"
    assert record.tag_pattern == "server-vulkan*"


def test_llama_server_cpu_binary_path_resolves_legacy_layout(tmp_path: Path) -> None:
    """Upstream tarballs usually put ``llama-server`` at archive root.

    The seed record is the official image now; an operator's override
    keeps the host binary, and the layout still resolves.
    """
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "installables": [
                    _release_record(
                        "llama-server-cpu",
                        "ggml-org/llama.cpp",
                        "llama-*-bin-ubuntu-x64.tar.gz",
                    )
                ]
            },
        )
    )
    installable = next(i for i in svc.installs() if i.name == "llama-server-cpu")
    assert isinstance(installable, GithubReleaseInstall)

    version = "b10375"
    install_root = installable._layout.installs_root / version  # noqa: SLF001
    install_root.mkdir(parents=True)
    binary = install_root / "llama-server"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    installable._layout.set_current_symlink(version)  # noqa: SLF001

    assert installable.binary_path() == binary


def test_llama_swap_binary_path_resolves_legacy_layout(tmp_path: Path) -> None:
    """mostlygeek/llama-swap's tarball puts the binary at the archive root."""
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(service_ctx(tmp_path))
    installable = svc.installs()[0]
    assert isinstance(installable, GithubReleaseInstall)
    assert installable.record.binary_name == "llama-swap"

    version = "v249"
    install_root = installable._layout.installs_root / version  # noqa: SLF001
    install_root.mkdir(parents=True)
    binary = install_root / "llama-swap"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    installable._layout.set_current_symlink(version)  # noqa: SLF001

    assert installable.binary_path() == binary


def test_uninstall_installable_refuses_while_running(tmp_path: Path, monkeypatch) -> None:
    """Uninstall while the service reports running raises RuntimeError."""
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(service_ctx(tmp_path))
    installable = svc.installs()[0]
    assert isinstance(installable, GithubReleaseInstall)
    version = "v0.4.5"
    install_root = installable._layout.installs_root / version  # noqa: SLF001
    install_root.mkdir(parents=True)
    (install_root / "llama-swap").write_text("#!/bin/sh\nexit 0\n")

    # Pretend the tmux session is running.
    monkeypatch.setattr(svc, "is_running", lambda: True)
    with pytest.raises(RuntimeError, match="while llama-swap is running"):
        svc.uninstall_installable(installable.name)
    # Install dir untouched because we refused.
    assert install_root.exists()


def test_uninstall_installable_succeeds_when_stopped(tmp_path: Path, monkeypatch) -> None:
    """Uninstall works when the service is not running."""
    from genesis_worker.utils.installables import GithubReleaseInstall

    svc = LlamaSwapService(service_ctx(tmp_path))
    installable = svc.installs()[0]
    assert isinstance(installable, GithubReleaseInstall)
    version = "v0.4.5"
    install_root = installable._layout.installs_root / version  # noqa: SLF001
    install_root.mkdir(parents=True)
    (install_root / "llama-swap").write_text("#!/bin/sh\nexit 0\n")
    installable._layout.set_current_symlink(version)  # noqa: SLF001

    monkeypatch.setattr(svc, "is_running", lambda: False)
    svc.uninstall_installable(installable.name)
    assert not install_root.exists()
    assert not installable._layout.current_symlink.exists()  # noqa: SLF001


def test_uninstall_installable_unknown_name_raises(tmp_path: Path, monkeypatch) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    monkeypatch.setattr(svc, "is_running", lambda: False)
    with pytest.raises(KeyError, match="unknown installable"):
        svc.uninstall_installable("not-a-real-binary")


# ---------------------------------------------------------------------------
# Radiance image + settings
# ---------------------------------------------------------------------------


def _radiance_record(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "kind": "docker_image",
        "name": "radiance",
        "label": "Radiance engine (container)",
        "image": "stilldeadcode/radiance",
        "default_tag": "latest",
    }
    values.update(overrides)
    return values


def test_radiance_image_ref_uses_the_installed_tag(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"installables": [_radiance_record()]}))
    installable = next(item for item in svc.installs() if item.name == "radiance")
    selection = tmp_path / "state" / "radiance" / "current"
    selection.parent.mkdir(parents=True)
    selection.write_text("v1.2.3")
    assert svc.radiance_image_ref() == "stilldeadcode/radiance:v1.2.3"
    assert installable.installed_version() == "v1.2.3"


def test_radiance_image_ref_falls_back_to_the_default_tag(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"installables": [_radiance_record()]}))
    assert svc.radiance_image_ref() == "stilldeadcode/radiance:latest"


def test_radiance_image_ref_is_none_without_the_radiance_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    monkeypatch.setattr(svc, "installable_records", list)
    assert svc.radiance_image_ref() is None


def test_radiance_image_ref_is_none_when_the_record_is_disabled(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={"installables": [_radiance_record(enabled=False)]},
        )
    )
    assert svc.radiance_image_ref() is None


def test_build_options_carries_the_radiance_deployment(
    tmp_path: Path,
) -> None:
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "llama_server_variant": None,
                "installables": [_radiance_record()],
                "radiance": {"gpu_index": 1, "tp": 2},
            },
        )
    )
    options = svc._build_options()  # noqa: SLF001
    deployment = options.engine_extra["radiance"]
    assert deployment["image_ref"] == "stilldeadcode/radiance:latest"
    assert deployment["config_dir"] == svc.config_path.parent / "radiance"
    # The legacy slice is folded into the engine's knob slice.
    assert options.engine_knobs["radiance"]["gpu_index"] == 1
    assert options.engine_knobs["radiance"]["tp"] == 2


def test_build_options_carries_the_radiance_extra_config(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "llama_server_variant": None,
                "installables": [_radiance_record()],
                "radiance": {"extra_config": {"prefix-cache-mib": 1024}},
            },
        )
    )
    options = svc._build_options()  # noqa: SLF001
    assert dict(options.engine_knobs["radiance"]["extra_config"]) == {"prefix-cache-mib": 1024}


def test_build_options_has_no_radiance_deployment_without_the_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    monkeypatch.setattr(svc, "installable_records", list)
    assert "radiance" not in svc._build_options().engine_extra  # noqa: SLF001


def test_bundled_radiance_recipe_matches_the_qwen38_mxfp4_model(tmp_path: Path) -> None:
    from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece

    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    catalog = Catalog(
        root=str(tmp_path),
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                source="huggingface",
                name="StillDeadcode/qwen3.8-27b-mxfp4",
                total_bytes=19_000_000_000,
                directory=str(tmp_path / "qwen3.8-27b-mxfp4"),
                pieces=[
                    ModelPiece(
                        path=tmp_path / "blob",
                        filename="qwen3.8-27b-mxfp4.rad",
                        bytes=19_000_000_000,
                        role="main",
                    )
                ],
                notes=[],
                extra={},
            )
        ],
    )
    configs = svc.evaluate_model_config(catalog)
    assert set(configs) == {"qwen3-8-27b-mxfp4"}
    config = configs["qwen3-8-27b-mxfp4"]
    assert config.matched_recipe == "radiance-qwen3-8-27b-mxfp4"
    assert config.engine_type == "radiance"
    assert config.knobs["tp"] == 1
    assert config.knobs["max_model_len"] == 32768
    assert config.knobs["max_num_seqs"] == 8
    assert config.knobs["kv_cache_dtype"] == "i8"
    assert config.knobs["gpu_headroom_mib"] == 96


# ---------------------------------------------------------------------------
# The service-level engine choice (per model kind)
# ---------------------------------------------------------------------------


def test_the_service_engine_choice_is_keyed_by_model_kind(tmp_path: Path) -> None:
    """``service_engine_keys`` names the selection key per model kind."""
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "llama_server_variant": "auto",
                "service_engine_keys": {"gguf": "cpu"},
            },
        )
    )
    assert svc._service_engine_keys() == {"gguf": "cpu"}  # noqa: SLF001


def test_the_legacy_variant_fills_the_gguf_kind(tmp_path: Path) -> None:
    """The pre-registry variant setting names the GGUF kind's choice."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    assert svc._service_engine_keys() == {"gguf": "cuda"}  # noqa: SLF001


def test_the_auto_variant_leaves_the_choice_to_the_cascade(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "auto"}))
    assert svc._service_engine_keys() == {}  # noqa: SLF001


def test_the_engine_choice_names_an_option_that_exists(tmp_path: Path) -> None:
    """A key that names no engine option fails loud before the regen."""
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "llama_server_variant": "auto",
                "service_engine_keys": {"gguf": "nope"},
            },
        )
    )
    with pytest.raises(RuntimeError, match="nope"):
        svc._require_known_engine_keys()  # noqa: SLF001


def test_the_install_hint_names_the_option_to_install(tmp_path: Path) -> None:
    """The host's engine option is named when nothing is installed."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "auto"}))
    hint = svc.engine_install_hint()
    assert hint is not None
    assert "llama-server-" in hint
    assert "Binaries" in hint


# ---------------------------------------------------------------------------
# The engine, not the model kind: the legacy path and the legacy variant
# ---------------------------------------------------------------------------


def test_the_legacy_path_excludes_the_legacy_engine_not_the_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy path is the llama-server engine's: another engine's options stay."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    other = EngineOption(
        name="llamacpp2-cuda",
        engine_type="llamacpp2",
        key="llamacpp2-cuda",
        backend="cuda",
        model_kinds=("gguf",),
    )
    monkeypatch.setattr(svc, "engine_options", lambda: (other,))
    assert svc._generation_engine_options() == (other,)  # noqa: SLF001


def test_the_offered_engines_are_the_ones_the_generator_can_use(tmp_path: Path) -> None:
    """The legacy path keeps the managed binaries out: do not offer them."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))

    assert [option.name for option in svc.engine_options_for_kind("gguf")] == []
    assert [option.name for option in svc.engine_options_for_kind("rad")] == ["radiance"]


def test_the_legacy_variant_fills_the_kinds_of_the_legacy_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legacy variant is the legacy engine's choice: it stands for its kinds."""
    monkeypatch.setattr(LlamaServerEngine, "model_kinds", ("gguf", "rad"))
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cuda"}))
    assert svc._service_engine_keys() == {"gguf": "cuda", "rad": "cuda"}  # noqa: SLF001


def test_the_legacy_variant_follows_the_legacy_engine_on_the_write_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The choice for a kind the legacy engine serves is the legacy variant."""
    monkeypatch.setattr(LlamaServerEngine, "model_kinds", ("gguf", "rad"))
    svc = LlamaSwapService(service_ctx(tmp_path))
    svc.set_service_engine_key("rad", "cpu")
    assert svc.llama_server_variant == "cpu"


def test_the_legacy_variant_names_the_legacy_engine_records_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another engine that serves the same kind is not the legacy engine's choice."""
    monkeypatch.setattr(RadianceEngine, "model_kinds", ("gguf", "rad"))
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert "radiance" not in svc.variant_keys()


def test_the_install_hint_names_the_engine_not_the_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No engine option at all: the message names the engine to install."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "auto"}))
    monkeypatch.setattr(svc, "engine_options", lambda: ())
    hint = svc.engine_install_hint()
    assert hint is not None
    assert "llama-server" in hint
    assert "GGUF" not in hint
    assert "Binaries" in hint
