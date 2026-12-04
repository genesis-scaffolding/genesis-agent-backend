"""Tests for the ``configure`` UI panel (ADR-036, ADR-057, ADR-059).

The panel renders a single ``Configure`` button on the status page;
clicking it opens an ``@st.dialog`` modal with the auto-generated
form. Tests split into two pieces because of an AppTest quirk:

- AppTest propagates button clicks from the *script body* but not
  from inside ``@st.dialog`` (which inherits from ``@st.fragment``).
  The trigger button therefore tests as a regular widget click; the
  Apply / Apply & restart callbacks are tested by calling the dialog
  function directly so the click lands in a normal script-run
  context.

The map options (``env_map``, ``mount_map``) are edited as free-form
text, one ``key=value`` per line (ADR-059); the row editor they
replaced could not survive the dialog's fragment reruns.

The panel writes a service's options to that service's own override
file, ``<config_dir>/services/<name>.overrides.json`` (ADR-057); the
flat ``user-overrides.env`` keeps the instance-wide keys.

We monkeypatch the facade methods that hit docker / external state
so the tests stay hermetic.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any, cast

import pytest
from streamlit.testing.v1 import AppTest

from genesis_worker import GenesisWorker
from genesis_worker.contracts import StartResult
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.utils.config_overrides import write_user_overrides
from genesis_worker.utils.process.docker import DockerContainer
from genesis_worker.utils.services.docker_service import DockerService


def _make_worker(tmp_path: Path, overrides: dict[str, str] | None = None) -> GenesisWorker:
    """A worker rooted at ``tmp_path``.

    ``overrides`` is written to the flat user-overrides file **before**
    the worker boots, so the flat layer is part of the construction-time
    snapshot the way it is in production.
    """
    paths = PathsSettings(
        data_dir=tmp_path / "data",
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        state_dir=tmp_path / "state",
        log_dir=tmp_path / "log",
    )
    if overrides:
        write_user_overrides(paths.config_dir / "user-overrides.env", overrides)
    return GenesisWorker(settings=Settings(paths=paths))


def _render(worker: GenesisWorker, name: str, *, body: str | None = None) -> AppTest:
    """Drive a Streamlit script through ``AppTest`` with the worker wired in.

    ``body`` overrides the default script body so tests can drive the
    dialog function directly (AppTest doesn't propagate clicks from
    inside ``@st.dialog`` fragments to the external test state).
    """
    if body is None:
        body = textwrap.dedent(
            f"""
            import streamlit as st
            from genesis_worker.utils.services.configure_panel import render_configure_panel

            worker = st.session_state["worker"]
            svc = worker.service("{name}")
            render_configure_panel(svc)
            """
        )

    driver = worker._settings.paths.log_dir.parent / "_configure_driver.py"
    driver.parent.mkdir(parents=True, exist_ok=True)
    driver.write_text(body)
    at = AppTest.from_file(str(driver), default_timeout=30)
    at.session_state["worker"] = worker
    return at


def _open_dialog(worker: GenesisWorker, name: str) -> AppTest:
    """The dialog itself, rendered (AppTest doesn't propagate its clicks)."""
    body = textwrap.dedent(
        f"""
        import streamlit as st
        from genesis_worker.utils.services.configure_panel import _open_configure_dialog

        worker = st.session_state["worker"]
        svc = worker.service("{name}")
        _open_configure_dialog(svc)
        """
    )
    at = _render(worker, name, body=body)
    at.run()
    return at


def _sidecar(tmp_path: Path, name: str) -> Path:
    return tmp_path / "config" / "services" / f"{name}.overrides.json"


def _stub_docker_run(monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any]) -> None:
    """Capture the container env instead of starting a container."""
    monkeypatch.setattr(DockerService, "is_available", lambda self: True)

    def _run(self: DockerContainer, **kwargs: Any) -> StartResult:
        captured.update(kwargs)
        return StartResult(ok=True, message="stubbed")

    monkeypatch.setattr(DockerContainer, "run", _run)


# --- trigger button (status page surface) ---------------------------------


def test_panel_renders_a_configure_trigger_button(tmp_path: Path) -> None:
    """The status page shows a single Configure trigger; no form widgets inline."""
    worker = _make_worker(tmp_path)
    at = _render(worker, "photoprism")
    at.run()
    assert not at.exception, f"panel crashed: {at.exception}"

    # The trigger button has a trailing ``-`` because of the
    # ``type="primary"`` / ``use_container_width=True`` kwargs.
    trigger = at.button(key="configure-photoprism-open-")
    assert trigger is not None
    # No form widgets yet — the dialog hasn't opened.
    assert not at.text_input, "text_input should not render before the dialog opens"
    assert not at.subheader, "no subheaders (form sections) before the dialog opens"


def test_panel_shows_no_options_message_for_python_services(tmp_path: Path) -> None:
    """Python services render the 'no declarative' info message instead of a trigger."""
    worker = _make_worker(tmp_path)
    at = _render(worker, "llama_swap")
    at.run()
    assert not at.exception
    info_body = "\n".join(i.value for i in at.info)
    assert "declarative" in info_body.lower()
    # No trigger button for a service without a declarative schema.
    assert all(b.key != "configure-llama_swap-open-" for b in at.button)


def test_trigger_opens_dialog_with_form_widgets(tmp_path: Path) -> None:
    """Clicking the trigger opens a modal with the auto-generated form widgets.

    AppTest doesn't propagate clicks inside ``@st.dialog`` to its
    external state, so we drive the dialog function directly to
    verify the form renders.
    """
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "photoprism")

    # The dialog renders the typed options as widgets. PhotoPrism
    # has string / port / path / bool fields, so we expect all three
    # widget kinds (text_input for string + path, number_input for
    # port, checkbox for bool).
    assert at.text_input, "no text_input rendered in the dialog"
    assert at.number_input, "no number_input rendered in the dialog"
    assert at.checkbox, "no checkbox rendered in the dialog"
    # Section subheaders from ``ui_group`` are visible inside the dialog.
    subheaders = [s.value for s in at.subheader]
    assert "Network" in subheaders
    assert "Storage" in subheaders
    assert "Security" in subheaders
    assert "Advanced" in subheaders


# --- the map options are edited as text (ADR-059) ---------------------------


def test_dialog_renders_text_areas_for_map_options(tmp_path: Path) -> None:
    """The map options are text areas; the row editor's buttons are gone."""
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "photoprism")

    assert at.text_area(key="configure-photoprism-extra_env-text") is not None
    assert at.text_area(key="configure-photoprism-extra_mounts-text") is not None
    # No add/remove row buttons — the interaction that broke the dialog.
    assert [b.key for b in at.button if b.key and "add" in b.key] == []
    assert [b.label for b in at.button if "row" in b.label.lower()] == []


def test_text_area_is_seeded_from_the_saved_value(tmp_path: Path) -> None:
    """The text area shows the persisted map, so Apply cannot wipe it."""
    worker = _make_worker(tmp_path)
    worker.write_service_overrides("photoprism", {"extra_env": {"FOO": "bar"}})

    at = _open_dialog(worker, "photoprism")

    assert at.text_area(key="configure-photoprism-extra_env-text").value == "FOO=bar"


def test_typed_env_text_persists_to_the_sidecar(tmp_path: Path) -> None:
    """Typing ``FOO=bar`` and applying writes the map to the sidecar."""
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "photoprism")

    at.text_area(key="configure-photoprism-extra_env-text").set_value("FOO=bar")
    at.run()
    at.button(key="configure-photoprism-apply-").click()
    at.run()

    assert worker.read_service_overrides("photoprism")["extra_env"] == {"FOO": "bar"}


def test_typed_mount_text_persists_to_the_sidecar(tmp_path: Path) -> None:
    """A mount line is ``<container path>=<host path>``."""
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "photoprism")

    at.text_area(key="configure-photoprism-extra_mounts-text").set_value("/c=/h")
    at.run()
    at.button(key="configure-photoprism-apply-").click()
    at.run()

    assert worker.read_service_overrides("photoprism")["extra_mounts"] == {"/c": "/h"}


def test_edited_text_area_keeps_its_value_across_a_rerun(tmp_path: Path) -> None:
    """The regression: editing a map option must not reset the form.

    The row editor dropped the row (and the dialog's state with it) as
    soon as the operator moved between the row's fields.
    """
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "photoprism")

    at.text_area(key="configure-photoprism-extra_env-text").set_value("PHOTOPRISM_TEST=1")
    at.run()

    assert at.text_area(key="configure-photoprism-extra_env-text").value == "PHOTOPRISM_TEST=1"
    # The dialog is still open — the edit did not close it.
    assert [s.value for s in at.subheader]
    # The parsed count tells the operator the line landed.
    assert any("1` env var(s) parsed" in c.value for c in at.caption), [c.value for c in at.caption]


def test_apply_keeps_the_sidecar_shape(tmp_path: Path) -> None:
    """The persisted JSON keeps the shape the loader and the registry read."""
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "photoprism")

    at.text_area(key="configure-photoprism-extra_env-text").set_value("FOO=bar")
    at.run()
    at.text_area(key="configure-photoprism-extra_mounts-text").set_value("/c=/h")
    at.run()
    at.button(key="configure-photoprism-apply-").click()
    at.run()

    payload = json.loads(_sidecar(tmp_path, "photoprism").read_text())
    assert payload["extra_env"] == {"FOO": "bar"}
    assert payload["extra_mounts"] == {"/c": "/h"}


# --- the write path: the service's own override file (ADR-057) ------------


def test_apply_writes_the_scalars_to_the_service_sidecar(tmp_path: Path) -> None:
    """The panel's Apply writes the scalars to the service's own file."""
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "kavita")
    at.text_input(key="configure-kavita-tz-").set_value("Australia/Adelaide")
    at.run()
    at.button(key="configure-kavita-apply-").click()
    at.run()

    sidecar = worker.read_service_overrides("kavita")
    assert sidecar["tz"] == "Australia/Adelaide"
    assert sidecar["listen_port"] == 8099
    # The file on disk is the service's own override file.
    assert json.loads(_sidecar(tmp_path, "kavita").read_text())["tz"] == "Australia/Adelaide"


def test_apply_writes_no_per_service_keys_to_the_flat_file(tmp_path: Path) -> None:
    """The flat file keeps the instance-wide keys — and only those."""
    worker = _make_worker(tmp_path, {"GENESIS_PATHS__VAULT_PATH": "/srv/vault"})
    at = _open_dialog(worker, "kavita")
    at.text_input(key="configure-kavita-tz-").set_value("Australia/Adelaide")
    at.run()
    at.button(key="configure-kavita-apply-").click()
    at.run()

    saved = worker.read_user_overrides()
    assert saved == {"GENESIS_PATHS__VAULT_PATH": "/srv/vault"}


def test_apply_removes_the_legacy_flat_service_keys(tmp_path: Path) -> None:
    """The migration: the panel's old flat keys go; every other key stays.

    The value moves, it does not vanish: the flat key the panel used to
    own is now in the service's own file (ADR-057).
    """
    worker = _make_worker(
        tmp_path,
        {
            "GENESIS_SERVICES__KAVITA__TZ": "Europe/Paris",
            "GENESIS_SERVICES__OTHER_SERVICE__TZ": "UTC",
            "GENESIS_PATHS__VAULT_PATH": "/srv/vault",
        },
    )
    at = _open_dialog(worker, "kavita")
    at.button(key="configure-kavita-apply-").click()
    at.run()

    saved = worker.read_user_overrides()
    assert "GENESIS_SERVICES__KAVITA__TZ" not in saved
    assert saved["GENESIS_SERVICES__OTHER_SERVICE__TZ"] == "UTC"
    assert saved["GENESIS_PATHS__VAULT_PATH"] == "/srv/vault"
    # The value moved into the service's own file.
    assert worker.read_service_overrides("kavita")["tz"] == "Europe/Paris"


def test_apply_preserves_sidecar_keys_the_panel_does_not_render(tmp_path: Path) -> None:
    """An orchestrator-pushed option the panel doesn't render survives an Apply."""
    worker = _make_worker(tmp_path)
    worker.write_service_overrides("kavita", {"dns_provider": "cloudflare"})

    at = _open_dialog(worker, "kavita")
    at.button(key="configure-kavita-apply-").click()
    at.run()

    sidecar = worker.read_service_overrides("kavita")
    assert sidecar["dns_provider"] == "cloudflare"
    # The panel's own options are written alongside it.
    assert sidecar["tz"] == "UTC"


def test_apply_and_restart_applies_the_scalar_to_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel's Apply & restart puts the operator's scalar edit in the container.

    This is the reported defect (feedback j-nibqmu / j-9fe7p8): the
    timezone was changed in the form, Apply & restart was pressed, and
    the container came back with the old value while the form kept
    showing it.
    """
    worker = _make_worker(tmp_path)
    captured: dict[str, Any] = {}
    _stub_docker_run(monkeypatch, captured)

    at = _open_dialog(worker, "kavita")
    at.text_input(key="configure-kavita-tz-").set_value("Australia/Adelaide")
    at.run()
    at.button(key="configure-kavita-apply-restart-").click()
    at.run()

    assert worker.read_service_overrides("kavita")["tz"] == "Australia/Adelaide"
    flat = worker.read_user_overrides()
    assert not [k for k in flat if k.startswith("GENESIS_SERVICES__KAVITA__")]
    assert captured["env"]["TZ"] == "Australia/Adelaide"
    assert worker.service("kavita").options.tz == "Australia/Adelaide"  # type: ignore[attr-defined]


def test_a_string_option_that_looks_like_a_number_survives_the_sidecar(
    tmp_path: Path,
) -> None:
    """A string option keeps its type: ``"2024"`` stays a string.

    The flat layer's JSON-ish decoding turned it into the int 2024,
    which then failed the string-typed option. The sidecar carries
    JSON-native types (ADR-057).
    """
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "kavita")
    at.text_input(key="configure-kavita-tz-").set_value("2024")
    at.run()
    at.button(key="configure-kavita-apply-").click()
    at.run()

    sidecar = worker.read_service_overrides("kavita")
    assert sidecar["tz"] == "2024"
    assert isinstance(sidecar["tz"], str)
    assert worker.service("kavita").options.tz == "2024"  # type: ignore[attr-defined]


# --- the read path: the form shows the disk, not the cache -----------------


def test_configure_form_shows_the_persisted_value_after_apply(tmp_path: Path) -> None:
    """Reopening the dialog shows what was applied."""
    worker = _make_worker(tmp_path)
    at = _open_dialog(worker, "kavita")
    at.text_input(key="configure-kavita-tz-").set_value("Australia/Adelaide")
    at.run()
    at.button(key="configure-kavita-apply-").click()
    at.run()

    # A fresh session — the widget state must not be what carries the value.
    fresh = _open_dialog(worker, "kavita")
    assert fresh.text_input(key="configure-kavita-tz-").value == "Australia/Adelaide"


def test_configure_form_shows_an_out_of_band_sidecar_edit(tmp_path: Path) -> None:
    """A hand-edited sidecar shows up in the form — the form reads the disk.

    The in-memory instance is a cache of the file (ADR-057); the form
    overlays the live file on it, so an out-of-band edit is visible
    before the operator applies anything.
    """
    worker = _make_worker(tmp_path)
    worker.write_service_overrides("kavita", {"tz": "Australia/Adelaide"})

    at = _open_dialog(worker, "kavita")

    assert at.text_input(key="configure-kavita-tz-").value == "Australia/Adelaide"
    # The instance still holds the old value — the form is not reading it.
    assert worker.service("kavita").options.tz == "UTC"  # type: ignore[attr-defined]


def test_configure_form_falls_back_when_the_sidecar_is_invalid(tmp_path: Path) -> None:
    """An invalid override file → an inline error, no crash, the form renders."""
    worker = _make_worker(tmp_path)
    path = _sidecar(tmp_path, "kavita")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"listen_port": "not-a-port"}))

    at = _open_dialog(worker, "kavita")

    assert not at.exception
    assert any("invalid" in str(e.value) for e in at.error), [e.value for e in at.error]
    # The form falls back to the instance's values.
    assert at.text_input(key="configure-kavita-tz-").value == "UTC"


def test_configure_form_falls_back_when_the_sidecar_is_malformed(tmp_path: Path) -> None:
    """An unreadable override file → an inline error, no crash."""
    worker = _make_worker(tmp_path)
    path = _sidecar(tmp_path, "kavita")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"tz": ')

    at = _open_dialog(worker, "kavita")

    assert not at.exception
    assert any("Could not read" in str(e.value) for e in at.error), [e.value for e in at.error]
    assert at.text_input(key="configure-kavita-tz-").value == "UTC"


# --- apply / apply & restart (drive dialog directly) ----------------------


def test_apply_writes_overrides_and_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply (no restart) persists + rebuilds; no stop or start."""
    worker = _make_worker(tmp_path)
    call_order: list[str] = []
    write_calls: list[tuple[str, dict]] = []
    rebuild_calls: list[str] = []

    monkeypatch.setattr(
        worker,
        "write_user_overrides",
        lambda values: (
            call_order.append("write_user_overrides"),
            write_calls.append(("flat", dict(values))),
        ),
    )
    monkeypatch.setattr(
        worker,
        "write_service_overrides",
        lambda name, values: (
            call_order.append("write_service_overrides"),
            write_calls.append((name, dict(values))),
        ),
    )
    monkeypatch.setattr(
        worker,
        "rebuild_service",
        lambda name: (call_order.append("rebuild"), rebuild_calls.append(name)),
    )
    monkeypatch.setattr(worker, "stop_service", lambda name: call_order.append("stop"))
    monkeypatch.setattr(worker, "start_service", lambda name: call_order.append("start"))

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: True)

    at = _open_dialog(worker, "photoprism")

    apply_button = at.button(key="configure-photoprism-apply-")
    assert apply_button is not None
    apply_button.click()
    at.run()

    assert rebuild_calls == ["photoprism"]
    assert "stop" not in call_order
    assert "start" not in call_order
    # The service's own file first, then the flat file's migration.
    assert [c[0] for c in write_calls] == ["photoprism", "flat"]
    sidecar_values = write_calls[0][1]
    assert sidecar_values["listen_port"] == 2342
    # The flat write carries no per-service key any more.
    assert not [k for k in write_calls[1][1] if k.startswith("GENESIS_SERVICES__")]


def test_apply_and_restart_stops_before_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply & restart calls stop_service BEFORE rebuild_service.

    The rebuild refuses to run while the service is running, so the
    panel must stop first when the user asks for a restart. This
    regression covers the bug where ``rebuild_service`` raised
    before we reached the stop/start logic.
    """
    worker = _make_worker(tmp_path)
    call_order: list[str] = []
    rebuild_calls: list[str] = []

    # ``rebuild_service`` raises if the service is running — mimics
    # the real registry behaviour. With my fix, the panel stops
    # first, so this raise never fires.
    def fake_rebuild(name: str) -> None:
        if call_order and "stop" not in call_order:
            raise RuntimeError("cannot rebuild while running")
        call_order.append("rebuild")
        rebuild_calls.append(name)

    monkeypatch.setattr(worker, "stop_service", lambda name: call_order.append("stop"))
    monkeypatch.setattr(worker, "start_service", lambda name: call_order.append("start"))
    monkeypatch.setattr(worker, "rebuild_service", fake_rebuild)
    monkeypatch.setattr(
        worker, "write_user_overrides", lambda values: call_order.append("write_user_overrides")
    )
    monkeypatch.setattr(
        worker,
        "write_service_overrides",
        lambda name, values: call_order.append("write_service_overrides"),
    )

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: True)

    at = _open_dialog(worker, "photoprism")

    button = at.button(key="configure-photoprism-apply-restart-")
    assert button is not None
    button.click()
    at.run()

    # Order: stop (so rebuild doesn't refuse), then writes + rebuild,
    # then start. If the panel ever calls rebuild before stop, the
    # fake_rebuild raises and we don't reach start — the assertions
    # below catch that.
    assert call_order[:3] == [
        "stop",
        "write_service_overrides",
        "write_user_overrides",
    ], f"expected stop before rebuild; got {call_order}"
    assert "stop" in call_order
    assert "start" in call_order
    assert "rebuild" in call_order
    assert call_order.index("stop") < call_order.index("rebuild"), (
        f"stop must precede rebuild; got {call_order}"
    )
    assert call_order.index("rebuild") < call_order.index("start"), (
        f"rebuild must precede start; got {call_order}"
    )
    assert rebuild_calls == ["photoprism"]


def test_apply_and_restart_skips_stop_when_service_not_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply & restart when the service was not running: skip stop, just start."""
    worker = _make_worker(tmp_path)
    call_order: list[str] = []

    monkeypatch.setattr(worker, "stop_service", lambda name: call_order.append("stop"))
    monkeypatch.setattr(worker, "start_service", lambda name: call_order.append("start"))
    monkeypatch.setattr(worker, "rebuild_service", lambda name: call_order.append("rebuild"))
    monkeypatch.setattr(worker, "write_user_overrides", lambda values: None)
    monkeypatch.setattr(worker, "write_service_overrides", lambda name, values: None)

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: False)

    at = _open_dialog(worker, "photoprism")

    button = at.button(key="configure-photoprism-apply-restart-")
    assert button is not None
    button.click()
    at.run()

    # ``is_running`` was False, so we skip the stop and go straight to
    # persist + rebuild + start.
    assert call_order == ["rebuild", "start"]


def test_apply_and_restart_reports_start_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed start leaves the new config persisted and the service stopped."""
    worker = _make_worker(tmp_path)

    monkeypatch.setattr(worker, "stop_service", lambda name: None)
    monkeypatch.setattr(worker, "write_user_overrides", lambda values: None)
    monkeypatch.setattr(worker, "write_service_overrides", lambda name, values: None)
    monkeypatch.setattr(worker, "rebuild_service", lambda name: None)

    def fake_start(name: str) -> None:
        raise RuntimeError("port already in use")

    monkeypatch.setattr(worker, "start_service", fake_start)

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: True)

    at = _open_dialog(worker, "photoprism")

    button = at.button(key="configure-photoprism-apply-restart-")
    assert button is not None
    button.click()
    at.run()

    error_msgs = [str(e.value) for e in at.error]
    assert any("port already in use" in m for m in error_msgs), (
        f"expected start failure to be reported; got {error_msgs}"
    )


# --- robustness ------------------------------------------------------------


def test_panel_handles_unknown_option_type_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown type renders nothing in the dialog; the panel completes."""
    worker = _make_worker(tmp_path)
    svc = worker.service("photoprism")
    # ``svc.config`` is on ``DeclarativeServiceBase`` (only the YAML
    # services have it). Photoprism is declarative, so the runtime type
    # carries the attribute; cast for pyright.
    from genesis_worker.utils.services.spec import OptionSpec

    docker_svc = cast("DockerService", svc)
    docker_svc.config.__dict__["option_specs"] = {
        "mystery": OptionSpec(type="weird_type", default="x")
    }

    at = _render(worker, "photoprism")
    at.run()
    assert not at.exception


def test_panel_uses_real_facade_in_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: persist every option, rebuild, the new config reflects them."""
    worker = _make_worker(tmp_path)

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "image_present", staticmethod(lambda image: False))
    monkeypatch.setattr(DockerContainer, "is_running", lambda self: False)

    at = _open_dialog(worker, "photoprism")

    apply_button = at.button(key="configure-photoprism-apply-")
    assert apply_button is not None
    apply_button.click()
    at.run()

    svc = worker.service("photoprism")
    assert svc is not None
    overrides = worker.read_user_overrides()
    photoprism_keys = [k for k in overrides if k.startswith("GENESIS_SERVICES__PHOTOPRISM__")]
    assert not photoprism_keys, "no per-service key belongs in the flat file"
    sidecar = worker.read_service_overrides("photoprism")
    assert sidecar["listen_port"] == 2342


# --- the scoped read-modify-write (ADR-043 §11) ----------------------------


def test_apply_preserves_other_services_overrides_and_non_service_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply must not wipe the rest of the user-overrides file (ADR-043 §11).

    The panel owns only its own service's keys; every other key in the
    file — another service's option, a path knob — survives.
    """
    worker = _make_worker(tmp_path)
    worker.write_user_overrides(
        {
            "GENESIS_SERVICES__OTHER_SERVICE__LISTEN_PORT": "9999",
            "GENESIS_PATHS__VAULT_PATH": "/srv/vault",
            "GENESIS_SERVICES__PHOTOPRISM__LISTEN_PORT": "2342",
        }
    )
    written: dict[str, str] = {}

    monkeypatch.setattr(
        worker,
        "write_user_overrides",
        lambda values: written.update(values),
    )
    monkeypatch.setattr(worker, "write_service_overrides", lambda name, values: None)
    monkeypatch.setattr(worker, "rebuild_service", lambda name: None)

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: False)

    at = _open_dialog(worker, "photoprism")
    at.button(key="configure-photoprism-apply-").click()
    at.run()

    # The other service's key and the non-service key survive.
    assert written["GENESIS_SERVICES__OTHER_SERVICE__LISTEN_PORT"] == "9999"
    assert written["GENESIS_PATHS__VAULT_PATH"] == "/srv/vault"
    # This service's own keys are gone from the flat file — they moved
    # to the service's own override file.
    assert "GENESIS_SERVICES__PHOTOPRISM__LISTEN_PORT" not in written


def test_apply_drops_the_pinned_override_of_an_auto_assigned_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale pinned key is dropped; the service falls back to the marker.

    MeTube's ``listen_port`` defaults to the ``$auto_port.listen``
    marker. A legacy flat key pinned it to a number; the Apply moves
    the service's options to its own file and drops that key, so the
    rebuilt service goes back to the marker and the framework allocates
    the port again.
    """
    worker = _make_worker(tmp_path)
    # Written after the worker booted: the instance still holds the marker.
    worker.write_user_overrides({"GENESIS_SERVICES__METUBE__LISTEN_PORT": "2342"})

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: False)

    at = _open_dialog(worker, "metube")
    # The marker renders as an "assign automatically" checkbox, not a number input.
    assert at.checkbox(key="configure-metube-listen_port-auto") is not None
    at.button(key="configure-metube-apply-").click()
    at.run()

    saved = worker.read_user_overrides()
    assert "GENESIS_SERVICES__METUBE__LISTEN_PORT" not in saved
    assert "listen_port" not in worker.read_service_overrides("metube")
    assert worker.service("metube").options.listen_port == "$auto_port.listen"  # type: ignore[attr-defined]


def test_apply_leaves_the_rest_of_the_override_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scoped write edits the file in place — every other key survives.

    The panel owns only its own service's keys. Another service's
    option, a path knob and an unknown key must still be there, with the
    same value, after an Apply (ADR-043 §11).
    """
    worker = _make_worker(tmp_path)
    worker.write_user_overrides(
        {
            "GENESIS_SERVICES__OTHER_SERVICE__LISTEN_PORT": "9999",
            "GENESIS_PATHS__VAULT_PATH": "/srv/vault",
            "SOME_OTHER_KEY": "value",
        }
    )
    monkeypatch.setattr(worker, "rebuild_service", lambda name: None)

    from genesis_worker.utils.process.docker import DockerContainer

    monkeypatch.setattr(DockerContainer, "is_running", lambda self: False)

    at = _open_dialog(worker, "photoprism")
    at.button(key="configure-photoprism-apply-").click()
    at.run()

    saved = worker.read_user_overrides()
    assert saved["GENESIS_SERVICES__OTHER_SERVICE__LISTEN_PORT"] == "9999"
    assert saved["GENESIS_PATHS__VAULT_PATH"] == "/srv/vault"
    assert saved["SOME_OTHER_KEY"] == "value"


# --- the auto-port ownership checkbox (ADR-043 + ADR-057) -------------------


def test_a_pinned_auto_port_can_be_returned_to_the_framework(tmp_path: Path) -> None:
    """The ownership checkbox stays reachable — a pinned port can be un-pinned.

    The widget is chosen by the spec (the YAML declares an auto-port), so
    the checkbox renders for a pinned port too — unticked. Re-ticking it
    drops the pin: the sidecar key goes and the service falls back to the
    ``$auto_port`` marker.
    """
    worker = _make_worker(tmp_path)

    # Pin the port through the panel.
    at = _open_dialog(worker, "metube")
    at.checkbox(key="configure-metube-listen_port-auto").set_value(False)
    at.run()
    at.number_input(key="configure-metube-listen_port-port").set_value(2342)
    at.run()
    at.button(key="configure-metube-apply-").click()
    at.run()

    assert worker.read_service_overrides("metube")["listen_port"] == 2342
    assert worker.service("metube").options.listen_port == 2342  # type: ignore[attr-defined]

    # A fresh session: the checkbox is there, unticked — the form reads
    # the disk, not the widget state.
    fresh = _open_dialog(worker, "metube")
    checkbox = fresh.checkbox(key="configure-metube-listen_port-auto")
    assert checkbox is not None
    assert checkbox.value is False
    assert fresh.number_input(key="configure-metube-listen_port-port").value == 2342

    # Re-tick it: the pin is dropped.
    checkbox.set_value(True)
    fresh.run()
    fresh.button(key="configure-metube-apply-").click()
    fresh.run()

    assert "listen_port" not in worker.read_service_overrides("metube")
    assert worker.service("metube").options.listen_port == "$auto_port.listen"  # type: ignore[attr-defined]


def test_a_legacy_flat_pinned_port_can_be_returned_to_the_framework(
    tmp_path: Path,
) -> None:
    """A port pinned in the flat file (present at boot) is un-pinnable too.

    The instance holds the pinned number, but the spec declares an
    auto-port — so the ownership checkbox renders, unticked, and the
    operator can hand the port back to the framework.
    """
    worker = _make_worker(tmp_path, {"GENESIS_SERVICES__METUBE__LISTEN_PORT": "2342"})

    at = _open_dialog(worker, "metube")
    checkbox = at.checkbox(key="configure-metube-listen_port-auto")
    assert checkbox is not None
    assert checkbox.value is False
    assert at.number_input(key="configure-metube-listen_port-port").value == 2342

    # Re-tick it: the pin is dropped from both layers.
    checkbox.set_value(True)
    at.run()
    at.button(key="configure-metube-apply-").click()
    at.run()

    assert "GENESIS_SERVICES__METUBE__LISTEN_PORT" not in worker.read_user_overrides()
    assert "listen_port" not in worker.read_service_overrides("metube")
    assert worker.service("metube").options.listen_port == "$auto_port.listen"  # type: ignore[attr-defined]
