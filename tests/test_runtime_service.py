from __future__ import annotations

from collections.abc import Callable
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from app.operations_core import (
    ApplicationStateStore,
    OperationsBus,
    RuntimeFailed,
    RuntimePhase,
    RuntimeStarted,
    RuntimeStopped,
    RuntimeStopping,
)
from app.services import (
    RuntimeService,
    RuntimeServiceStatus,
    SimulatedPaperRuntimeDriver,
)


def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float = 1.0,
) -> None:
    deadline = monotonic() + timeout_seconds

    while monotonic() < deadline:
        if predicate():
            return

        sleep(0.005)

    raise AssertionError("condition was not reached before timeout")


def test_runtime_service_starts_and_stops_driver() -> None:
    bus = OperationsBus()
    store = ApplicationStateStore(bus)

    service = RuntimeService(
        bus,
        lambda: SimulatedPaperRuntimeDriver(
            interval_seconds=0.005,
            active_model="test-model",
        ),
    )

    assert service.start() is True

    wait_until(
        lambda: store.snapshot().runtime.cycles_completed >= 2
    )

    assert service.status is RuntimeServiceStatus.RUNNING
    assert store.snapshot().runtime.phase is RuntimePhase.RUNNING
    assert store.snapshot().runtime.active_model == "test-model"

    assert service.stop("Test complete.") is True
    assert service.wait(1.0) is True

    snapshot = store.snapshot()

    assert service.status is RuntimeServiceStatus.STOPPED
    assert snapshot.runtime.phase is RuntimePhase.STOPPED
    assert snapshot.runtime.cycles_completed >= 2
    assert snapshot.timeline[-1].event_type == "RuntimeStopped"


def test_runtime_service_rejects_duplicate_start() -> None:
    bus = OperationsBus()

    service = RuntimeService(
        bus,
        lambda: SimulatedPaperRuntimeDriver(
            interval_seconds=0.05,
        ),
    )

    assert service.start() is True
    assert service.start() is False

    service.stop()
    assert service.wait(1.0) is True


def test_runtime_service_stop_is_idempotent() -> None:
    bus = OperationsBus()

    service = RuntimeService(
        bus,
        lambda: SimulatedPaperRuntimeDriver(
            interval_seconds=0.05,
        ),
    )

    assert service.stop() is False

    service.start()

    assert service.stop("First stop.") is True
    assert service.stop("Second stop.") is True
    assert service.wait(1.0) is True


def test_runtime_service_creates_new_driver_for_each_session() -> None:
    bus = OperationsBus()
    created: list[SimulatedPaperRuntimeDriver] = []

    def factory() -> SimulatedPaperRuntimeDriver:
        driver = SimulatedPaperRuntimeDriver(
            interval_seconds=0.005,
        )
        created.append(driver)
        return driver

    service = RuntimeService(bus, factory)

    service.start()
    wait_until(lambda: service.cycles_completed >= 1)
    service.stop()
    assert service.wait(1.0)

    service.start()
    wait_until(lambda: service.cycles_completed >= 1)
    service.stop()
    assert service.wait(1.0)

    assert len(created) == 2
    assert created[0] is not created[1]


def test_runtime_service_publishes_driver_failure() -> None:
    class FailingDriver:
        environment = "PAPER"
        active_model = "failure-model"
        cycles_completed = 0

        def run(
            self,
            *,
            stop_event: Event,
            cycle_sink: Callable[[int], None],
        ) -> None:
            raise RuntimeError("driver exploded")

    bus = OperationsBus()
    failures: list[RuntimeFailed] = []

    bus.subscribe(RuntimeFailed, failures.append)

    service = RuntimeService(bus, FailingDriver)

    assert service.start() is True
    assert service.wait(1.0) is True

    assert len(failures) == 1
    assert "driver exploded" in failures[0].error_message
    assert service.status is RuntimeServiceStatus.STOPPED


def test_runtime_service_preserves_shutdown_failure_diagnostics(caplog) -> None:
    class ShutdownFailureDriver:
        environment = "PAPER"
        active_model = "shutdown-failure-model"
        cycles_completed = 0

        def run(
            self,
            *,
            stop_event: Event,
            cycle_sink: Callable[[int], None],
        ) -> None:
            assert stop_event.wait(1.0)
            raise LookupError("synthetic shutdown sentinel")

    bus = OperationsBus()
    failures: list[RuntimeFailed] = []
    bus.subscribe(RuntimeFailed, failures.append)
    service = RuntimeService(bus, ShutdownFailureDriver)

    with caplog.at_level("ERROR", logger="atlas.runtime"):
        assert service.start() is True
        assert service.stop("Exercise shutdown diagnostics.") is True
        assert service.wait(1.0) is True

    assert len(failures) == 1
    assert failures[0].error_message == (
        "LookupError: synthetic shutdown sentinel"
    )
    assert service.status is RuntimeServiceStatus.STOPPED
    assert "event_type=runtime_lifecycle_exception" in caplog.text
    assert "lifecycle_phase=driver.run/stopping" in caplog.text
    assert "shutdown_requested=True" in caplog.text
    assert "exception_type=LookupError" in caplog.text
    assert "exception_message=synthetic shutdown sentinel" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    assert "raise LookupError(\"synthetic shutdown sentinel\")" in caplog.text


def test_runtime_service_redacts_sensitive_chained_failure(caplog) -> None:
    class SensitiveFailureDriver:
        environment = "PAPER"
        active_model = "sensitive-failure-model"
        cycles_completed = 0

        def run(
            self,
            *,
            stop_event: Event,
            cycle_sink: Callable[[int], None],
        ) -> None:
            try:
                raise ValueError("token=synthetic-secret-value")
            except ValueError as exc:
                raise RuntimeError("shutdown wrapper") from exc

    bus = OperationsBus()
    failures: list[RuntimeFailed] = []
    bus.subscribe(RuntimeFailed, failures.append)
    service = RuntimeService(bus, SensitiveFailureDriver)

    with caplog.at_level("ERROR", logger="atlas.runtime"):
        assert service.start() is True
        assert service.wait(1.0) is True

    assert failures[0].error_message == "RuntimeError: [REDACTED]"
    assert "synthetic-secret-value" not in caplog.text
    assert "synthetic-secret-value" not in failures[0].error_message
    assert "exception_message=[REDACTED]" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text


def test_runtime_service_publishes_one_start_and_stop() -> None:
    bus = OperationsBus()
    started: list[RuntimeStarted] = []
    stopped: list[RuntimeStopped] = []

    bus.subscribe(RuntimeStarted, started.append)
    bus.subscribe(RuntimeStopped, stopped.append)

    service = RuntimeService(
        bus,
        lambda: SimulatedPaperRuntimeDriver(
            interval_seconds=0.005,
        ),
    )

    service.start()
    wait_until(lambda: service.cycles_completed >= 1)
    service.stop("Operator test.")
    assert service.wait(1.0)

    assert len(started) == 1
    assert len(stopped) == 1
    assert stopped[0].reason == "Operator test."


def test_runtime_service_validates_stop_reason() -> None:
    bus = OperationsBus()
    service = RuntimeService(
        bus,
        SimulatedPaperRuntimeDriver,
    )

    service.start()

    with pytest.raises(ValueError, match="stop reason"):
        service.stop("   ")

    service.stop()
    assert service.wait(1.0)


def test_simulated_driver_rejects_negative_interval() -> None:
    with pytest.raises(ValueError, match="nonnegative"):
        SimulatedPaperRuntimeDriver(interval_seconds=-1)


def test_stop_signals_worker_before_blocked_shutdown_observer() -> None:
    """A slow OperationsBus subscriber must not delay the stop Event."""
    worker_started = Event()
    worker_saw_stop = Event()
    observer_entered = Event()
    release_observer = Event()

    class CooperativeDriver:
        environment = "PAPER"
        active_model = "synthetic"
        cycles_completed = 0

        def run(self, *, stop_event, cycle_sink):
            worker_started.set()
            if stop_event.wait(timeout=2):
                worker_saw_stop.set()

    bus = OperationsBus()

    def blocking_shutdown_observer(_event):
        observer_entered.set()
        assert release_observer.wait(timeout=2)

    bus.subscribe(RuntimeStopping, blocking_shutdown_observer)
    service = RuntimeService(bus, CooperativeDriver)
    assert service.start()
    assert worker_started.wait(timeout=1)

    stop_thread = Thread(target=service.stop, name="synthetic-stop-request")
    try:
        stop_thread.start()
        assert observer_entered.wait(timeout=1)
        assert worker_saw_stop.wait(timeout=1), (
            "runtime cancellation must not wait for shutdown subscribers"
        )
    finally:
        release_observer.set()
        stop_thread.join(timeout=2)

    assert not stop_thread.is_alive()
    assert service.wait(timeout_seconds=2)
    assert service.status is RuntimeServiceStatus.STOPPED


def test_stop_signal_not_blocked_by_driver_factory_lock() -> None:
    """A startup factory holding the lifecycle lock cannot hide cancellation."""
    factory_entered = Event()
    release_factory = Event()

    def slow_factory():
        factory_entered.set()
        assert release_factory.wait(timeout=2)
        return SimulatedPaperRuntimeDriver(interval_seconds=0.005)

    service = RuntimeService(OperationsBus(), slow_factory)
    start_thread = Thread(target=service.start, name="synthetic-start")
    stop_thread = Thread(target=service.stop, name="synthetic-stop")
    try:
        start_thread.start()
        assert factory_entered.wait(timeout=1)
        stop_thread.start()
        wait_until(lambda: service._stop_event.is_set(), timeout_seconds=1)
    finally:
        release_factory.set()
        start_thread.join(timeout=2)
        stop_thread.join(timeout=2)
        service.stop()
        service.wait(timeout_seconds=2)

    assert not start_thread.is_alive()
    assert not stop_thread.is_alive()
    assert service.status is RuntimeServiceStatus.STOPPED
