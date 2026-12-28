"""Tests for llama-swap's declarative installable records."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest

from genesis_worker.services.llama_swap.engines import engine_acquisition_kinds
from genesis_worker.services.llama_swap.installables import (
    candidate_assets,
    ensure_unique_installable_name,
    fork_slug,
    guess_backend,
    load_seed_records,
    parse_repo_url,
)
from genesis_worker.services.llama_swap.record_store import RecordStore
from genesis_worker.services.llama_swap.service import LlamaSwapService
from genesis_worker.tests._factories import service_ctx
from genesis_worker.tests.test_install_tarball import _FakeServer, _free_port
from genesis_worker.utils.config_overrides import (
    read_service_overrides,
    service_overrides_path,
    write_service_overrides,
)
from genesis_worker.utils.installables import (
    DockerImageInstall,
    DockerImageRecord,
    GithubReleaseRecord,
    InstallableRecord,
    InstallDirs,
    match_asset,
    merge_records,
)


@pytest.fixture(autouse=True)
def _stub_radiance_group_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "genesis_worker.services.llama_swap.engines.radiance.resolve_group_gids",
        lambda names: (),
    )


def _user_record(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "kind": "github_release",
        "name": "llama-server-prism",
        "engine": "llama-server",
        "variant": "prism",
        "backend": "vulkan",
        "repo": "PrismML-Eng/llama.cpp",
        "asset_pattern": "llama-*-bin-ubuntu-vulkan-x64.tar.gz",
        "binary_name": "llama-server",
    }
    values.update(overrides)
    return values


def _store(
    tmp_path: Path,
    seeds: list[InstallableRecord] | None = None,
) -> RecordStore:
    return RecordStore(
        load_seed_records() if seeds is None else seeds,
        dirs=InstallDirs(tmp_path / "data", tmp_path / "cache", tmp_path / "state"),
        engine_types=engine_acquisition_kinds(),
    )


def _install_fake_binary(installable: object, version: str = "v1") -> Path:
    layout = installable._layout  # type: ignore[attr-defined]  # noqa: SLF001
    install_root = layout.installs_root / version
    install_root.mkdir(parents=True)
    binary = install_root / "llama-server"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    layout.set_current_symlink(version)
    return binary


def _pull_image(installable: object, tag: str) -> None:
    """Record a pulled image: the installable's selected tag."""
    selection = installable._selection_path  # type: ignore[attr-defined]  # noqa: SLF001
    selection.parent.mkdir(parents=True, exist_ok=True)
    selection.write_text(tag)


def test_ensure_unique_installable_name_rejects_existing_name() -> None:
    records = load_seed_records()
    with pytest.raises(ValueError, match="already exists"):
        ensure_unique_installable_name(records, "llama-server-cpu")


def test_ensure_unique_installable_name_allows_editing_existing_record() -> None:
    records = load_seed_records()
    ensure_unique_installable_name(
        records,
        "llama-server-cpu",
        editing_name="llama-server-cpu",
    )


def test_seed_records_define_the_five_builtin_installables() -> None:
    records = load_seed_records()
    assert [record.name for record in records] == [
        "llama-swap",
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
    ]
    assert records[0].primary is True


def test_the_llama_server_seeds_are_the_official_images() -> None:
    """The llama-server records are container images of the upstream repo."""
    records = {record.name: record for record in load_seed_records()}
    for name, default_tag in (
        ("llama-server-cuda", "server-cuda"),
        ("llama-server-cpu", "server"),
        ("llama-server-vulkan", "server-vulkan"),
    ):
        record = records[name]
        assert isinstance(record, DockerImageRecord)
        assert record.engine == "llama-server"
        assert record.image == "ghcr.io/ggml-org/llama.cpp"
        assert record.default_tag == default_tag
    # The variant keys and the accelerator affinities are unchanged, so
    # every per-node override keeps working.
    assert records["llama-server-cuda"].variant == "cuda"
    assert records["llama-server-cuda"].backend == "cuda"
    assert records["llama-server-cpu"].variant == "cpu"
    assert records["llama-server-cpu"].backend == "cpu"
    assert records["llama-server-vulkan"].variant == "vulkan"
    assert records["llama-server-vulkan"].backend == "vulkan"


def test_seed_records_include_the_radiance_docker_image() -> None:
    record = next(item for item in load_seed_records() if item.name == "radiance")
    assert isinstance(record, DockerImageRecord)
    assert record.kind == "docker_image"
    assert record.image == "stilldeadcode/radiance"
    assert record.default_tag == "latest"
    assert record.primary is False
    assert record.variant == "radiance"
    assert record.backend == "rocm"


def test_radiance_record_builds_a_docker_image_installable(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    installable = next(item for item in svc.installs() if item.name == "radiance")
    assert isinstance(installable, DockerImageInstall)
    assert installable.image_ref == "stilldeadcode/radiance:latest"


def test_seed_record_patterns_match_real_upstream_asset_names() -> None:
    patterns = {
        record.name: record.asset_pattern
        for record in load_seed_records()
        if isinstance(record, GithubReleaseRecord)
    }
    assert match_asset({"name": "llama-swap_249_linux_amd64.tar.gz"}, patterns["llama-swap"])


def test_the_image_tag_patterns_match_the_upstream_tag_names() -> None:
    """The cpu record's tag pattern is a list: ``server`` plus the pinned builds."""
    import fnmatch

    from genesis_worker.services.llama_swap.installables import load_seed_records
    from genesis_worker.utils.installables import DockerImageRecord

    patterns = {
        record.name: [
            pattern.strip().lower()
            for pattern in (record.tag_pattern or "").split(",")
            if pattern.strip()
        ]
        for record in load_seed_records()
        if isinstance(record, DockerImageRecord)
    }

    def offered(name: str, tag: str) -> bool:
        return any(fnmatch.fnmatchcase(tag.lower(), pattern) for pattern in patterns[name])

    assert offered("llama-server-cuda", "server-cuda")
    assert offered("llama-server-cuda", "server-cuda-b4740")
    assert not offered("llama-server-cuda", "server")
    assert offered("llama-server-cpu", "server")
    assert offered("llama-server-cpu", "server-b4740")
    assert not offered("llama-server-cpu", "server-cuda")
    assert not offered("llama-server-cpu", "server-vulkan-b4740")
    assert offered("llama-server-vulkan", "server-vulkan")
    assert offered("llama-server-vulkan", "server-vulkan-b4740")
    assert not offered("llama-server-vulkan", "server-cuda")


def test_installs_returns_one_installable_per_enabled_record(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"installables": [_user_record()]}))
    assert len(svc.installs()) == 6
    assert svc.installs()[-1].name == "llama-server-prism"


def test_installs_preserves_seed_order(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert [installable.name for installable in svc.installs()] == [
        "llama-swap",
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
    ]


def test_disabled_record_is_not_in_installs(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(tmp_path, options={"installables": [_user_record(enabled=False)]})
    )
    assert "llama-server-prism" not in [installable.name for installable in svc.installs()]


def test_user_record_overrides_seed_with_same_name(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "installables": [
                    {
                        "kind": "github_release",
                        "name": "llama-server-cpu",
                        "label": "custom CPU",
                        "repo": "owner/repo",
                        "asset_pattern": "custom.tar.gz",
                    }
                ]
            },
        )
    )
    record = next(item for item in svc.installable_records() if item.name == "llama-server-cpu")
    assert isinstance(record, GithubReleaseRecord)
    assert record.label == "custom CPU"
    assert record.repo == "owner/repo"
    assert len(svc.installs()) == 5


def test_primary_installable_is_the_llama_swap_proxy(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    primary = svc.primary_installable()
    assert primary is not None
    assert primary.name == "llama-swap"


def test_variant_keys_include_user_record_variant(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"installables": [_user_record()]}))
    # The GGUF engine's records only: radiance serves .rad models.
    assert svc.variant_keys() == ["cuda", "cpu", "vulkan", "prism"]


def test_set_installable_records_rejection_leaves_records_unchanged(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"installables": [_user_record()]}))
    before = svc.user_installable_records()
    duplicate_variant = GithubReleaseRecord(
        name="another-fork",
        variant="prism",
        repo="owner/other",
        asset_pattern="*.tar.gz",
    )
    with pytest.raises(ValueError, match="variant keys must be unique"):
        svc.set_installable_records([*before, duplicate_variant])
    assert svc.user_installable_records() == before


# --- the record store -------------------------------------------------------


def test_store_merges_the_seeds_with_the_user_records_once(tmp_path: Path) -> None:
    seeds = load_seed_records()
    store = _store(tmp_path, seeds)
    user = [
        GithubReleaseRecord(
            name="llama-server-prism",
            variant="prism",
            repo="owner/repo",
            asset_pattern="*.tar.gz",
        )
    ]
    store.set_user(user)
    assert store.records == merge_records(seeds, user)
    assert [record.name for record in store.records] == [
        "llama-swap",
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
        "llama-server-prism",
    ]


def test_failed_validation_leaves_the_store_state_untouched(tmp_path: Path) -> None:
    store = _store(tmp_path)
    good = GithubReleaseRecord(
        name="llama-server-prism",
        variant="prism",
        repo="owner/repo",
        asset_pattern="*.tar.gz",
    )
    store.set_user([good])
    before_records = store.records
    before_installables = store.installables
    duplicate = GithubReleaseRecord(
        name="another-fork",
        variant="prism",
        repo="owner/other",
        asset_pattern="*.tar.gz",
    )
    with pytest.raises(ValueError, match="variant keys must be unique"):
        store.set_user([good, duplicate])
    assert store.records == before_records
    assert store.installables == before_installables


def test_selection_keys_must_be_unique_across_acquisition_kinds(tmp_path: Path) -> None:
    store = _store(tmp_path)
    binary = GithubReleaseRecord(
        name="llama-server-prism",
        variant="shared",
        repo="owner/repo",
        asset_pattern="*.tar.gz",
    )
    image = DockerImageRecord(name="prism-image", variant="shared", image="ghcr.io/example/x")
    with pytest.raises(ValueError, match="variant keys must be unique"):
        store.set_user([binary, image])
    with pytest.raises(ValueError, match="variant keys must be unique"):
        store.set_user([DockerImageRecord(name="cuda-image", variant="cuda", image="ghcr.io/x/y")])


def test_unknown_engine_type_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = GithubReleaseRecord(
        name="mystery",
        engine="mystery-engine",
        repo="owner/repo",
        asset_pattern="*.tar.gz",
    )
    with pytest.raises(ValueError, match="unknown engine type"):
        store.set_user([record])


def test_an_unknown_backend_is_rejected(tmp_path: Path) -> None:
    """A backend the affinity table does not know would never be eligible."""
    store = _store(tmp_path)
    record = GithubReleaseRecord(
        name="tpu-engine",
        engine="llama-server",
        backend="tpu",
        repo="owner/repo",
        asset_pattern="*.tar.gz",
    )
    with pytest.raises(ValueError, match="unknown backend"):
        store.set_user([record])


def test_radiance_rejects_a_github_release_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    record = GithubReleaseRecord(
        name="radiance-binary",
        engine="radiance",
        repo="owner/repo",
        asset_pattern="*.tar.gz",
    )
    with pytest.raises(ValueError, match="radiance"):
        store.set_user([record])


def test_malformed_records_leave_the_seeds_active(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.load_user([{"kind": "unknown", "name": "bad"}])
    assert store.error is not None
    assert store.user_records == []
    assert [record.name for record in store.records] == [
        record.name for record in load_seed_records()
    ]
    assert set(store.installables) == {
        "llama-swap",
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
    }


def test_invalid_records_leave_the_seeds_active(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.load_user(
        [
            GithubReleaseRecord(
                name="one", variant="same", repo="owner/repo", asset_pattern="*.tar.gz"
            ),
            GithubReleaseRecord(
                name="two", variant="same", repo="owner/repo", asset_pattern="*.tar.gz"
            ),
        ]
    )
    assert store.error is not None
    assert store.user_records == []
    assert len(store.records) == 5


def test_service_rejects_an_unknown_engine_type_and_keeps_the_seeds(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(tmp_path, options={"installables": [_user_record(engine="mystery-engine")]})
    )
    assert svc.installable_records_error is not None
    assert len(svc.installs()) == 5
    assert svc.user_installable_records() == []


def test_service_accepts_a_known_engine_type(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(tmp_path, options={"installables": [_user_record(engine="llama-server")]})
    )
    assert svc.installable_records_error is None
    assert len(svc.installs()) == 6
    record = next(
        item for item in svc.user_installable_records() if item.name == "llama-server-prism"
    )
    assert record.engine == "llama-server"


def test_set_llama_server_variant_accepts_record_variant(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"installables": [_user_record()]}))
    svc.set_llama_server_variant("prism")
    assert svc.llama_server_variant == "prism"


def test_set_llama_server_variant_rejects_unknown_variant(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    with pytest.raises(ValueError, match="unknown variant"):
        svc.set_llama_server_variant("metaverse")


def test_the_selected_record_drives_the_engine_option(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(
            tmp_path,
            options={
                "installables": [_user_record()],
                "llama_server_variant": "prism",
            },
        )
    )
    installable = next(item for item in svc.installs() if item.name == "llama-server-prism")
    _install_fake_binary(installable)
    options = svc._build_options()  # noqa: SLF001
    assert options.service_engine_keys == {"gguf": "prism"}
    selected = next(option for option in options.engine_options if option.key == "prism")
    assert selected.backend == "vulkan"
    assert selected.identity is not None
    assert selected.identity.ref == str(installable.binary_path())


def test_disable_installable_uninstalls_and_hides_record(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    installable = next(item for item in svc.installs() if item.name == "llama-server-cpu")
    _pull_image(installable, "server")
    svc.disable_installable("llama-server-cpu")
    assert "llama-server-cpu" not in [item.name for item in svc.installs()]
    assert (
        next(item for item in svc.installable_records() if item.name == "llama-server-cpu").enabled
        is False
    )


def test_disable_installable_refuses_while_its_image_is_active(tmp_path: Path) -> None:
    """The active engine's image cannot be pulled out from under the config."""
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": "cpu"}))
    installable = next(item for item in svc.installs() if item.name == "llama-server-cpu")
    _pull_image(installable, "server")
    with pytest.raises(RuntimeError, match="active llama-server"):
        svc.disable_installable("llama-server-cpu")


def test_malformed_record_does_not_break_service_construction(tmp_path: Path) -> None:
    svc = LlamaSwapService(
        service_ctx(tmp_path, options={"installables": [{"kind": "unknown", "name": "bad"}]})
    )
    assert len(svc.installs()) == 5
    assert svc.installable_records_error is not None


def test_parse_repo_url_accepts_github_url() -> None:
    assert parse_repo_url("https://github.com/owner/repo") == ("owner", "repo")


def test_parse_repo_url_accepts_releases_suffix() -> None:
    assert parse_repo_url("https://github.com/owner/repo/releases") == ("owner", "repo")
    assert parse_repo_url("https://github.com/owner/repo/releases/latest") == ("owner", "repo")


def test_parse_repo_url_accepts_ssh_form() -> None:
    assert parse_repo_url("git@github.com:owner/repo.git") == ("owner", "repo")


def test_parse_repo_url_rejects_non_github_host() -> None:
    with pytest.raises(ValueError, match="expected a GitHub repository URL"):
        parse_repo_url("https://gitlab.com/owner/repo")


def test_fork_slug_is_lowercase_and_dashed() -> None:
    assert fork_slug("PrismML-Eng", "llama.cpp") == "prismml-eng-llama-cpp"


def test_guess_backend_maps_asset_name_to_backend() -> None:
    assert guess_backend("llama-b1-bin-ubuntu-vulkan-x64.tar.gz") == "vulkan"
    assert guess_backend("llama.cpp-b1-cuda-12.8-amd64.tar.gz") == "cuda"
    assert guess_backend("llama-b1-bin-ubuntu-x64.tar.gz") == "cpu"


def test_candidate_assets_exclude_windows_macos_and_cudart() -> None:
    assets = [
        {"name": "llama-b1-bin-ubuntu-x64.tar.gz", "browser_download_url": "linux"},
        {"name": "llama-b1-bin-win-x64.zip", "browser_download_url": "windows"},
        {"name": "llama-b1-bin-macos-x64.tar.gz", "browser_download_url": "macos"},
        {"name": "cudart-ubuntu-x64.tar.gz", "browser_download_url": "cudart"},
    ]
    assert [asset.name for asset in candidate_assets(assets, "b1")] == [
        "llama-b1-bin-ubuntu-x64.tar.gz"
    ]


@pytest.mark.integration
def test_list_release_candidates_returns_asset_sizes_from_api_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_port()
    server = _FakeServer(port)
    try:
        server.route(
            "/repos/owner/repo/releases/latest",
            json.dumps(
                {
                    "tag_name": "b123",
                    "assets": [
                        {
                            "name": "llama-b123-bin-ubuntu-x64.tar.gz",
                            "browser_download_url": f"http://127.0.0.1:{port}/asset.tar.gz",
                            "size": 12_345,
                        }
                    ],
                }
            ).encode(),
        )
        monkeypatch.setenv("GENESIS_INSTALL_GITHUB_API", f"http://127.0.0.1:{port}")
        svc = LlamaSwapService(service_ctx(Path("/tmp")))
        candidate = svc.list_release_candidates("https://github.com/owner/repo")
        assert candidate.tag == "b123"
        assert candidate.assets[0].size_bytes == 12_345
    finally:
        server.shutdown()


@pytest.mark.integration
def test_list_release_candidates_rejects_unknown_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_port()
    server = _FakeServer(port)
    try:
        monkeypatch.setenv("GENESIS_INSTALL_GITHUB_API", f"http://127.0.0.1:{port}")
        svc = LlamaSwapService(service_ctx(Path("/tmp")))
        with pytest.raises(urllib.error.HTTPError):
            svc.list_release_candidates("https://github.com/owner/missing")
    finally:
        server.shutdown()


def test_user_records_survive_service_restart(tmp_path: Path) -> None:
    from genesis_worker.settings import PathsSettings, Settings

    paths = PathsSettings(
        config_dir=tmp_path / "config",
        data_dir=tmp_path / "data",
        cache_dir=tmp_path / "cache",
        state_dir=tmp_path / "state",
        log_dir=tmp_path / "log",
    )
    settings = Settings(paths=paths)
    sidecar = service_overrides_path(paths.config_dir, "llama_swap")
    write_service_overrides(sidecar, {"installables": [_user_record()]})
    assert settings.options_for("services", "llama_swap")["installables"] == [_user_record()]

    from genesis_worker import GenesisWorker

    worker = GenesisWorker(settings)
    svc = worker.service("llama_swap")
    assert "llama-server-prism" in [item.name for item in svc.installs()]
    assert read_service_overrides(sidecar)["installables"] == [_user_record()]
