"""The quiesce: stop-all in reverse order, and the batched restart (ADR-050).

Only the services that were **running** are stopped, and only those are
restarted — a service the operator had deliberately stopped stays
stopped.
"""

from __future__ import annotations

from genesis_worker.tests._factories import FakeService
from genesis_worker.utils.backups.quiesce import restart_services, stop_services


def test_the_stop_runs_in_reverse_registration_order() -> None:
    first = FakeService("first", running=True)
    second = FakeService("second", running=True)
    third = FakeService("third", running=True)

    outcome = stop_services([first, second, third], grace_s=1.0)

    assert outcome.failed is None
    assert third.events[0] == "stop"
    assert second.events[0] == "stop"
    assert first.events[0] == "stop"
    assert outcome.stopped == ("third", "second", "first")


def test_a_stopped_service_is_not_touched() -> None:
    running = FakeService("running", running=True)
    stopped = FakeService("stopped", running=False)

    outcome = stop_services([running, stopped], grace_s=1.0)

    assert stopped.events == []
    assert outcome.stopped == ("running",)


def test_a_service_that_refuses_to_stop_aborts_the_run() -> None:
    # The stop runs in reverse order, so the service that refuses is the
    # last one reached — the one before it is already stopped.
    stubborn = FakeService("stubborn", running=True, stop_ok=False)
    first = FakeService("first", running=True)

    outcome = stop_services([stubborn, first], grace_s=1.0)

    assert outcome.failed == "stubborn"
    assert "did not stop" in outcome.message
    # The service that was already stopped is reported, so the caller
    # can restart it.
    assert outcome.stopped == ("first",)


def test_a_service_that_stays_up_after_its_stop_aborts_the_run() -> None:
    class Stubborn(FakeService):
        def stop(self):  # type: ignore[override]
            self.events.append("stop")
            return __import__("genesis_worker.contracts", fromlist=["StopResult"]).StopResult(
                ok=True, message="stopped"
            )

    svc = Stubborn("stubborn", running=True)
    outcome = stop_services([svc], grace_s=0.1)
    assert outcome.failed == "stubborn"
    assert "still running" in outcome.message


def test_the_restart_runs_in_batches() -> None:
    services = [FakeService(f"s{i}", running=False) for i in range(4)]
    batch_log: list[str] = []

    class Recorder(type(services[0])):
        pass

    for svc in services:
        original_start = svc.start

        def make(svc=svc, original_start=original_start):  # type: ignore[no-untyped-def]
            def start():  # type: ignore[no-untyped-def]
                batch_log.append(f"start:{svc.name}")
                return original_start()

            return start

        svc.start = make()  # type: ignore[method-assign]

    outcome = restart_services(services, batch_size=2)

    assert outcome.restarted == ("s0", "s1", "s2", "s3")
    assert batch_log == ["start:s0", "start:s1", "start:s2", "start:s3"]
    assert not outcome.failures


def test_the_restart_waits_for_each_batch_before_the_next() -> None:
    order: list[str] = []

    class Recording(FakeService):
        def start(self):  # type: ignore[override]
            order.append(f"start:{self.name}")
            return super().start()

        def wait_ready(self, timeout_s: float) -> bool:
            order.append(f"ready:{self.name}")
            return True

    services = [Recording(f"s{i}") for i in range(4)]
    restart_services(services, batch_size=2)

    # The first batch reports ready before the second batch starts.
    assert order == [
        "start:s0",
        "start:s1",
        "ready:s0",
        "ready:s1",
        "start:s2",
        "start:s3",
        "ready:s2",
        "ready:s3",
    ]


def test_a_service_that_fails_to_start_is_recorded_and_the_rest_continue() -> None:
    broken = FakeService("broken", start_ok=False)
    healthy = FakeService("healthy")

    outcome = restart_services([broken, healthy], batch_size=1)

    assert outcome.restarted == ("healthy",)
    assert any("broken" in f for f in outcome.failures)


def test_a_service_that_never_becomes_ready_is_recorded() -> None:
    slow = FakeService("slow", ready=False)

    outcome = restart_services([slow], batch_size=1)

    assert outcome.failures != ()
    assert any("did not become ready" in f for f in outcome.failures)


def test_the_restart_starts_what_it_is_given() -> None:
    """The caller passes the services that were running — the runner filters."""
    running = FakeService("running")
    other = FakeService("other")

    outcome = restart_services([running, other], batch_size=2)

    assert outcome.restarted == ("running", "other")
    assert running.events == ["start", "ready"]
    assert other.events == ["start", "ready"]
