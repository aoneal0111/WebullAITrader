from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.order_placement import OrderPlacementDecision
from app.entry_opportunity_value import (
    EntryOpportunityValueRuntimeObserver, EntryOpportunityValueService,
)
from tests.test_support.session_clock import (
    create_session_paper_composition as create_paper_trading_command_composition,
)
from app.strategies.warrior_momentum.autonomous_paper import (
    AutonomousPaperExecutionBridge,
    PaperEntryAuthorizationReason,
)
from app.strategies.warrior_momentum.forward_models import (
    CaptureRecordType,
    FloatProvenance,
    PaperAccountContext,
    PointInTimeObservation,
)
from app.strategies.warrior_momentum.forward_queue import ForwardCaptureWriter
from app.strategies.warrior_momentum.forward_runtime import (
    WarriorForwardCaptureService,
)
import app.strategies.warrior_momentum.forward_runtime as forward_runtime_module
from app.strategies.warrior_momentum.forward_store import ForwardCaptureStore
from app.strategies.warrior_momentum.models import MinuteBar
from app.momentum_scanner.models import (
    AssetClass,
    CatalystStatus,
    CatalystType,
    ScannerObservation,
)


PAPER_AT = datetime(2026, 8, 10, 14, 50, tzinfo=UTC)


@dataclass(frozen=True)
class Signal:
    symbol: str = "XYZ"
    entry_trigger: Decimal = Decimal("10")
    lifecycle_id: str = "entry-ready-1"


class _FactoryFailure:
    def create_placement_request(self, _command):
        raise ValueError("deliberate")


class _PlacementService:
    def __init__(self, decision: OrderPlacementDecision):
        self.decision = decision
        self.calls = 0

    def place_order(self, _request):
        self.calls += 1
        return SimpleNamespace(
            success=self.decision is OrderPlacementDecision.SUCCESS,
            decision=self.decision,
            broker_order_id="paper-1" if self.decision is OrderPlacementDecision.SUCCESS else "",
        )


class _Factory:
    def create_placement_request(self, command):
        return command


def _bridge(*, decision=OrderPlacementDecision.SUCCESS, **changes):
    service = _PlacementService(decision)
    values = dict(
        trading_service=service,
        order_command_factory=_Factory(),
        order_book=None,
    )
    values.update(changes)
    return AutonomousPaperExecutionBridge(**values), service


@pytest.mark.parametrize(
    ("changes", "reason"),
    (
        ({"enabled": False}, PaperEntryAuthorizationReason.PAPER_DISABLED),
        ({"mode": "LIVE"}, PaperEntryAuthorizationReason.ENVIRONMENT_MISMATCH),
    ),
)
def test_enablement_and_environment_refusals_are_explicit(changes, reason):
    bridge, service = _bridge(**changes)
    decision = bridge.submit_entry_decision(Signal(), 100, Decimal("50"))
    assert not decision.authorized and decision.reason is reason
    assert not decision.order_constructed and not decision.submission_attempted
    assert service.calls == 0


def test_reconciliation_readiness_refusal_is_explicit():
    bridge, service = _bridge()
    bridge.begin_reconciliation()
    decision = bridge.submit_entry_decision(Signal(), 100, Decimal("50"))
    assert decision.reason is PaperEntryAuthorizationReason.BROKER_NOT_READY
    assert service.calls == 0


def test_working_order_and_position_refusals_are_distinct():
    composition = create_paper_trading_command_composition(at=PAPER_AT)
    bridge = AutonomousPaperExecutionBridge(
        composition.trading_service,
        composition.order_command_factory,
        order_book=composition.order_book,
    )
    try:
        assert bridge.submit_entry(Signal(), 100, Decimal("50"))
        decision = bridge.submit_entry_decision(Signal(), 100, Decimal("50"))
        assert decision.reason is PaperEntryAuthorizationReason.WORKING_ORDER_EXISTS
    finally:
        composition.close()

    positioned, service = _bridge()
    positioned._active_by_symbol["XYZ"] = "authoritative-position"
    decision = positioned.submit_entry_decision(Signal(), 100, Decimal("50"))
    assert decision.reason is PaperEntryAuthorizationReason.POSITION_EXISTS
    assert service.calls == 0


def test_invalid_quantity_and_order_construction_failure_are_explicit():
    bridge, service = _bridge()
    invalid = bridge.submit_entry_decision(Signal(), 0, Decimal("50"))
    assert invalid.reason is PaperEntryAuthorizationReason.INVALID_QUANTITY
    assert service.calls == 0

    broken = AutonomousPaperExecutionBridge(_PlacementService(
        OrderPlacementDecision.SUCCESS,
    ), _FactoryFailure(), order_book=None)
    decision = broken.submit_entry_decision(Signal(), 100, Decimal("50"))
    assert decision.reason is PaperEntryAuthorizationReason.ORDER_CONSTRUCTION_FAILED
    assert not decision.submission_attempted


@pytest.mark.parametrize(
    ("placement", "reason"),
    (
        (OrderPlacementDecision.DISABLED, PaperEntryAuthorizationReason.ORDER_PLACEMENT_DISABLED),
        (OrderPlacementDecision.SESSION_INVALID, PaperEntryAuthorizationReason.SESSION_BLOCKED),
        (OrderPlacementDecision.GATEWAY_FAILURE, PaperEntryAuthorizationReason.GATEWAY_FAILURE),
        (OrderPlacementDecision.ORDER_REJECTED, PaperEntryAuthorizationReason.ORDER_REJECTED),
    ),
)
def test_placement_runtime_refusals_retain_exact_reason(placement, reason):
    bridge, service = _bridge(decision=placement)
    decision = bridge.submit_entry_decision(Signal(), 100, Decimal("50"))
    assert decision.reason is reason
    assert decision.order_constructed and decision.submission_attempted
    assert decision.placement_decision == placement.value
    assert service.calls == 1


def _bar(index: int, open_: str, high: str, low: str, close: str, volume="100"):
    at = datetime(2026, 8, 10, 14, 30, tzinfo=UTC) + timedelta(minutes=index)
    return MinuteBar("XYZ", at, *(Decimal(value) for value in (
        open_, high, low, close, volume,
    )))


def _observation():
    at = datetime(2026, 8, 10, 14, 50, tzinfo=UTC)
    market = ScannerObservation(
        "XYZ", at, Decimal("10.20"), Decimal("8"), Decimal("1000000"),
        Decimal("100000"), Decimal("6000000"), Decimal("10.18"),
        Decimal("10.22"), CatalystType.EARNINGS, "earnings", True, False,
        AssetClass.STOCK, CatalystStatus.TRUE,
    )
    bars = (
        _bar(0, "9.7", "9.9", "9.6", "9.8"),
        _bar(1, "9.8", "10", "9.75", "9.9"),
        _bar(2, "9.9", "9.99", "9.8", "9.92"),
        _bar(3, "9.92", "10", "9.85", "9.95"),
        _bar(4, "9.96", "10.2", "9.94", "10.10", "300"),
    )
    return PointInTimeObservation(
        market, "REGULAR", bars,
        float_provenance=FloatProvenance.MARKET_CAP_PRICE_PROXY,
        quote_observed_at=at, quote_freshness_seconds=Decimal("0"),
        last_price_observed_at=at, last_price_freshness_seconds=Decimal("0"),
    )


def test_authorization_result_is_appended_without_changing_submission(tmp_path):
    store = ForwardCaptureStore(tmp_path / "capture.sqlite3")
    writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
    composition = create_paper_trading_command_composition(at=PAPER_AT)
    bridge = AutonomousPaperExecutionBridge(
        composition.trading_service,
        composition.order_command_factory,
        order_book=composition.order_book,
    )
    service = WarriorForwardCaptureService(
        store, writer, paper_entry_submitter=bridge.submit_entry_decision,
    )
    try:
        _, signal = service.observe(
            _observation(),
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
            ),
        )
        writer.flush()
        assert signal is not None
        records = store.records(
            record_type=CaptureRecordType.EXECUTION_GATE_DECISION,
        )
        assert len(records) == 1
        assert records[0].payload["result"] == "AUTHORIZED"
        assert records[0].payload["submission_attempted"] is True
        assert len(composition.order_book.open_orders()) == 1

        # A duplicate observation is blocked by the already-owned lifecycle.
        # Its observation-only diagnostic must not relabel that fact as a risk
        # rejection or imply a second submission attempt.
        _, duplicate = service.observe(
            _observation(),
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
            ),
        )
        writer.flush()
        assert duplicate is None
        records = store.records(
            record_type=CaptureRecordType.EXECUTION_GATE_DECISION,
        )
        assert [record.payload["final_reason"] for record in records] == [
            "AUTHORIZED", "WORKING_ORDER_EXISTS",
        ]
        assert records[-1].payload["submission_attempted"] is False
        gates = records[-1].payload["gates"]
        assert [gate for gate in gates if gate["gate"] == "existing_execution_owner"] == [{
            "gate": "existing_execution_owner",
            "passed": False,
            "observed": "WORKING_ORDER_EXISTS",
            "required": "CLEAR",
        }]
        assert [gate for gate in gates if gate["gate"] == "prebridge_stage"] == [{
            "gate": "prebridge_stage",
            "passed": False,
            "observed": "CLEAR_LIFECYCLE",
            "required": "BRIDGE_REACHED",
        }]
        assert len(composition.order_book.open_orders()) == 1
    finally:
        writer.close()
        composition.close()


def test_entry_value_callback_success_or_failure_cannot_change_submission(tmp_path):
    def run(name, observer):
        store = ForwardCaptureStore(tmp_path / f"{name}.sqlite3")
        writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
        submitted = []

        def submit(signal, shares, risk_dollars):
            submitted.append((
                signal.symbol, signal.entry_trigger, signal.stop_price,
                shares, risk_dollars,
            ))
            return True

        service = WarriorForwardCaptureService(
            store, writer, paper_entry_submitter=submit,
            entry_value_observer=observer,
        )
        try:
            _candidate, signal = service.observe(
                _observation(),
                account=PaperAccountContext(
                    Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
                ),
            )
            return signal, tuple(submitted)
        finally:
            writer.close()

    observed = []
    baseline = run("disabled", None)
    enabled = run(
        "enabled", lambda **facts: observed.append(facts),
    )
    failing = run(
        "failing", lambda **_facts: (_ for _ in ()).throw(
            OSError("EOV persistence unavailable")
        ),
    )

    assert baseline == enabled == failing
    assert baseline[0] is not None
    assert len(baseline[1]) == 1
    assert len(observed) == 1
    assert observed[0]["planned_quantity"] == baseline[1][0][3]
    assert observed[0]["decision_state"] == "ENTRY_AUTHORIZATION_ACCEPTED"


def test_non_actionable_wide_spread_cannot_become_eov_authority(tmp_path):
    store = ForwardCaptureStore(tmp_path / "no-trade.sqlite3")
    writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
    observations = []
    submissions = []
    service = WarriorForwardCaptureService(
        store, writer,
        paper_entry_submitter=lambda *_args: submissions.append(True) or True,
        entry_value_observer=lambda **facts: observations.append(facts),
    )
    original = _observation()
    wide = replace(
        original,
        observation=replace(
            original.observation, bid=Decimal("9"), ask=Decimal("11"),
        ),
    )
    try:
        _candidate, signal = service.observe(
            wide,
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
            ),
        )
        assert signal is None
        assert submissions == []
        assert observations == []
    finally:
        writer.close()


def test_real_warrior_boundary_emits_one_off_thread_eov_observation(tmp_path):
    class Store:
        def __init__(self):
            self.items = []

        def append(self, item):
            self.items.append(item)

        def close(self):
            pass

    eov_store = Store()
    eov = EntryOpportunityValueRuntimeObserver(
        enabled=True, environment="PAPER", path=tmp_path / "eov.jsonl",
        clock=lambda: PAPER_AT,
        store_factory=lambda _path: eov_store,
        service_factory=EntryOpportunityValueService,
    )
    eov.start("PAPER")
    store = ForwardCaptureStore(tmp_path / "warrior.sqlite3")
    writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
    service = WarriorForwardCaptureService(
        store, writer,
        paper_entry_submitter=lambda *_args: True,
        entry_value_observer=eov.observe_decision,
    )
    try:
        _candidate, signal = service.observe(
            _observation(),
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
            ),
        )
        assert signal is not None
        assert eov.close(timeout_seconds=2)
        assert len(eov_store.items) == 1
        observation = eov_store.items[0]
        assert observation.context.bid == _observation().observation.bid
        assert observation.context.ask == _observation().observation.ask
        assert observation.context.lifecycle_id
        assert observation.execution_authorized is False
    finally:
        writer.close()
        eov.close(timeout_seconds=2)


def test_eov_on_off_and_persistence_failure_preserve_paper_event_semantics(tmp_path):
    class Store:
        def __init__(self, *, failing=False):
            self.failing = failing

        def append(self, _item):
            if self.failing:
                raise OSError("research persistence unavailable")

        def close(self):
            pass

    def run(name, *, eov_enabled, persistence_fails=False):
        events = []
        paper = create_paper_trading_command_composition(
            at=PAPER_AT, event_sink=events.append,
        )
        bridge = AutonomousPaperExecutionBridge(
            paper.trading_service, paper.order_command_factory,
            order_book=paper.order_book,
        )
        eov = EntryOpportunityValueRuntimeObserver(
            enabled=eov_enabled, environment="PAPER",
            path=tmp_path / f"{name}.jsonl", clock=lambda: PAPER_AT,
            store_factory=lambda _path: Store(failing=persistence_fails),
            service_factory=EntryOpportunityValueService,
        )
        eov.start("PAPER")
        capture_store = ForwardCaptureStore(tmp_path / f"{name}.sqlite3")
        writer = ForwardCaptureWriter(capture_store, flush_interval_seconds=0.01)
        service = WarriorForwardCaptureService(
            capture_store, writer,
            paper_entry_submitter=bridge.submit_entry_decision,
            entry_value_observer=eov.observe_decision,
        )
        try:
            _candidate, signal = service.observe(
                _observation(),
                account=PaperAccountContext(
                    Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
                ),
            )
            assert signal is not None
            assert eov.close(timeout_seconds=2)
            order = paper.order_book.history()[0]
            request = order.request
            return (
                request.symbol, request.side.value, request.order_type.value,
                request.quantity, request.limit_price,
                request.structural_stop_price, request.time_in_force.value,
                request.strategy_lifecycle_id,
                tuple((event.sequence, event.event_type) for event in events),
                order.status.value,
            ), eov.metrics()
        finally:
            writer.close()
            eov.close(timeout_seconds=2)
            paper.close()

    disabled, disabled_metrics = run("disabled-real", eov_enabled=False)
    enabled, enabled_metrics = run("enabled-real", eov_enabled=True)
    failing, failing_metrics = run(
        "failing-real", eov_enabled=True, persistence_fails=True,
    )
    assert disabled == enabled == failing
    assert disabled_metrics.accepted == 0
    assert enabled_metrics.completed == 1 and enabled_metrics.failed == 0
    assert failing_metrics.completed == 0 and failing_metrics.failed == 1


def test_working_order_suppression_is_observed_but_remains_refused(tmp_path):
    paper = create_paper_trading_command_composition(at=PAPER_AT)
    bridge = AutonomousPaperExecutionBridge(
        paper.trading_service, paper.order_command_factory,
        order_book=paper.order_book,
    )
    assert bridge.submit_entry_decision(
        Signal(lifecycle_id="existing-working"), 100, Decimal("50"),
    ).authorized
    observed = []
    store = ForwardCaptureStore(tmp_path / "working-suppression.sqlite3")
    writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
    service = WarriorForwardCaptureService(
        store, writer,
        paper_entry_submitter=bridge.submit_entry_decision,
        entry_value_observer=lambda **facts: observed.append(facts),
    )
    try:
        _candidate, signal = service.observe(
            _observation(),
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
            ),
        )
        assert signal is None
        assert len(paper.order_book.open_orders()) == 1
        assert len(observed) == 1
        assert observed[0]["decision_state"] == "WORKING_ORDER_EXISTS"
        assert observed[0]["planned_quantity"] > 0
    finally:
        writer.close()
        paper.close()


def test_allowlist_refusal_retains_the_exact_failed_gate(tmp_path):
    store = ForwardCaptureStore(tmp_path / "allowlist.sqlite3")
    writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
    submitted = []
    service = WarriorForwardCaptureService(
        store, writer,
        paper_entry_submitter=lambda *_args: submitted.append(True) or True,
    )
    try:
        _, signal = service.observe(
            _observation(),
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"AAPL"}),
            ),
        )
        writer.flush()
        assert signal is None
        blocked = tuple(
            record.payload
            for record in store.records(record_type=CaptureRecordType.STATE_TRANSITION)
            if record.payload.get("to") == "ENTRY_BLOCKED"
        )
        assert blocked[-1]["reason_codes"] == ["EXECUTION_NOT_ALLOWED"]
        assert blocked[-1]["blocking_gates"] == [{
            "gate": "paper_symbol_authorization",
            "limit": "STATIC_ALLOWLIST",
            "observed": "NONE",
            "passed": False,
        }]
        decisions = store.records(
            record_type=CaptureRecordType.EXECUTION_GATE_DECISION,
        )
        assert len(decisions) == 1
        assert decisions[0].payload["final_reason"] == "SYMBOL_NOT_ALLOWED"
        assert decisions[0].payload["result"] == "REFUSED"
        assert not submitted
    finally:
        writer.close()


def test_diagnostic_serialization_failure_cannot_change_authorization(
    tmp_path, monkeypatch,
):
    store = ForwardCaptureStore(tmp_path / "isolated.sqlite3")
    writer = ForwardCaptureWriter(store, flush_interval_seconds=0.01)
    composition = create_paper_trading_command_composition(at=PAPER_AT)
    bridge = AutonomousPaperExecutionBridge(
        composition.trading_service,
        composition.order_command_factory,
        order_book=composition.order_book,
    )
    service = WarriorForwardCaptureService(
        store, writer, paper_entry_submitter=bridge.submit_entry_decision,
    )
    monkeypatch.setattr(
        forward_runtime_module,
        "_execution_gate_record",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("diagnostic failure")),
    )
    try:
        _, signal = service.observe(
            _observation(),
            account=PaperAccountContext(
                Decimal("50000"), Decimal("25000"), frozenset({"XYZ"}),
            ),
        )
        assert signal is not None
        assert len(composition.order_book.open_orders()) == 1
    finally:
        writer.close()
        composition.close()
