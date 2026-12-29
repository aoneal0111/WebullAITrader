"""Paper-only adapters for order placement and cancellation."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import RLock, local
from time import perf_counter

from app.momentum_scanner import AssetClass
from app.market_data.models import (
    MarketEvent,
    MarketEventType,
    QuotePayload,
)
from app.operations.runtime import (
    PaperRuntimeEvent,
    RuntimeDecision,
    RuntimeEventSink,
    RuntimeHealthUpdate,
)
from app.operations_core import OperationsOrder
from app.order_cancellation import (
    BrokerOrderCancellationAcknowledgement,
    OrderCancellationRequest,
)
from app.order_placement import (
    BrokerOrderAcknowledgement,
    NormalizedOrderStatus,
    OrderPlacementRequest,
)
from app.paper_trading.order_book import (
    DuplicateOrderError,
    OrderNotFoundError,
    PaperOrderBook,
)
from app.paper_trading.entry_exposure import PaperEntryExposureLimits
from app.paper_trading.entry_depth import EntryDepthBook, reserved_entry_quantity
from app.paper_trading.execution_engine import (
    ExecutionReport,
    PaperExecutionEngine,
)
from app.paper_trading.journal import append_event
from app.paper_trading.matching_engine import MarketQuote
from app.performance_diagnostics import performance_diagnostics
from app.paper_trading.models import (
    JournalEventType,
    PaperFill,
    PaperJournal,
)
from app.paper_trading.order_models import (
    OrderRequest as PaperOrderRequest,
    OrderSide as PaperOrderSide,
    OrderStatus as PaperOrderStatus,
    OrderTerminalReason,
    OrderType as PaperOrderType,
    PaperOrder,
    TimeInForce as PaperTimeInForce,
)
from app.paper_trading.orders import (
    InvalidOrderTransitionError,
    accept_order,
    cancel_order as transition_cancel_order,
    create_order,
    expire_order as transition_expire_order,
)
from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_gateway.pr163_operational_dispatch_barrier import (
    UnissuedOperationalMutationBarrier,
)
from app.paper_gateway.order_validity import temporal_terminal_reason, regular_close_entry_window
from app.performance_diagnostics import performance_diagnostics


Clock = Callable[[], datetime]
PositionAverageCostSource = Callable[[str], Decimal | None]
PositionQuantitySource = Callable[[str], Decimal]
DEFAULT_MAXIMUM_PROCESSING_AGE_SECONDS = Decimal("5")
_LOGGER = logging.getLogger("atlas.paper_gateway")


class PaperDurabilityError(RuntimeError):
    """The PAPER authority is fail-closed after an authoritative write fails."""


def utc_now() -> datetime:
    return datetime.now(UTC)


class PaperOrderGateway:
    """Paper-only command, matching, journal, and runtime-event authority."""

    def __init__(
        self,
        order_book: PaperOrderBook,
        *,
        execution_engine: PaperExecutionEngine | None = None,
        event_sink: RuntimeEventSink | None = None,
        position_average_cost_source: (
            PositionAverageCostSource | None
        ) = None,
        position_quantity_source: PositionQuantitySource | None = None,
        clock: Clock = utc_now,
        source: str = "desktop-paper-execution",
        durable_store: DurablePaperExecutionStore | None = None,
        order_mutations_enabled: bool = True,
        operational_recovery: bool = False,
        operational_dispatch_barrier: UnissuedOperationalMutationBarrier | None = None,
        entry_exposure_limits: PaperEntryExposureLimits | None = None,
        maximum_processing_age_seconds: Decimal = (
            DEFAULT_MAXIMUM_PROCESSING_AGE_SECONDS
        ),
    ) -> None:
        # Operational recovery is never permitted through a direct gateway
        # constructor, even if it bypasses desktop/command composition.
        # The legacy standalone simulator remains a separate test pathway.
        if operational_recovery is not False:
            raise RuntimeError("PR163_OPERATIONAL_GATEWAY_MUTATION_LEASE_NOT_AUTHORIZED")
        if not isinstance(order_book, PaperOrderBook):
            raise TypeError("order_book must be PaperOrderBook")
        if execution_engine is not None and (
            execution_engine.order_book is not order_book
        ):
            raise ValueError(
                "execution_engine must own the supplied order_book"
            )
        if event_sink is not None and not callable(event_sink):
            raise TypeError("event_sink must be callable or None")
        if (
            position_average_cost_source is not None
            and not callable(position_average_cost_source)
        ):
            raise TypeError(
                "position_average_cost_source must be callable or None"
            )
        if (
            position_quantity_source is not None
            and not callable(position_quantity_source)
        ):
            raise TypeError(
                "position_quantity_source must be callable or None"
            )
        if not callable(clock):
            raise TypeError("clock must be callable")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be non-empty text")
        if maximum_processing_age_seconds < 0:
            raise ValueError("maximum processing age cannot be negative")

        if entry_exposure_limits is not None and not isinstance(entry_exposure_limits, PaperEntryExposureLimits):
            raise TypeError("entry_exposure_limits must be PaperEntryExposureLimits or None")
        self._entry_exposure_limits = entry_exposure_limits
        fraction = (entry_exposure_limits.displayed_depth_participation_fraction
                    if entry_exposure_limits is not None else None)
        self._entry_depth = EntryDepthBook(fraction) if fraction is not None else None
        self._order_book = order_book
        self._execution_engine = (
            execution_engine
            if execution_engine is not None
            else PaperExecutionEngine(order_book)
        )
        self._event_sink = event_sink
        self._position_average_cost_source = (
            position_average_cost_source
        )
        self._position_quantity_source = position_quantity_source
        self._clock = clock
        self._source = source.strip()
        if not isinstance(order_mutations_enabled, bool):
            raise TypeError("order_mutations_enabled must be bool")
        # Defence in depth: direct gateway construction must never bypass
        # the command-composition inspection firewall.
        if (order_mutations_enabled and durable_store is not None
            and getattr(durable_store, "read_only", False) is True):
            raise RuntimeError("READ_ONLY_PAPER_STORE_CANNOT_MUTATE_GATEWAY")
        if (operational_dispatch_barrier is not None
            and type(operational_dispatch_barrier) is not UnissuedOperationalMutationBarrier):
            raise TypeError("PR163_ONLY_UNISSUED_OPERATIONAL_BARRIER_SUPPORTED")
        # Reject a denied durable startup BEFORE loading history, firing
        # event callbacks, or reconciling restored orders. An unissued
        # barrier can never grant startup mutation authority.
        if (operational_dispatch_barrier is not None
            and durable_store is not None and order_mutations_enabled):
            raise RuntimeError("PR163_DURABLE_STARTUP_DISPATCH_LEASE_NOT_ISSUED")
        # This is a denial-only integration seam until a trusted, durable
        # lease authority exists. No diagnostic/simulation is wired here.
        self._operational_dispatch_barrier = operational_dispatch_barrier
        self._order_mutations_enabled = order_mutations_enabled
        self._dispatch_revoked = False
        self._durable_store = durable_store
        self._maximum_processing_age_seconds = Decimal(
            maximum_processing_age_seconds
        )
        self._sequence = 0
        self._journal = PaperJournal()
        self._lock = RLock()
        self._mutation_context = local()
        self._pending_events: deque[PaperRuntimeEvent] = deque()
        self._dispatching_events = False
        self._durability_error: Exception | None = None
        self._stale_market_event_count = 0
        if self._durable_store is not None:
            restored_events = self._durable_store.events()
            for restored in self._durable_store.orders():
                self._order_book.restore(restored)
            # Event identifiers are global to the durable table even though
            # trading-state replay remains isolated to the active campaign.
            self._sequence = self._durable_store.event_sequence_watermark
            # Inspection-only recovery must never invoke subscriber callbacks
            # while replaying persisted evidence. A callback could issue
            # commands or mutate unrelated state despite a read-only store.
            if (self._event_sink is not None
                and self._order_mutations_enabled
                and self._operational_dispatch_barrier is None):
                for event in restored_events:
                    self._event_sink(event)
            # Startup validity reconciliation is part of gateway construction,
            # before the command graph can expose matching or autonomous entry.
            if self._order_mutations_enabled:
                self.reconcile_temporal_validity()

    @property
    def order_mutations_enabled(self) -> bool:
        """Expose effective command availability, including terminal shutdown."""
        with self._lock:
            return self._order_mutations_enabled and not self._dispatch_revoked

    def revoke_dispatch(self) -> None:
        """Irreversibly close this gateway instance to new local mutations.

        Serialize revocation with the full mutation body. A mutation already
        holding the local gateway lock may finish; after revocation returns,
        no new placement, cancellation, matching or recovery body may enter.
        This is not an operational lease issuer or a cross-process grant.
        """
        with self._lock:
            self._dispatch_revoked = True

    @property
    def order_book(self) -> PaperOrderBook:
        return self._order_book

    @contextmanager
    def controller_reconciliation(self, account_id: str, *, campaign_id: str | None = None):
        """Hold the PAPER mutation lock while reconciling a durable account.

        Callers may update controller bookkeeping, never call the broker or
        emit callbacks inside this scope. The controller does not hold its
        database transaction while entering this scope.
        """
        with self._lock:
            if self._dispatch_revoked:
                raise RuntimeError("PAPER_GATEWAY_DISPATCH_REVOKED")
            self._require_durability()
            if self._durable_store is None or self._durable_store.account_id != account_id:
                raise ValueError("Controller requires the matching durable PAPER account")
            if campaign_id is not None and self._durable_store.active_campaign_id != campaign_id:
                raise ValueError("Controller campaign changed; restart and reconcile required")
            yield self._order_book.history()

    @property
    def paper_campaign_id(self) -> str | None:
        return None if self._durable_store is None else self._durable_store.active_campaign_id

    @property
    def entry_exposure_limits(self) -> PaperEntryExposureLimits | None:
        return self._entry_exposure_limits

    @property
    def execution_engine(self) -> PaperExecutionEngine:
        return self._execution_engine

    @property
    def journal(self) -> PaperJournal:
        with self._lock:
            return self._journal

    @property
    def durability_failed(self) -> bool:
        with self._lock:
            return self._durability_error is not None

    def entry_quantity_cap(self, symbol: str) -> int | None:
        """Read-only sizing preview; final BUY admission repeats under mutation lock."""
        with self._lock:
            if self._entry_depth is None:
                return None
            budget = self._entry_depth.budget(symbol, self._now())
            if budget.reason is not None:
                return 0
            reserved = reserved_entry_quantity(self._order_book.history(), symbol)
            if reserved is None:
                return 0
            return max(0, int(Decimal(budget.shares) - reserved))

    def _check_entry_depth(self, candidate, history, at):
        if self._entry_depth is None:
            return None, {}
        budget = self._entry_depth.budget(candidate.symbol, at)
        if budget.reason is not None:
            return budget.reason, {}
        reserved = reserved_entry_quantity(history, candidate.symbol)
        if reserved is None:
            return "PAPER_ENTRY_DEPTH_RESERVATION_UNVERIFIED", {}
        if reserved + candidate.quantity > Decimal(budget.shares):
            return "PAPER_ENTRY_DEPTH_QUANTITY_LIMIT", {}
        return None, {**budget.metadata(), "controlled_depth_reserved_quantity": str(reserved),
                      "controlled_depth_participation_fraction": str(self._entry_depth.fraction)}

    def precheck_entry_exposure(self, request: OrderPlacementRequest) -> str | None:
        """Avoid spending trial attempts on already-reserved exposure.

        This read-only preview grants no placement authority; the full check
        is repeated after final dispatch enters the mutation lock.
        """
        with self._lock:
            if self._entry_exposure_limits is None or request.order.side.value != "BUY":
                return None
            if self._entry_exposure_limits.regular_close_entry_buffer_seconds:
                reason, _ = regular_close_entry_window(
                    self._now(), self._entry_exposure_limits.regular_close_entry_buffer_seconds)
                if reason is not None:
                    return reason
            order = request.order
            try:
                candidate = PaperOrderRequest(
                    symbol=order.symbol, asset_class=AssetClass.STOCK,
                    side=PaperOrderSide.BUY, order_type=PaperOrderType(order.order_type.value),
                    quantity=order.quantity, limit_price=order.limit_price,
                    stop_price=order.stop_price, time_in_force=PaperTimeInForce(order.time_in_force.value),
                    structural_stop_price=_structural_stop_from_placement(order),
                )
            except (TypeError, ValueError, ArithmeticError):
                return "PAPER_ENTRY_EXPOSURE_UNVERIFIED"
            history = self._order_book.history()
            reason = self._entry_exposure_limits.rejection_reason(candidate, history)
            return reason or self._check_entry_depth(candidate, history, self._now())[0]

    def place_order(
        self,
        request: OrderPlacementRequest,
    ) -> BrokerOrderAcknowledgement:
        if not isinstance(request, OrderPlacementRequest):
            raise TypeError(
                "request must be OrderPlacementRequest"
            )

        order = request.order
        with self._mutation():
            self._require_durability()
            from app.paper_trading.owned_quantity import scalper_open_quantity
            proven = (scalper_open_quantity(self._order_book.history(), order.symbol, order.strategy_lifecycle_id)
                if order.side.value == "SELL" else None)
            available = (proven if proven is not None else
                self._position_quantity_source(order.symbol) if order.side.value == "SELL" and self._position_quantity_source is not None else None)
            if order.side.value == "SELL" and available is not None and order.quantity > available:
                message = (
                    "paper sell quantity exceeds the projected long position"
                )
                self._append_journal(
                    JournalEventType.REJECTION,
                    order.request_id,
                    self._now(),
                    message,
                )
                self._publish_rejection(request, message)
                return BrokerOrderAcknowledgement(
                    client_order_id=order.client_order_id,
                    broker_order_id="",
                    accepted=False,
                    status=NormalizedOrderStatus.REJECTED,
                    message=message,
                    metadata={
                        "source": "paper_order_gateway",
                        "account_id": order.account_id,
                    },
                )
            if order.order_type.value not in {"MARKET", "LIMIT", "STOP"}:
                message = (
                    "paper matching supports MARKET, LIMIT, and STOP orders only"
                )
                self._append_journal(
                    JournalEventType.REJECTION,
                    order.request_id,
                    self._now(),
                    message,
                )
                self._publish_rejection(request, message)
                return BrokerOrderAcknowledgement(
                    client_order_id=order.client_order_id,
                    broker_order_id="",
                    accepted=False,
                    status=NormalizedOrderStatus.REJECTED,
                    message=message,
                    metadata={
                        "source": "paper_order_gateway",
                        "account_id": order.account_id,
                    },
                )
            duplicate = next(
                (
                    item
                    for item in self._order_book.history()
                    if item.request.client_order_id
                    == order.client_order_id
                ),
                None,
            )
            if duplicate is not None:
                message = "duplicate paper client order ID"
                self._append_journal(
                    JournalEventType.REJECTION,
                    order.request_id,
                    self._now(),
                    message,
                )
                self._publish_rejection(request, message)
                return BrokerOrderAcknowledgement(
                    client_order_id=order.client_order_id,
                    broker_order_id="",
                    accepted=False,
                    status=NormalizedOrderStatus.REJECTED,
                    message=message,
                    metadata={
                        "source": "paper_order_gateway",
                        "account_id": order.account_id,
                    },
                )

            created_at = self._now()
            entry_valid_until = _entry_valid_until_from_placement(
                order, created_at,
            )
            paper_metadata = dict(getattr(order, "metadata", {}))
            close_guard_reason = None
            if self._entry_exposure_limits is not None and order.side.value == "BUY":
                close_guard_reason, close_deadline = regular_close_entry_window(
                    created_at, self._entry_exposure_limits.regular_close_entry_buffer_seconds)
                if close_guard_reason is None and close_deadline is not None:
                    entry_valid_until = (min(entry_valid_until, close_deadline)
                                         if entry_valid_until is not None else close_deadline)
                    paper_metadata["controlled_regular_close_deadline"] = close_deadline.isoformat()
            if entry_valid_until is not None and order.side.value == "BUY":
                paper_metadata.setdefault(
                    "chase_deadline", entry_valid_until.isoformat(),
                )
                paper_metadata.setdefault(
                    "last_entry_mutation_at", created_at.isoformat(),
                )
            paper_request = PaperOrderRequest(
                symbol=order.symbol,
                asset_class=AssetClass.STOCK,
                side=PaperOrderSide(order.side.value),
                order_type=PaperOrderType(order.order_type.value),
                quantity=order.quantity,
                time_in_force=PaperTimeInForce(
                    order.time_in_force.value
                ),
                limit_price=order.limit_price,
                stop_price=order.stop_price,
                client_order_id=order.client_order_id,
                strategy_lifecycle_id=order.strategy_lifecycle_id,
                structural_stop_price=_structural_stop_from_placement(order),
                execution_reason=_execution_reason_from_placement(order),
                entry_valid_until=entry_valid_until,
                metadata=paper_metadata,
            )

            if self._entry_exposure_limits is not None and paper_request.side is PaperOrderSide.BUY:
                history = self._order_book.history()
                reason = close_guard_reason or self._entry_exposure_limits.rejection_reason(
                    paper_request, history,
                )
                if reason is None:
                    reason, depth_metadata = self._check_entry_depth(paper_request, history, created_at)
                    if depth_metadata:
                        paper_request = replace(paper_request, metadata={**paper_metadata, **depth_metadata})
                if reason is not None:
                    self._append_journal(JournalEventType.REJECTION, order.request_id,
                                         created_at, reason)
                    self._publish_rejection(request, reason)
                    return BrokerOrderAcknowledgement(
                        client_order_id=order.client_order_id,
                        broker_order_id="",
                        accepted=False,
                        status=NormalizedOrderStatus.REJECTED,
                        message=reason,
                        metadata={"source": "paper_order_gateway", "account_id": order.account_id,
                                  "entry_exposure_reason": reason},
                    )

            paper_order = create_order(
                paper_request,
                clock=lambda: created_at,
            )
            paper_order = accept_order(
                paper_order,
                at=paper_order.created_at,
            )
            if self._order_book.contains(paper_order.order_id):
                message = "duplicate paper order ID"
                self._append_journal(
                    JournalEventType.REJECTION,
                    order.request_id,
                    self._now(),
                    message,
                )
                self._publish_rejection(request, message)
                return BrokerOrderAcknowledgement(
                    client_order_id=order.client_order_id,
                    broker_order_id="",
                    accepted=False,
                    status=NormalizedOrderStatus.REJECTED,
                    message=message,
                    metadata={
                        "source": "paper_order_gateway",
                        "account_id": order.account_id,
                    },
                )

            accepted_event = self._order_event(
                paper_order,
                event_type="ORDER_ACCEPTED",
                message="Paper order accepted.",
                decision=RuntimeDecision(
                    decision_id=order.request_id,
                    timestamp=paper_order.updated_at,
                    strategy_id=_decision_strategy_id(order),
                    symbol=order.symbol,
                    action=order.side.value,
                    confidence=100,
                    reasoning_summary=(
                        _decision_reasoning(order)
                    ),
                    risk_assessment=(
                        "Authenticated paper session and placement "
                        "policy approved."
                    ),
                    requested_quantity=order.quantity,
                    resulting_order_id=paper_order.order_id,
                ),
            )
            working_event = self._order_event(
                paper_order,
                event_type="ORDER_WORKING",
                message="Paper order is working.",
                status="WORKING",
            )
            self._persist_batch(
                (accepted_event, working_event),
                paper_order,
            )
            try:
                report = self._execution_engine.submit(paper_order)
            except DuplicateOrderError:
                message = "duplicate paper order ID"
                self._append_journal(
                    JournalEventType.REJECTION,
                    order.request_id,
                    self._now(),
                    message,
                )
                self._publish_rejection(request, message)
                return BrokerOrderAcknowledgement(
                    client_order_id=order.client_order_id,
                    broker_order_id="",
                    accepted=False,
                    status=NormalizedOrderStatus.REJECTED,
                    message=message,
                    metadata={
                        "source": "paper_order_gateway",
                        "account_id": order.account_id,
                    },
                )

            self._append_journal(
                JournalEventType.PROPOSAL,
                order.request_id,
                paper_order.updated_at,
                report.message,
            )
            self._emit_event(accepted_event)
            self._emit_event(working_event)
            # A DAY submitted outside its valid calendar/session boundary is
            # recorded truthfully, then terminalized before it can match.
            for event in self._expire_temporally_invalid_orders(created_at):
                self._emit_event(event)

        return BrokerOrderAcknowledgement(
            client_order_id=order.client_order_id,
            broker_order_id=paper_order.order_id,
            accepted=True,
            status=NormalizedOrderStatus.SUBMITTED,
            message="paper order accepted",
            metadata={
                "source": "paper_order_gateway",
                "account_id": order.account_id,
            },
        )

    def cancel_order(
        self,
        request: OrderCancellationRequest,
    ) -> BrokerOrderCancellationAcknowledgement | None:
        if not isinstance(request, OrderCancellationRequest):
            raise TypeError(
                "request must be OrderCancellationRequest"
            )

        try:
            existing = self._order_book.get(
                request.broker_order_id
            )
        except OrderNotFoundError:
            return None

        if (
            request.client_order_id is not None
            and existing.request.client_order_id
            != request.client_order_id
        ):
            return BrokerOrderCancellationAcknowledgement(
                broker_order_id=request.broker_order_id,
                client_order_id=existing.request.client_order_id,
                accepted=False,
                message="client order ID does not match",
                metadata={
                    "source": "paper_order_gateway",
                },
            )

        try:
            with self._mutation():
                self._require_durability()
                # A fill may have arrived while cancellation waited for the
                # gateway lock. Never persist the pre-lock order snapshot.
                existing = self._order_book.get(request.broker_order_id)
                terminal_reason = _cancellation_reason(request)
                cancelled = transition_cancel_order(
                    existing,
                    at=max(self._now(), existing.updated_at),
                    reason=terminal_reason,
                )
                event = self._order_event(
                    cancelled,
                    event_type="ORDER_CANCELLED",
                    message=(
                        f"Order {cancelled.order_id} cancelled: "
                        f"{terminal_reason.value}."
                    ),
                )
                self._persist_event(event, cancelled)
                self._order_book.update(cancelled)
                report = ExecutionReport(
                    order=cancelled,
                    match_result=None,
                    fills=(),
                    message=f"Order {cancelled.order_id} cancelled",
                )
                self._append_journal(
                    JournalEventType.CANCELLATION,
                    request.request_id,
                    report.order.updated_at,
                    report.message,
                    (("reason", terminal_reason.value),),
                )
                self._emit_event(event)
        except InvalidOrderTransitionError:
            return BrokerOrderCancellationAcknowledgement(
                broker_order_id=request.broker_order_id,
                client_order_id=(
                    existing.request.client_order_id
                ),
                accepted=False,
                message="paper order cannot be cancelled",
                metadata={
                    "source": "paper_order_gateway",
                },
            )

        return BrokerOrderCancellationAcknowledgement(
            broker_order_id=report.order.order_id,
            client_order_id=(
                report.order.request.client_order_id
            ),
            accepted=True,
            message="paper order cancelled",
            metadata={
                "source": "paper_order_gateway",
            },
        )

    def stage_correlated_target_with_stop(
        self,
        stop_order_id: str,
        target_request: OrderPlacementRequest,
        stop_price: Decimal,
    ) -> BrokerOrderAcknowledgement:
        """Atomically stage a PAPER target and upgrade its existing STOP.

        This transaction is intentionally not a generic placement API. Both
        order states and their events are committed together before any
        in-memory order mutation or externally visible event. A rejected
        validation leaves the existing STOP unchanged.
        """
        if not isinstance(target_request, OrderPlacementRequest):
            raise TypeError("target_request must be OrderPlacementRequest")
        target = target_request.order

        def refuse(reason: str) -> BrokerOrderAcknowledgement:
            return BrokerOrderAcknowledgement(
                client_order_id=target.client_order_id,
                broker_order_id="",
                accepted=False,
                status=NormalizedOrderStatus.REJECTED,
                message=reason,
                metadata={"source": "paper_order_gateway"},
            )

        with self._mutation():
            self._require_durability()
            try:
                stop = self._order_book.get(stop_order_id)
            except OrderNotFoundError:
                return refuse("working protective STOP not found")
            if (
                stop.is_terminal
                or stop.side is not PaperOrderSide.SELL
                or stop.request.order_type is not PaperOrderType.STOP
                or stop.request.stop_price is None
                or stop.request.metadata.get("stop_triggered") is True
                or stop.request.metadata.get("reservation_mode") == "CONTINGENT_OCO"
                or target.side.value != "SELL"
                or target.order_type.value not in {"LIMIT", "MARKET"}
                or (target.order_type.value == "LIMIT" and target.limit_price is None)
                or target.time_in_force.value != "GTC"
                or (
                    self._durable_store is not None
                    and target.account_id != self._durable_store.account_id
                )
                or target.symbol != stop.symbol
                or not stop.request.strategy_lifecycle_id
                or target.strategy_lifecycle_id != stop.request.strategy_lifecycle_id
                or target.quantity <= 0
                or target.quantity > stop.remaining_quantity
                or not stop_price.is_finite()
                or stop_price < stop.request.stop_price
                or stop.remaining_quantity != self._long_position_quantity(stop.symbol)
                or self._order_book.contains(target.client_order_id)
            ):
                return refuse("correlated target/STOP prerequisites not met")
            open_sells = tuple(
                order for order in self._order_book.open_orders_for_symbol(stop.symbol)
                if order.side is PaperOrderSide.SELL
                and order.request.strategy_lifecycle_id == stop.request.strategy_lifecycle_id
            )
            if len(open_sells) != 1 or open_sells[0].order_id != stop.order_id:
                return refuse("another exit order already owns this lifecycle")
            if any(
                order.request.client_order_id == target.client_order_id
                for order in self._order_book.history()
            ):
                return refuse("duplicate target client order ID")

            now = self._now()
            target_order = accept_order(create_order(
                PaperOrderRequest(
                    symbol=target.symbol,
                    asset_class=AssetClass.STOCK,
                    side=PaperOrderSide.SELL,
                    order_type=PaperOrderType(target.order_type.value),
                    quantity=target.quantity,
                    time_in_force=PaperTimeInForce(target.time_in_force.value),
                    limit_price=target.limit_price,
                    stop_price=None,
                    client_order_id=target.client_order_id,
                    strategy_lifecycle_id=target.strategy_lifecycle_id,
                    structural_stop_price=_structural_stop_from_placement(target),
                    execution_reason=_execution_reason_from_placement(target),
                    metadata=dict(target.metadata),
                ),
                clock=lambda: now,
            ), at=now)
            if self._order_book.contains(target_order.order_id):
                return refuse("duplicate target order ID")
            updated_stop = replace(
                stop, updated_at=max(now, stop.updated_at),
                request=replace(
                    stop.request,
                    stop_price=Decimal(stop_price),
                    metadata={
                        **stop.request.metadata,
                        "reservation_mode": "CONTINGENT_OCO",
                        "correlated_target_order_id": target_order.order_id,
                    },
                ),
            )
            accepted = self._order_event(
                target_order, event_type="ORDER_ACCEPTED",
                message="Atomic PAPER correlated target accepted.",
            )
            working = self._order_event(
                target_order, event_type="ORDER_WORKING",
                message="Atomic PAPER correlated target is working.",
                status="WORKING",
            )
            amended = self._order_event(
                updated_stop, event_type="ORDER_UPDATED",
                message="Existing STOP atomically correlated to PAPER target.",
            )
            if self._durable_store is not None:
                try:
                    self._durable_store.persist_batch(
                        (accepted, working, amended),
                        orders=(target_order, updated_stop),
                    )
                except Exception as exc:
                    self._mark_durability_failed(exc, stop.symbol)
                    raise PaperDurabilityError(
                        "atomic PAPER bracket persistence failed; PAPER is disabled"
                    ) from exc
            try:
                self._order_book.submit(target_order)
                self._order_book.update(updated_stop)
            except Exception as exc:
                # An unexpected in-memory mutation failure after durable
                # commit cannot be safely retried. Disable PAPER until its
                # authoritative orders have been reloaded and reconciled.
                self._mark_durability_failed(exc, stop.symbol)
                raise PaperDurabilityError(
                    "atomic PAPER bracket adoption failed; PAPER is disabled"
                ) from exc
            for event in (accepted, working, amended):
                self._emit_event(event)
            return BrokerOrderAcknowledgement(
                client_order_id=target.client_order_id,
                broker_order_id=target_order.order_id,
                accepted=True,
                status=NormalizedOrderStatus.SUBMITTED,
                message="atomic PAPER target and existing STOP committed",
                metadata={"source": "paper_order_gateway"},
            )

    def amend_protective_stop(
        self, order_id: str, remaining: int, price: Decimal,
        correlated_target_order_id: str | None = None,
    ) -> bool:
        """Atomically amend protection, optionally upgrading a legacy bracket."""
        with self._mutation():
            self._require_durability()
            order = self._order_book.get(order_id)
            if (order.is_terminal or order.side is not PaperOrderSide.SELL
                    or order.request.order_type is not PaperOrderType.STOP
                    or not order.request.strategy_lifecycle_id
                    or remaining <= 0 or not price.is_finite()
                    or price < order.request.stop_price):
                return False
            target = None
            if correlated_target_order_id is not None:
                try:
                    target = self._order_book.get(correlated_target_order_id)
                except Exception:
                    return False
                if (
                    target.is_terminal
                    or target.symbol != order.symbol
                    or target.side is not PaperOrderSide.SELL
                    or target.request.order_type is PaperOrderType.STOP
                    or target.request.strategy_lifecycle_id
                    != order.request.strategy_lifecycle_id
                ):
                    return False
            reserved = sum((item.remaining_quantity
                for item in self._order_book.open_orders_for_symbol(order.symbol)
                if item.side is PaperOrderSide.SELL
                and item.order_id != order_id
                and item.order_id != correlated_target_order_id), Decimal("0"))
            if Decimal(remaining) + reserved > self._long_position_quantity(order.symbol):
                return False
            metadata = {
                **order.request.metadata,
                "reservation_mode": (
                    "CONTINGENT_OCO"
                    if target is not None else "ACTIVE_PROTECTION"
                ),
            }
            if target is not None:
                metadata["correlated_target_order_id"] = target.order_id
            else:
                metadata.pop("correlated_target_order_id", None)
            if (order.remaining_quantity == remaining
                    and order.request.stop_price == price
                    and dict(order.request.metadata) == metadata):
                return True
            updated = replace(order, updated_at=max(self._now(), order.updated_at),
                request=replace(order.request, quantity=order.filled_quantity + Decimal(remaining),
                                stop_price=price, metadata=metadata))
            event = self._order_event(updated, event_type="ORDER_UPDATED",
                message="Protective stop amended to current filled exposure; fills preserved.")
            self._persist_event(event, updated)
            self._order_book.update(updated)
            self._emit_event(event)
            return True

    def process_market_event(
        self,
        event: MarketEvent,
    ) -> tuple[ExecutionReport, ...]:
        """Match open paper orders from the existing live quote boundary."""

        if not isinstance(event, MarketEvent):
            raise TypeError("event must be a MarketEvent")
        if event.event_type is not MarketEventType.QUOTE:
            return ()
        if event.symbol is None or not isinstance(
            event.payload,
            QuotePayload,
        ):
            raise TypeError(
                "QUOTE event requires a symbol and QuotePayload"
            )

        evaluated_at = self._clock()
        # Retain one causal top-of-book snapshot per symbol for new BUY sizing.
        # Do not apply this filter to matching or SELL protection.
        if self._entry_depth is not None:
            with self._lock:
                payload = event.payload
                try:
                    self._entry_depth.observe(event.symbol, event.source, event.timestamp,
                        event.received_timestamp, payload.bid, payload.ask,
                        payload.bid_size, payload.ask_size, now=evaluated_at)
                except (ValueError, TypeError, ArithmeticError, AttributeError):
                    # The diagnostic admission input cannot interrupt protection.
                    self._entry_depth.invalidate(event.symbol)
        if event.received_timestamp is not None:
            processing_age = Decimal(str(max(
                0,
                (evaluated_at - event.received_timestamp).total_seconds(),
            )))
            if processing_age > self._maximum_processing_age_seconds:
                performance_diagnostics.increment("processing_delayed_events")
                return ()
        source_age = Decimal(str(max(
            0,
            (evaluated_at - event.timestamp).total_seconds(),
        )))
        if source_age > self._maximum_processing_age_seconds:
            performance_diagnostics.increment("processing_delayed_events")
            return ()

        payload = event.payload
        if payload.bid <= 0 or payload.ask <= 0:
            return ()
        available_volume = min(
            payload.bid_size,
            payload.ask_size,
        )
        quote = MarketQuote(
            symbol=event.symbol,
            bid_price=payload.bid,
            ask_price=payload.ask,
            available_volume=available_volume,
            timestamp=event.timestamp,
            last_trade_price=None,
            bid_volume=payload.bid_size,
            ask_volume=payload.ask_size,
        )

        with self._mutation():
            if self._durability_error is not None:
                return ()
            try:
                # Entry validity must be checked under the mutation lock; a
                # queued quote may have waited across the close transition.
                guarded = (self._entry_exposure_limits is not None
                           and self._entry_exposure_limits.regular_close_entry_buffer_seconds)
                temporal_events = self._expire_temporally_invalid_orders(
                    max(evaluated_at, self._now()) if guarded else evaluated_at,
                    market_timestamp=quote.timestamp if guarded else None,
                    market_symbol=quote.symbol if guarded else None,
                )
                invalidation_events = self._invalidate_entry_orders(quote)
                bracket_events = self._activate_correlated_stops(quote)
            except PaperDurabilityError:
                return ()
            for event in temporal_events:
                self._emit_event(event)
            for event in invalidation_events + bracket_events:
                self._emit_event(event)
            durable_transitions: list[
                tuple[ExecutionReport, PaperRuntimeEvent]
            ] = []

            def persist_before_update(report: ExecutionReport) -> None:
                fill = report.fills[0]
                lifecycle_id = report.order.request.strategy_lifecycle_id
                if (
                    lifecycle_id
                    and report.order.request.side is PaperOrderSide.BUY
                    and _execution_reason_from_placement(report.order.request) == "ENTRY"
                ):
                    filled_before = report.order.filled_quantity - fill.quantity
                    performance_diagnostics.record_entry_lifecycle(
                        lifecycle_id,
                        symbol=report.order.symbol,
                        fill_timestamp=fill.timestamp,
                        filled_before=filled_before,
                        newly_filled=fill.quantity,
                        filled_quantity=report.order.filled_quantity,
                        remaining_quantity=report.order.remaining_quantity,
                        average_fill_price=report.order.average_fill_price,
                        terminal_state=report.order.status.value,
                    )
                    if report.order.remaining_quantity > 0:
                        performance_diagnostics.record_partial_fill(
                            lifecycle_id=lifecycle_id,
                            symbol=report.order.symbol,
                            filled_before=filled_before,
                            newly_filled=fill.quantity,
                            filled_quantity=report.order.filled_quantity,
                            remaining_quantity=report.order.remaining_quantity,
                            average_fill_price=report.order.average_fill_price,
                            fill_timestamp=fill.timestamp,
                        )
                realized_pnl = self._realized_pnl(
                    report.order,
                    fill.price,
                    fill.quantity,
                )
                runtime_fill = PaperFill(
                    request_id=fill.fill_id,
                    symbol=report.order.symbol,
                    side=report.order.side.value,
                    quantity=fill.quantity,
                    fill_price=fill.price,
                    notional=fill.notional,
                    realized_pnl=realized_pnl,
                    timestamp=fill.timestamp,
                )
                event = self._order_event(
                    report.order,
                    event_type=(
                        "ORDER_FILLED"
                        if report.order.status
                        is PaperOrderStatus.FILLED
                        else "ORDER_PARTIALLY_FILLED"
                    ),
                    message=report.message,
                    fill=runtime_fill,
                    mark_price=fill.price,
                )
                self._persist_event(event, report.order)
                durable_transitions.append((report, event))

            matching_started = perf_counter()
            matching_success = False
            try:
                reports = self._execution_engine.process_quote(
                    quote,
                    before_update=persist_before_update,
                    on_stale_market_event=self._observe_stale_market_event,
                )
                matching_success = True
            except PaperDurabilityError:
                return ()
            finally:
                performance_diagnostics.record_component_duration(
                    "paper.matching",
                    (perf_counter() - matching_started) * 1000.0,
                    event_type="QUOTE",
                    symbol=event.symbol,
                    success=matching_success,
                )

            try:
                target_fill_events = (
                    self._reconcile_correlated_stops_after_target_fills(reports)
                )
            except PaperDurabilityError:
                return ()
            for report, event in durable_transitions:
                fill = report.fills[0]
                self._append_journal(
                    JournalEventType.FILL,
                    report.order.order_id,
                    fill.timestamp,
                    report.message,
                    (
                        ("fill_id", fill.fill_id),
                        ("quantity", format(fill.quantity, "f")),
                        ("price", format(fill.price, "f")),
                    ),
                )
                emission_started = perf_counter()
                self._emit_event(event)
                performance_diagnostics.record_component_duration(
                    "paper.fill_event_emission",
                    (perf_counter() - emission_started) * 1000.0,
                    event_type=event.event_type,
                    symbol=event.symbol,
                )
            for sibling_event in target_fill_events:
                self._emit_event(sibling_event)
            return reports

    def _reconcile_correlated_stops_after_target_fills(
        self,
        reports: tuple[ExecutionReport, ...],
    ) -> tuple[PaperRuntimeEvent, ...]:
        """Keep a target's contingent stop equal to durable remaining inventory.

        This is the target-fill side of the correlated OCO contract.  STOP
        activation already retires target siblings before matching.  A target
        fill must symmetrically reduce its correlated stop, and a target fill
        that closes the lifecycle must durably cancel that stop immediately.

        The caller already holds the gateway lock and matching has already
        updated the in-memory order book.  Lifecycle inventory is therefore
        derived from durable order history rather than waiting for an
        asynchronous position projection.
        """
        events: list[PaperRuntimeEvent] = []
        handled_targets: set[str] = set()

        for report in reports:
            target = report.order
            identity = target.request.strategy_lifecycle_id

            if (
                not report.fills
                or not identity
                or target.order_id in handled_targets
                or target.side is not PaperOrderSide.SELL
                or target.request.order_type is PaperOrderType.STOP
            ):
                continue

            handled_targets.add(target.order_id)

            correlated_stops = tuple(
                order
                for order in self._order_book.open_orders_for_symbol(target.symbol)
                if (
                    order.side is PaperOrderSide.SELL
                    and order.request.order_type is PaperOrderType.STOP
                    and order.request.strategy_lifecycle_id == identity
                    and order.request.metadata.get("reservation_mode")
                    == "CONTINGENT_OCO"
                    and order.request.metadata.get("correlated_target_order_id")
                    == target.order_id
                )
            )

            if not correlated_stops:
                continue

            # More than one active correlated stop is ambiguous protection.
            # Do not choose one or mutate unrelated protection.
            if len(correlated_stops) != 1:
                continue

            stop = correlated_stops[0]

            inventory = sum(
                (
                    order.filled_quantity
                    if order.side is PaperOrderSide.BUY
                    else -order.filled_quantity
                )
                for order in self._order_book.history()
                if (
                    order.symbol == target.symbol
                    and order.request.strategy_lifecycle_id == identity
                )
            )
            inventory = max(Decimal("0"), inventory)

            # Matching has already durably applied this target fill while the
            # external position projection may still reflect the pre-fill
            # quantity. Durable same-lifecycle fills are therefore the
            # authoritative source for synchronous sibling reconciliation.

            fill_timestamp = report.fills[-1].timestamp
            transition_at = max(fill_timestamp, stop.updated_at)

            if inventory <= 0:
                updated = transition_cancel_order(
                    stop,
                    at=transition_at,
                    reason=OrderTerminalReason.PROTECTIVE_REPLACED,
                )
                sibling_event = self._order_event(
                    updated,
                    event_type="ORDER_CANCELLED",
                    message=(
                        "Correlated target closed lifecycle; protective "
                        "stop cancelled."
                    ),
                )
            elif stop.remaining_quantity != inventory or target.is_terminal:
                metadata = dict(stop.request.metadata)
                if target.is_terminal:
                    # A completed target no longer owns the protective sibling.
                    # Keep protection for any remaining inventory, but release
                    # the old target correlation so the next target stage can
                    # establish a fresh contingent OCO relationship.
                    metadata["reservation_mode"] = "ACTIVE_PROTECTION"
                    metadata.pop("correlated_target_order_id", None)

                updated = replace(
                    stop,
                    updated_at=transition_at,
                    request=replace(
                        stop.request,
                        quantity=stop.filled_quantity + inventory,
                        metadata=metadata,
                    ),
                )
                sibling_event = self._order_event(
                    updated,
                    event_type="ORDER_UPDATED",
                    message=(
                        "Completed target released correlated protection for "
                        "the next target stage."
                        if target.is_terminal
                        else
                        "Correlated target fill reconciled protective stop "
                        "to remaining lifecycle inventory."
                    ),
                )
            else:
                continue

            self._persist_event(sibling_event, updated)
            self._order_book.update(updated)
            events.append(sibling_event)

            if inventory <= 0:
                try:
                    performance_diagnostics.record_management_event(
                        state="STOP_CANCELLED_BY_POSITION_CLOSE",
                        symbol=target.symbol,
                        lifecycle_id=identity,
                        stop_order_id=stop.order_id,
                        target_order_id=target.order_id,
                        previous_stop_working_qty=stop.remaining_quantity,
                        authoritative_remaining=0,
                        timestamp=transition_at,
                    )
                except Exception:
                    pass

        return tuple(events)

    def _activate_correlated_stops(self, quote: MarketQuote) -> tuple[PaperRuntimeEvent, ...]:
        """Atomically switch a split target/stop bracket to full downside exit.

        Runs under the gateway lock, before matching, including after restart.
        A target reservation is never allowed to strand shares below the stop.
        Once triggered, the stop remains triggered across partial fills/rebounds.
        """
        events = []
        changes = []
        open_orders = self._order_book.open_orders_for_symbol(quote.symbol)
        handled = set()
        for stop in open_orders:
            identity = stop.request.strategy_lifecycle_id
            if (not identity or identity in handled
                    or stop.side is not PaperOrderSide.SELL
                    or stop.request.order_type is not PaperOrderType.STOP
                    or quote.timestamp < stop.updated_at):
                continue
            triggered = stop.request.metadata.get("stop_triggered") is True
            if not triggered and quote.bid_price > stop.request.stop_price:
                continue
            handled.add(identity)
            siblings = [item for item in open_orders
                        if item.request.strategy_lifecycle_id == identity
                        and item.order_id != stop.order_id]
            # Stale evidence cannot cancel an order created after that quote.
            if any(item.updated_at > quote.timestamp for item in siblings):
                continue
            inventory = sum((item.filled_quantity if item.side is PaperOrderSide.BUY
                             else -item.filled_quantity)
                            for item in self._order_book.history()
                            if item.symbol == quote.symbol
                            and item.request.strategy_lifecycle_id == identity)
            inventory = max(Decimal("0"), min(inventory, self._long_position_quantity(quote.symbol)))
            for sibling in siblings:
                cancelled = transition_cancel_order(
                    sibling, at=quote.timestamp,
                    reason=OrderTerminalReason.PROTECTIVE_REPLACED,
                )
                changes.append(cancelled)
                events.append(self._order_event(cancelled, event_type="ORDER_CANCELLED",
                    message="Correlated stop triggered; target/entry remainder cancelled."))
                if (
                    sibling.side is PaperOrderSide.SELL
                    and sibling.request.order_type is not PaperOrderType.STOP
                ):
                    try:
                        performance_diagnostics.record_management_event(
                            state="TARGET_CANCELLED_BY_STOP",
                            symbol=quote.symbol,
                            lifecycle_id=identity,
                            target_order_id=sibling.order_id,
                            target_working_qty=sibling.remaining_quantity,
                            timestamp=quote.timestamp,
                        )
                    except Exception:
                        pass
            if inventory <= 0:
                updated = transition_cancel_order(stop, at=quote.timestamp,
                    reason=OrderTerminalReason.PROTECTIVE_REPLACED)
            else:
                if triggered and not siblings and stop.remaining_quantity == inventory:
                    continue
                updated = replace(stop, updated_at=quote.timestamp,
                    request=replace(stop.request, quantity=stop.filled_quantity + inventory,
                        metadata={
                            **stop.request.metadata,
                            "reservation_mode": "ACTIVE_PROTECTION",
                            "stop_triggered": True,
                        }))
            changes.append(updated)
            events.append(self._order_event(updated, event_type="ORDER_UPDATED",
                message="Correlated stop owns the full remaining lifecycle position."))
        if changes:
            if self._durable_store is not None:
                try:
                    self._durable_store.persist_batch(tuple(events), orders=tuple(changes))
                except Exception as exc:
                    self._mark_durability_failed(exc, quote.symbol)
                    raise PaperDurabilityError("bracket transition persistence failed") from exc
            for order in changes:
                self._order_book.update(order)
        return tuple(events)

    def _observe_stale_market_event(self, order: PaperOrder, result: object) -> None:
        """Record a bounded diagnostic for a rejected stale PAPER fill."""
        self._stale_market_event_count += 1
        if self._stale_market_event_count != 1 and self._stale_market_event_count % 100 == 0:
            return
        event_timestamp = getattr(result, "timestamp", None)
        delta = (
            (order.updated_at - event_timestamp).total_seconds()
            if isinstance(event_timestamp, datetime) else None
        )
        _LOGGER.warning(
            "event_type=paper_stale_order_market_event "
            "classification=STALE_ORDER_MARKET_EVENT symbol=%s order_id=%s "
            "lifecycle_id=%s order_status=%s order_updated_at=%s "
            "market_event_timestamp=%s attempted_transition_timestamp=%s "
            "delta_seconds=%s stale_count=%s",
            order.symbol, order.order_id, order.request.strategy_lifecycle_id,
            order.status.value, order.updated_at.isoformat(),
            event_timestamp.isoformat() if isinstance(event_timestamp, datetime) else "--",
            event_timestamp.isoformat() if isinstance(event_timestamp, datetime) else "--",
            delta, self._stale_market_event_count,
        )

    def _invalidate_entry_orders(
        self,
        quote: MarketQuote,
    ) -> tuple[PaperRuntimeEvent, ...]:
        """Cancel LONG entry remainders whose protection is already triggered.

        The ask determines whether a long entry can fill, but its protective
        sell STOP is triggered by the bid. Revalidate against the same bid
        boundary before matching, even when the ask is still above support.
        This also prevents a widened spread from creating fresh exposure at
        a stop that the next quote would immediately trigger.
        """

        events: list[PaperRuntimeEvent] = []
        for order in self._order_book.open_orders_for_symbol(quote.symbol):
            stop = _entry_structural_stop(order)
            if (
                order.side is not PaperOrderSide.BUY
                or stop is None
                or quote.bid_price > stop
                or quote.timestamp < order.updated_at
            ):
                continue
            cancelled = transition_cancel_order(
                order,
                at=quote.timestamp,
                reason=OrderTerminalReason.STRUCTURAL_STOP_INVALIDATED,
            )
            event = self._order_event(
                cancelled,
                event_type="ORDER_CANCELLED",
                message=(
                    "Working entry invalidated before fill: protective bid "
                    f"{quote.bid_price} is at or below structural stop {stop} "
                    f"(executable ask {quote.ask_price})."
                ),
            )
            # The durable cancellation owns the transition.  A failed write
            # leaves the in-memory order unchanged and disables PAPER.
            self._persist_event(event, cancelled)
            self._order_book.update(cancelled)
            self._append_journal(
                JournalEventType.CANCELLATION,
                order.order_id,
                quote.timestamp,
                event.message,
                (("reason", "STRUCTURAL_STOP_INVALIDATED"),),
            )
            events.append(event)
        return tuple(events)

    def reconcile_temporal_validity(
        self,
        *,
        at: datetime | None = None,
    ) -> tuple[PaperRuntimeEvent, ...]:
        """Durably terminalize invalid restored/current entries before use."""

        evaluated_at = self._now() if at is None else at
        if evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None:
            raise ValueError("validity reconciliation time must be timezone-aware")
        with self._mutation():
            events = self._expire_temporally_invalid_orders(evaluated_at)
            for event in events:
                self._emit_event(event)
        return events

    def _expire_temporally_invalid_orders(
        self,
        evaluated_at: datetime,
        *,
        market_timestamp: datetime | None = None,
        market_symbol: str | None = None,
    ) -> tuple[PaperRuntimeEvent, ...]:
        events: list[PaperRuntimeEvent] = []
        for order in self._order_book.open_orders():
            reason = temporal_terminal_reason(
                order,
                evaluated_at=evaluated_at,
                long_position_quantity=self._long_position_quantity(order.symbol),
                regular_close_entry_buffer_seconds=(
                    self._entry_exposure_limits.regular_close_entry_buffer_seconds
                    if self._entry_exposure_limits is not None else 0),
                market_timestamp=market_timestamp if order.symbol == market_symbol else None,
            )
            if reason is None:
                continue
            transition_at = max(evaluated_at, order.updated_at)
            if transition_at != evaluated_at:
                _LOGGER.warning(
                    "event_type=paper_temporal_expiry_time_reconciled "
                    "classification=TEMPORAL_EXPIRY_ORDER_TIME_FLOOR "
                    "symbol=%s order_id=%s lifecycle_id=%s "
                    "order_status=%s order_updated_at=%s "
                    "local_evaluated_at=%s transition_at=%s "
                    "delta_seconds=%s reason=%s",
                    order.symbol, order.order_id,
                    order.request.strategy_lifecycle_id,
                    order.status.value, order.updated_at.isoformat(),
                    evaluated_at.isoformat(), transition_at.isoformat(),
                    (order.updated_at - evaluated_at).total_seconds(),
                    reason.value,
                )
            expired = transition_expire_order(
                order,
                at=transition_at,
                reason=reason,
            )
            message = (
                f"Order {order.order_id} expired before matching: "
                f"{reason.value}."
            )
            event = self._order_event(
                expired,
                event_type="ORDER_EXPIRED",
                message=message,
            )
            self._persist_event(event, expired)
            self._order_book.update(expired)
            lifecycle_id = order.request.strategy_lifecycle_id
            if lifecycle_id and _execution_reason_from_placement(order.request) == "ENTRY":
                performance_diagnostics.record_entry_counter("entry_expirations")
                performance_diagnostics.record_entry_lifecycle(
                    lifecycle_id,
                    symbol=order.symbol,
                    expiry_timestamp=transition_at,
                    expiry_reason=reason.value,
                    filled_quantity=expired.filled_quantity,
                    remaining_quantity=expired.remaining_quantity,
                    same_lifecycle_terminal=True,
                    new_lifecycle_eligibility="EVALUATED_ON_NEXT_AUTHORIZATION",
                    terminal_state=expired.status.value,
                )
            self._append_journal(
                JournalEventType.EXPIRATION,
                order.order_id,
                transition_at,
                message,
                (("reason", reason.value),),
            )
            events.append(event)
        return tuple(events)

    def _long_position_quantity(self, symbol: str) -> Decimal:
        quantity = Decimal("0")
        for order in self._order_book.history():
            if order.symbol != symbol or order.filled_quantity <= 0:
                continue
            if order.side is PaperOrderSide.BUY:
                quantity += order.filled_quantity
            else:
                quantity -= order.filled_quantity
        return max(quantity, Decimal("0"))

    def _realized_pnl(
        self,
        order: PaperOrder,
        fill_price: Decimal,
        quantity: Decimal,
    ) -> Decimal:
        if order.side is PaperOrderSide.BUY:
            return Decimal("0")
        if self._position_average_cost_source is None:
            return Decimal("0")
        average_cost = self._position_average_cost_source(order.symbol)
        if average_cost is None:
            return Decimal("0")
        return (fill_price - average_cost) * quantity

    def _publish_rejection(
        self,
        request: OrderPlacementRequest,
        message: str,
    ) -> None:
        timestamp = self._now()
        order = request.order
        self._publish(
            PaperRuntimeEvent(
                sequence=self._next_sequence(),
                timestamp=timestamp,
                event_type="ORDER_REJECTED",
                message=message,
                cycle=0,
                symbol=order.symbol,
                source=self._source,
                order=OperationsOrder(
                    order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side.value,
                    quantity=format(order.quantity, "f"),
                    status="REJECTED",
                    updated_at=timestamp,
                    order_type=order.order_type.value,
                    limit_price=_decimal_text(order.limit_price),
                    stop_price=_decimal_text(order.stop_price),
                    filled_quantity="0",
                    remaining_quantity=format(order.quantity, "f"),
                    submitted_at=timestamp,
                    lifecycle_id=getattr(
                        order, "strategy_lifecycle_id", None
                    ),
                    execution_reason=_execution_reason_from_placement(order),
                    execution_source=self._source,
                ),
            )
        )

    def _publish_order(
        self,
        order: PaperOrder,
        *,
        event_type: str,
        message: str,
        status: str | None = None,
        fill: PaperFill | None = None,
        mark_price: Decimal | None = None,
        decision: RuntimeDecision | None = None,
    ) -> None:
        self._publish(
            self._order_event(
                order,
                event_type=event_type,
                message=message,
                status=status,
                fill=fill,
                mark_price=mark_price,
                decision=decision,
            ),
            order=order,
        )

    def _order_event(
        self,
        order: PaperOrder,
        *,
        event_type: str,
        message: str,
        status: str | None = None,
        fill: PaperFill | None = None,
        mark_price: Decimal | None = None,
        decision: RuntimeDecision | None = None,
    ) -> PaperRuntimeEvent:
        return PaperRuntimeEvent(
            sequence=self._next_sequence(),
            timestamp=order.updated_at,
            event_type=event_type,
            message=message,
            cycle=0,
            symbol=order.symbol,
            source=self._source,
            order=OperationsOrder(
                order_id=order.order_id,
                symbol=order.symbol,
                side=order.side.value,
                quantity=format(order.quantity, "f"),
                status=status or order.status.value,
                updated_at=order.updated_at,
                order_type=order.request.order_type.value,
                limit_price=_decimal_text(order.request.limit_price),
                stop_price=_decimal_text(order.request.stop_price),
                filled_quantity=format(order.filled_quantity, "f"),
                remaining_quantity=format(order.remaining_quantity, "f"),
                average_fill_price=_decimal_text(order.average_fill_price),
                submitted_at=order.created_at,
                lifecycle_id=order.request.strategy_lifecycle_id,
                execution_reason=(
                    order.terminal_reason.value
                    if order.terminal_reason is not None
                    else order.request.execution_reason
                ),
                execution_source=self._source,
                structural_stop_price=_decimal_text(order.request.structural_stop_price),
            ),
            fill=fill,
            mark_price=mark_price,
            decision=decision,
        )

    def _append_journal(
        self,
        event_type: JournalEventType,
        request_id: str,
        timestamp: datetime,
        message: str,
        details: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._journal = append_event(
            self._journal,
            event_type,
            request_id,
            timestamp,
            message,
            details,
        )

    def _next_sequence(self) -> int:
        if self._durable_store is not None:
            self._require_durability()
            try:
                sequence = self._durable_store.reserve_event_sequences(1)[0]
            except Exception as exc:
                self._mark_durability_failed(exc, None)
                raise PaperDurabilityError(
                    "authoritative PAPER sequence allocation failed; "
                    "PAPER is disabled"
                ) from exc
            self._sequence = max(self._sequence, sequence)
            return sequence
        self._sequence += 1
        return self._sequence

    def _publish(
        self,
        event: PaperRuntimeEvent,
        *,
        order: PaperOrder | None = None,
    ) -> None:
        if self._durable_store is not None:
            durable_order = order
            if durable_order is None and event.order is not None:
                try:
                    durable_order = self._order_book.get(event.order.order_id)
                except OrderNotFoundError:
                    durable_order = None
            self._persist_event(event, durable_order)
        self._emit_event(event)

    def _persist_event(
        self,
        event: PaperRuntimeEvent,
        order: PaperOrder | None,
    ) -> None:
        if self._durable_store is None:
            return
        self._require_durability()
        try:
            self._durable_store.persist(event, order)
        except Exception as exc:
            self._mark_durability_failed(exc, event.symbol)
            raise PaperDurabilityError(
                "authoritative PAPER persistence failed; PAPER is disabled"
            ) from exc

    def _persist_batch(
        self,
        events: tuple[PaperRuntimeEvent, ...],
        order: PaperOrder | None,
    ) -> None:
        if self._durable_store is None:
            return
        self._require_durability()
        try:
            self._durable_store.persist_batch(events, order)
        except Exception as exc:
            symbol = next((event.symbol for event in events if event.symbol), None)
            self._mark_durability_failed(exc, symbol)
            raise PaperDurabilityError(
                "authoritative PAPER persistence failed; PAPER is disabled"
            ) from exc

    def _mark_durability_failed(
        self,
        error: Exception,
        symbol: str | None,
    ) -> None:
        if self._durability_error is not None:
            return
        self._durability_error = error
        _LOGGER.critical(
            "PAPER durable persistence failed; execution is fail-closed",
            exc_info=(type(error), error, error.__traceback__),
        )
        if self._event_sink is None:
            return
        self._sequence += 1
        diagnostic = PaperRuntimeEvent(
            # This health diagnostic is deliberately sink-only because the
            # durable authority just failed.  Never recurse into allocation.
            sequence=self._sequence,
            timestamp=self._now(),
            event_type="PAPER_DURABILITY_FAILED",
            message="Authoritative PAPER persistence failed; PAPER execution is disabled.",
            cycle=0,
            symbol=symbol,
            source=self._source,
            health=RuntimeHealthUpdate(
                runtime_status="DEGRADED",
                risk_status="BLOCKED",
                persistence_status="FAILED",
                last_error=f"{type(error).__name__}: {error}",
            ),
        )
        try:
            self._emit_event(diagnostic)
        except Exception:
            _LOGGER.exception("PAPER durability diagnostic sink failed")

    def _require_durability(self) -> None:
        if self._durability_error is not None:
            raise PaperDurabilityError(
                "authoritative PAPER persistence is unavailable; PAPER is disabled"
            ) from self._durability_error

    def _emit_event(self, event: PaperRuntimeEvent) -> None:
        if self._event_sink is None:
            return
        with self._lock:
            self._pending_events.append(event)
        if not getattr(self._mutation_context, "depth", 0):
            self._drain_events()

    @contextmanager
    def _mutation(self):
        """Commit only when this gateway explicitly permits order mutations.

        Inspection-only gateways load orders but categorically reject all
        mutation transactions, including automatic startup expiration, order
        dispatch, stop amendment, and market-event matching.
        """
        if not self._order_mutations_enabled:
            raise RuntimeError("PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED")
        mutation_entered = False
        try:
            with self._lock:
                if self._dispatch_revoked:
                    raise RuntimeError("PAPER_GATEWAY_DISPATCH_REVOKED")
                barrier_scope = (
                    self._operational_dispatch_barrier.hold()
                    if self._operational_dispatch_barrier is not None
                    else nullcontext()
                )
                # A real lease authority must eventually hold one atomic
                # revocation/dispatch scope for the FULL mutation, not just
                # inspect a generation before entering this critical section.
                with barrier_scope:
                    mutation_entered = True
                    self._mutation_context.depth = getattr(self._mutation_context, "depth", 0) + 1
                    try:
                        yield
                    finally:
                        self._mutation_context.depth -= 1
        finally:
            # No event callback may run because a denied barrier was evaluated.
            # Successful mutation bodies retain their historical FIFO drain.
            if mutation_entered and not getattr(self._mutation_context, "depth", 0):
                self._drain_events()

    def _drain_events(self) -> None:
        if self._event_sink is None:
            return
        # Never wait for another dispatcher: it may be in a callback waiting
        # for a strategy lock held by this caller. Its loop will deliver our
        # committed events in FIFO order, including reentrant submissions.
        with self._lock:
            if self._dispatching_events:
                return
            self._dispatching_events = True
        try:
            while True:
                with self._lock:
                    if not self._pending_events:
                        self._dispatching_events = False
                        return
                    event = self._pending_events.popleft()
                started = perf_counter()
                try:
                    try:
                        self._event_sink(event)
                    except Exception:
                        if event.event_type != "PAPER_DURABILITY_FAILED":
                            raise
                        _LOGGER.exception("PAPER durability diagnostic sink failed")
                finally:
                    performance_diagnostics.record_component_duration(
                        "paper.runtime_event_delivery", (perf_counter() - started) * 1000,
                        event_type=event.event_type, symbol=event.symbol,
                    )
        except BaseException:
            with self._lock:
                self._dispatching_events = False
            raise

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("paper gateway clock must be timezone-aware")
        return value


def _structural_stop_from_placement(order: object) -> Decimal | None:
    """Read explicit strategy risk metadata without changing order semantics."""

    value = getattr(order, "metadata", {}).get("structural_stop")
    if value is None:
        return None
    try:
        stop = Decimal(str(value))
    except Exception:
        return None
    return stop if stop.is_finite() and stop > 0 else None


def _decision_strategy_id(order: object) -> str:
    """Preserve autonomous strategy identity in the PAPER read model.

    Operator-created orders retain the historical operator label. Autonomous
    orders carry an explicit lifecycle prefix, so the gateway can attribute
    the authoritative order event without changing execution semantics.
    """
    lifecycle = str(getattr(order, "strategy_lifecycle_id", "") or "").strip()
    if lifecycle.startswith("WARRIOR_MOMENTUM_V1|"):
        return "WARRIOR_MOMENTUM_V1"
    if lifecycle.startswith("QUICK_SCALPER|"):
        return "QUICK_SCALPER"
    return "operator-order-entry"


def _decision_reasoning(order: object) -> str:
    lifecycle = str(getattr(order, "strategy_lifecycle_id", "") or "").strip()
    if lifecycle.startswith("WARRIOR_MOMENTUM_V1|"):
        return "Warrior Momentum autonomous PAPER authorization."
    if lifecycle.startswith("QUICK_SCALPER|"):
        return "Quick Scalper autonomous PAPER authorization."
    return "Operator submitted a validated paper order."


def _execution_reason_from_placement(order: object) -> str | None:
    value = getattr(order, "metadata", {}).get("reason")
    return None if value is None else str(value).strip().upper() or None


def _entry_valid_until_from_placement(
    order: object,
    created_at: datetime,
) -> datetime | None:
    """Persist the authorization-time validity supplied by Warrior PAPER."""

    metadata = getattr(order, "metadata", {})
    scalp_deadline = None
    if (metadata.get("source") == "autonomous-paper"
            and str(getattr(order, "strategy_lifecycle_id", "")).startswith("QUICK_SCALPER|")
            and getattr(getattr(order, "side", None), "value", None) == "BUY"):
        from app.market.scalp_session import scalp_entry_deadline
        scalp_deadline = scalp_entry_deadline(created_at, metadata)
    deadline = metadata.get("chase_deadline")
    if deadline is not None:
        try:
            parsed = datetime.fromisoformat(str(deadline))
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return min(parsed, scalp_deadline) if scalp_deadline is not None else parsed
    if metadata.get("source") != "autonomous-paper":
        return None
    value = metadata.get("entry_validity_seconds")
    try:
        seconds = Decimal(str(value))
    except Exception:
        return scalp_deadline
    if not seconds.is_finite() or seconds <= 0:
        return scalp_deadline
    expiry = created_at + timedelta(seconds=float(seconds))
    return min(expiry, scalp_deadline) if scalp_deadline is not None else expiry


def _cancellation_reason(
    request: OrderCancellationRequest,
) -> OrderTerminalReason:
    source = str(request.metadata.get("source", "")).strip().lower()
    if source == "autonomous-paper-protective-replace":
        return OrderTerminalReason.PROTECTIVE_REPLACED
    if source == "autonomous-paper-entry-replace":
        return OrderTerminalReason.ENTRY_REPLACED
    if source == "autonomous-paper-correlated-exit":
        return OrderTerminalReason.SYSTEM_CANCELLED
    return OrderTerminalReason.OPERATOR_CANCELLED


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _entry_structural_stop(order: PaperOrder) -> Decimal | None:
    """Resolve new explicit metadata, with a legacy Warrior lifecycle fallback."""

    if order.request.structural_stop_price is not None:
        return order.request.structural_stop_price
    lifecycle = order.request.strategy_lifecycle_id
    if not lifecycle or not lifecycle.startswith("WARRIOR_MOMENTUM_V1|"):
        return None
    try:
        stop = Decimal(lifecycle.rsplit("|", 1)[1])
    except Exception:
        return None
    return stop if stop.is_finite() and stop > 0 else None


__all__ = ["PaperDurabilityError", "PaperOrderGateway", "utc_now"]
