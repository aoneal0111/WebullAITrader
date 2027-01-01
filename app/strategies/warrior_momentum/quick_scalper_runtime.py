"""Canonical PAPER runtime adapter for the first-class Quick Scalper.

This module owns no broker client. Every mutation is delegated to the existing
autonomous bridge, TradingService, and PaperOrderGateway.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_FLOOR
from hashlib import sha256
from threading import RLock
from typing import Callable
from uuid import uuid4

from app.configuration import PaperSymbolAuthorizationMode
from app.market.scalp_session import scalp_entry_window
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.order_models import OrderSide, OrderType
from app.momentum_scanner.models import ScannerObservation
from app.performance_diagnostics import performance_diagnostics

from .autonomous_paper import (
    AutonomousPaperExecutionBridge, PaperEntryAuthorizationResult,
    PaperExitSubmissionState,
)
from .configuration import RiskConfig
from .execution_quote import ExecutionQuoteSnapshot
from .forward_models import PaperAccountContext, PointInTimeObservation
from .models import MomentumCandidate
from .opportunity_engine import WarriorOpportunityEngine
from .profit_retention import (
    ProfitAction, ProfitRetentionConfig, ProfitRetentionPolicy, ProfitRetentionPosition, ProfitState,
)
from .quick_scalper import (
    CanonicalScalpSubmission, QuickScalpAssessment, QuickScalpSnapshot,
    QuickScalper, QuickScalperConfig, ScalpDecision, StrategyOwner,
    SymbolOwnershipRegistry,
)
from .risk import size_execution_position, resolve_entry_quantity_cap

ZERO = Decimal("0")
OWNER = StrategyOwner.QUICK_SCALPER.value
_STREAM_WINDOW = timedelta(seconds=30)
_MAX_STREAM_SAMPLES = 64
_MAX_STREAM_SYMBOLS = 512


@dataclass(frozen=True, slots=True)
class QuickScalperExecutionIntent:
    """Strategy-neutral contract consumed by the canonical PAPER bridge."""
    symbol: str
    timestamp: datetime
    session: str
    entry_trigger: Decimal
    reference_price: Decimal
    stop_price: Decimal
    risk_per_share: Decimal
    adaptive_target: Decimal
    lifecycle_id: str
    opportunity_id: str
    generation_id: str
    authorization_id: str
    execution_quote_id: str
    execution_quote_timestamp: datetime
    provider_last_timestamp: datetime
    provider_bid_timestamp: datetime
    provider_ask_timestamp: datetime
    execution_bid: Decimal | None = None
    execution_cost: Decimal | None = None
    expected_move: Decimal | None = None
    required_bid_move: Decimal | None = None
    net_target_reward_r: Decimal | None = None
    short_horizon_range: Decimal | None = None
    velocity_cents_per_minute: Decimal | None = None
    stream_sample_count: int | None = None
    stream_elapsed_seconds: Decimal | None = None
    strategy_owner: str = OWNER
    strategy_id: str = OWNER
    setup_type: str = "QUICK_SCALP"
    target_levels: tuple[Decimal, ...] = ()
    taxonomy_execution_identity: str | None = None
    taxonomy_opportunity_id: str | None = None
    observed_bid_advance: Decimal | None = None
    momentum_confidence: Decimal | None = None
    required_net_target_reward_r: Decimal | None = None
    stream_upward_updates: int | None = None
    stream_price_change_updates: int | None = None
    observed_ask_advance: Decimal | None = None
    entry_session_deadline: datetime | None = None
    extended_entry_sessions: bool = False
    maximum_holding_seconds: int = 300
    cent_target_move: Decimal | None = None
    cent_profit_defense_floor: Decimal | None = None
    support_source: str = 'WINDOW_LOW'
    support_timestamp: datetime | None = None

    def __post_init__(self) -> None:
        if type(self.extended_entry_sessions) is not bool:
            raise ValueError('Explicit boolean extended entry policy required')
        if self.entry_trigger <= self.stop_price or self.risk_per_share <= ZERO:
            raise ValueError("Quick Scalper intent requires positive structural risk")
        if self.adaptive_target <= self.entry_trigger:
            raise ValueError("Quick Scalper target must exceed entry")
        if self.cent_profit_defense_floor is not None and (
            self.cent_target_move is None or self.cent_profit_defense_floor != Decimal('0.05')
        ):
            raise ValueError('Cent defense floor requires a bounded cent-target entry')
        if self.cent_target_move is not None and (
            not self.cent_target_move.is_finite()
            or not Decimal('0.05') <= self.cent_target_move <= Decimal('0.10')
            or self.adaptive_target-self.entry_trigger != self.cent_target_move
        ):
            raise ValueError('Cent target intent must match its bounded entry-relative move')
        object.__setattr__(self, "target_levels", (self.adaptive_target,))
        object.__setattr__(self, "taxonomy_execution_identity", self.lifecycle_id)
        object.__setattr__(self, "taxonomy_opportunity_id", self.opportunity_id)


@dataclass(slots=True)
class _ScalpPositionState:
    symbol: str
    lifecycle_id: str
    generation_id: str
    entry_price: Decimal
    initial_stop: Decimal
    target_price: Decimal
    entered_at: datetime
    peak_bid: Decimal
    profit_state: ProfitState = ProfitState.NO_PROFIT
    full_exit_submitting: bool = False
    cent_target_move: Decimal | None = None
    cent_profit_defense_floor: Decimal | None = None
    last_exit_diagnostic_second: int | None = None
    last_triggered_stop: tuple[str, Decimal] | None = None


@dataclass(frozen=True, slots=True)
class _StreamQuoteSample:
    provider_timestamp: datetime
    last_timestamp: datetime
    last: Decimal
    bid: Decimal
    ask: Decimal
    ask_size: Decimal | None
    session: str


class QuickScalperPaperRuntimeAdapter:
    """PAPER-only orchestration over existing canonical execution services."""

    def __init__(
        self, *, config: QuickScalperConfig,
        bridge: AutonomousPaperExecutionBridge, order_book: PaperOrderBook,
        account_context_source: Callable[[], PaperAccountContext | None],
        position_quantity_source: Callable[[str], Decimal],
        execution_quote_source: Callable[[str], ExecutionQuoteSnapshot | None],
        risk_config: RiskConfig = RiskConfig(),
        entry_quantity_cap: Callable[[str], int | None] | None = None,
        live_trading_enabled: bool = False, environment: str = "PAPER",
        engine: WarriorOpportunityEngine | None = None,
        ownership: SymbolOwnershipRegistry | None = None,
        event_sink: Callable[[str, dict[str, object]], None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        paper_entry_reviewer: Callable[..., object] | None = None,
        paper_entry_review_refresher: Callable[..., object] | None = None,
        observer_context_tap: object | None = None,
    ) -> None:
        if observer_context_tap is not None:
            from app.asset_modules.grok_observer_runtime_tap import RuntimeContextTap
            if not isinstance(observer_context_tap,RuntimeContextTap):
                raise TypeError('Passive RuntimeContextTap required')
        self._observer_context_tap = observer_context_tap
        self.config = config
        self._paper_entry_reviewer = paper_entry_reviewer
        self.bridge = bridge
        self.order_book = order_book
        self.account_context_source = account_context_source
        self.position_quantity_source = position_quantity_source
        self.execution_quote_source = execution_quote_source
        self.risk_config = risk_config
        self._entry_quantity_cap = entry_quantity_cap
        self.live_trading_enabled = bool(live_trading_enabled)
        self.environment = str(environment).strip().upper()
        self.engine = engine or WarriorOpportunityEngine()
        self.ownership = ownership or SymbolOwnershipRegistry()
        self._event_sink = event_sink
        self._clock = clock
        self._snapshots: OrderedDict[
            tuple[str, str], QuickScalpSnapshot
        ] = OrderedDict()
        self._positions: dict[str, _ScalpPositionState] = {}
        self._closed_lifecycles: set[str] = set()
        self._bridge_rejection_reasons = Counter()
        self._exit_failure_reasons = Counter()
        self._exit_progress_reasons = Counter()
        self._current_generation: dict[str, str] = {}
        self._stream_samples: OrderedDict[
            str, deque[_StreamQuoteSample]
        ] = OrderedDict()
        self._stream_generation_started: dict[str, datetime] = {}
        self._lock = RLock()
        self._reconciling = False
        self.scalper = QuickScalper(
            engine=self.engine, ownership=self.ownership, config=config,
            authorize_and_submit=self._authorize_and_submit,
            review_refresher=paper_entry_review_refresher,
        )
        self.reconcile()

    def bind_native_review_callbacks(self, reviewer, refresher):
        """Bind explicit PAPER callbacks before work; never replace pending claims."""
        if not callable(reviewer) or not callable(refresher):
            raise TypeError("Native review callbacks required")
        with self._lock:
            if self.environment != "PAPER" or self.live_trading_enabled or self.scalper._pending_reviews:
                raise ValueError("Native review binding requires quiescent PAPER entries")
            self._paper_entry_reviewer = reviewer
            self.scalper._review_refresher = refresher

    @property
    def enabled(self) -> bool:
        return (
            self.config.enabled and self.environment == "PAPER"
            and not self.live_trading_enabled
        )

    def observe(
        self, point: PointInTimeObservation, candidate: MomentumCandidate,
        *, execution_permitted: bool = True,
    ) -> QuickScalpAssessment | None:
        """Consume existing streaming evaluation; never poll market data."""
        if not self.enabled:
            return None
        with self._lock:
            # Counter-only in the bounded observability sink. This preserves a
            # session-level assessed-symbol total even after raw-event capacity
            # is exhausted, without adding production files or provider calls.
            self._emit("SCALP_ASSESSED", candidate.symbol)
            self._manage_open_position(point, candidate)
            if self._observer_context_tap is not None:
                try:
                    self._observer_context_tap.remember_bars(candidate.symbol,point.bars,
                        known_at=point.evaluation_timestamp or point.observation.timestamp)
                except Exception:
                    pass
            if not execution_permitted:
                return None
            snapshot = self._snapshot(point, candidate)
            if snapshot is None:
                return None
            self._register_opportunity(snapshot, bounded_stream=False)
            preview = self.scalper.policy.assess(snapshot)
            self._emit(
                "SCALP_ARMED", snapshot.symbol,
                generation=snapshot.generation_id,
            )
            self._emit_preview_decision(snapshot, preview)
            # Authorization/submission follows the observable opportunity
            # state. The coordinator reuses the same pure policy assessment
            # and performs at most one authoritative quote request.
            result = self.scalper.observe(snapshot, prepared=(snapshot, preview))
            return result

    def observe_stream_event(
        self, observation: ScannerObservation, *, decision_at: datetime,
        session: str, context: MomentumCandidate | None = None,
        execution_permitted: bool = True,
    ) -> QuickScalpAssessment | None:
        '''Assess fresh stream data without a Warrior setup or bar gate.

        The rolling state is bounded and observational. Authorization still
        crosses the canonical execution quote, risk, ownership, TradingService,
        PAPER gateway, and protection boundaries.
        '''
        if not self.enabled:
            return None
        performance_diagnostics.increment("quick_scalper_stream_observations")
        symbol = observation.symbol.strip().upper()
        with self._lock:
            self._emit('SCALP_ASSESSED', symbol)
            performance_diagnostics.increment("quick_scalper_assessments")
            snapshot = self._stream_snapshot(
                observation, decision_at=decision_at, session=session,
                context=context,
            )
            self._manage_open_position_values(
                symbol=symbol, executable_bid=observation.bid,
                quote_timestamp=observation.quote_timestamp,
                observed_at=decision_at,
                momentum_stalled=(
                    snapshot is None
                    or snapshot.velocity_cents_per_minute <= ZERO
                ),
            )
            if not execution_permitted or snapshot is None:
                return None
            self._register_opportunity(snapshot, bounded_stream=True)
            performance_diagnostics.increment("quick_scalper_opportunities")
            preview = self.scalper.policy.assess(snapshot)
            if self._observer_context_tap is not None:
                try:self._observer_context_tap.record_scalper_preview(snapshot,preview)
                except Exception:pass
            self._emit(
                'SCALP_ARMED', snapshot.symbol,
                generation=snapshot.generation_id,
            )
            if preview.decision is ScalpDecision.EXECUTABLE:
                performance_diagnostics.increment("quick_scalper_executable")
            else:
                self._increment_initial_reason(preview.reason)
                if preview.decision is ScalpDecision.REJECTED_HARD_SAFETY:
                    performance_diagnostics.increment("quick_scalper_rejections")
            self._emit_preview_decision(snapshot, preview)
            return self.scalper.observe(snapshot, prepared=(snapshot, preview))

    def _register_opportunity(
        self, snapshot: QuickScalpSnapshot, *, bounded_stream: bool,
    ) -> None:
        """Register a generation and emit its opportunity before assessment.

        Bar-based observations keep their historical snapshot retention.
        Streaming observations preserve the bounded LRU behavior. Do not
        change this ordering relative to authorization or the event sink.
        """
        self._record_generation(snapshot)
        key = (snapshot.symbol, snapshot.generation_id)
        self._snapshots[key] = snapshot
        if bounded_stream:
            self._snapshots.move_to_end(key)
            while len(self._snapshots) > _MAX_STREAM_SYMBOLS * 2:
                self._snapshots.popitem(last=False)
        self._emit(
            "SCALP_OPPORTUNITY", snapshot.symbol,
            generation=snapshot.generation_id,
        )

    def _record_generation(self, snapshot: QuickScalpSnapshot) -> None:
        """Invalidate a superseded setup before recording the new generation.

        Kept separate from snapshot retention: stream snapshots have a bounded
        ordered cache, while bar observations retain their existing behavior.
        """
        prior = self._current_generation.get(snapshot.symbol)
        if prior is not None and prior != snapshot.generation_id:
            self._emit(
                "SCALP_INVALIDATED", snapshot.symbol,
                generation=prior, reason="SETUP_SUPERSEDED",
            )
        self._current_generation[snapshot.symbol] = snapshot.generation_id

    def _emit_preview_decision(
        self, snapshot: QuickScalpSnapshot, preview: QuickScalpAssessment,
    ) -> None:
        """Use the same event taxonomy for bar and stream observations.

        This only emits diagnostics. The separate policy assessment and
        canonical authorization/order sequence remain unchanged.
        """
        event = (
            "SCALP_EXECUTABLE"
            if preview.decision is ScalpDecision.EXECUTABLE
            else "SCALP_EXECUTION_WAIT"
            if preview.decision is ScalpDecision.WAIT
            else "SCALP_REJECTED"
        )
        self._emit(
            event, snapshot.symbol, generation=snapshot.generation_id,
            reason=preview.reason,
        )

    def current_opportunity(self, symbol: str):
        """Return the immutable generation-bound projection for GUI use."""
        return self.engine.get(symbol)

    def resolve_native_review(self, resolution, *, at):
        """Resolve receipts under native serialization, with canonical checks."""
        from app.asset_modules.grok_runtime_handoff import ReviewResolution
        from app.asset_modules.engine_catalog import EngineId
        if not isinstance(resolution, ReviewResolution) or resolution.entry.prepared.candidate.engine is not EngineId.SCALPER:
            return False
        with self._lock:
            key = resolution.entry.prepared.candidate.candidate_id
            pending = self.scalper._pending_reviews.get(key)
            if pending is None and resolution.state in {"ACKNOWLEDGED", "POSITION_CLOSED"}:
                pending = self.scalper._pending_reviews.get("UNCERTAIN|" + resolution.entry.prepared.candidate.lifecycle_id)
            order_request = resolution.entry.prepared.placement.order
            if pending is None or (order_request.symbol, order_request.strategy_lifecycle_id) != (pending[0], pending[2]):
                return False
            if resolution.state == "ACKNOWLEDGED":
                if self.adopt_acknowledged_entry(resolution.entry.prepared.placement, resolution.result) is not True:
                    return False
                done = self.scalper._resolve_review(resolution, at=at, adopted=True)
            elif resolution.state == "POSITION_CLOSED":
                try:
                    if self.bridge.adopt_entry_acknowledgement(resolution.entry.prepared.placement, resolution.result) is not True:
                        return False
                    order = self.order_book.get(resolution.result.broker_order_id)
                    lifecycle = resolution.entry.prepared.candidate.lifecycle_id
                    orders = [o for o in self.order_book.history() if o.request.strategy_lifecycle_id == lifecycle]
                    net = sum((o.filled_quantity * (1 if o.request.side.value == "BUY" else -1) for o in orders), Decimal(0))
                    if not order.is_terminal or net != 0:
                        return False
                    if any(o.filled_quantity and o.average_fill_price is None for o in orders):
                        return False
                    pnl = sum((o.filled_quantity * o.average_fill_price * (1 if o.request.side.value == "SELL" else -1)
                        for o in orders if o.filled_quantity), Decimal(0))
                    filled = any(o.filled_quantity for o in orders if o.request.side.value == "BUY")
                    done = self.scalper._resolve_review(resolution, at=at, closed_pnl=pnl,
                        record_close=filled and lifecycle not in self._closed_lifecycles)
                    if done and filled:
                        self._closed_lifecycles.add(lifecycle)
                except Exception:
                    return False
            elif resolution.state == "NO_ORDER":
                if resolution.result is not None and (resolution.result.success
                        or resolution.result.metadata.get("controller_reason") == "CONTROLLER_UNAVAILABLE"):
                    return False
                done = self.scalper._resolve_review(resolution, at=at)
            else:
                return False
            if done:
                self._emit("SCALP_REVIEW_RESOLVED", resolution.entry.prepared.placement.order.symbol,
                    lifecycle=resolution.entry.prepared.candidate.lifecycle_id, state=resolution.state)
            return done

    def adopt_acknowledged_entry(self, placement, result) -> bool:
        """Rebuild management from an acknowledged owned entry; never buy again."""
        from app.order_placement import OrderPlacementRequest, OrderPlacementResult
        if (not isinstance(placement, OrderPlacementRequest)
                or not isinstance(result, OrderPlacementResult) or not result.success
                or placement.order.metadata.get("strategy_owner") != OWNER):
            return False
        with self._lock:
            try:
                target = self._decimal(placement.order.metadata.get("adaptive_target"))
                if target is None or not target.is_finite() or target <= placement.order.limit_price:
                    return False
                if self.bridge.adopt_entry_acknowledgement(placement, result, require_active=True) is not True:
                    return False
                self.reconcile(placement.order.symbol)
                return self.ownership.owner(placement.order.symbol) == (
                    StrategyOwner.QUICK_SCALPER, placement.order.strategy_lifecycle_id)
            except Exception:
                return False

    def observe_paper_event(self, event: object) -> None:
        symbol = str(getattr(event, "symbol", "") or "").strip().upper()
        if symbol:
            with self._lock:
                order_view = getattr(event, "order", None)
                order_id = getattr(order_view, "order_id", None)
                try:
                    order = (
                        self.order_book.get(order_id)
                        if order_id is not None else None
                    )
                except Exception:
                    order = None
                if (
                    order is not None
                    and str(order.request.metadata.get(
                        "strategy_owner", "",
                    )).upper() == OWNER
                    and getattr(event, "fill", None) is not None
                ):
                    name = (
                        "SCALP_PARTIAL_FILL"
                        if order.request.side is OrderSide.BUY
                        else "SCALP_EXIT_FILLED"
                    )
                    self._emit(
                        name, symbol,
                        generation=order.request.strategy_lifecycle_id,
                        qty=int(getattr(event.fill, "quantity", 0)),
                    )
                self.reconcile(symbol)

    def reconcile(self, symbol: str | None = None) -> None:
        """Rebuild ownership/protection solely from canonical order history."""
        with self._lock:
            # Gateway submissions emit events synchronously before returning
            # their acknowledgement. Do not reconcile an unfinished bracket
            # transition recursively through the desktop event sink.
            if self._reconciling:
                return
            self._reconciling = True
            try:
                self._reconcile(symbol)
            finally:
                self._reconciling = False

    def _reconcile(self, symbol: str | None = None) -> None:
        wanted = None if symbol is None else symbol.strip().upper()
        lifecycles: dict[str, list[object]] = {}
        for order in self.order_book.history():
            owner = str(order.request.metadata.get("strategy_owner", "")).upper()
            identity = order.request.strategy_lifecycle_id
            if owner != OWNER or not identity:
                continue
            if wanted is not None and order.symbol != wanted:
                continue
            lifecycles.setdefault(identity, []).append(order)
        for identity, orders in lifecycles.items():
            current_symbol = orders[0].symbol
            buys = [item for item in orders if item.request.side is OrderSide.BUY]
            if not buys:
                continue
            entry = min(buys, key=lambda item: (item.created_at, item.order_id))
            net = sum(
                (item.filled_quantity if item.request.side is OrderSide.BUY
                 else -item.filled_quantity for item in orders), ZERO,
            )
            working = any(not item.is_terminal for item in orders)
            completed_exit = any(
                item.request.side is OrderSide.SELL
                and item.filled_quantity > ZERO for item in orders
            )
            if net == ZERO and completed_exit and working:
                self.bridge.cancel_flat_lifecycle_orders(
                    current_symbol, identity, strategy_owner=OWNER,
                )
                working = any(
                    not item.is_terminal
                    for item in self.order_book.history()
                    if item.request.strategy_lifecycle_id == identity
                    and item.symbol == current_symbol
                    and str(item.request.metadata.get("strategy_owner", "")).upper() == OWNER
                )
            if net > ZERO or working:
                self.ownership.acquire(
                    current_symbol, StrategyOwner.QUICK_SCALPER, identity,
                )
            if net > ZERO:
                entry_price = self._weighted_entry(buys)
                metadata = entry.request.metadata
                stop = self._decimal(metadata.get("structural_stop"))
                target = self._decimal(metadata.get("adaptive_target"))
                cent_move = self._decimal(metadata.get('scalp_cent_target_move'))
                defense_floor = self._decimal(metadata.get('scalp_cent_profit_defense_floor'))
                if defense_floor != Decimal('0.05'):
                    defense_floor = None
                if cent_move is not None:
                    if entry_price is None or not cent_move.is_finite() or not Decimal('0.05') <= cent_move <= Decimal('0.10'):
                        continue
                    target = entry_price + cent_move
                if entry_price is None or stop is None or target is None:
                    continue
                generation = str(
                    metadata.get("generation_id")
                    or metadata.get("opportunity_id") or identity
                )
                state = self._positions.get(current_symbol)
                entered_at = min(
                    (fill.timestamp for item in buys for fill in item.fills),
                    default=entry.updated_at,
                )
                if state is None or state.lifecycle_id != identity:
                    state = _ScalpPositionState(
                        current_symbol, identity, generation, entry_price, stop,
                        target, entered_at, entry_price,
                        cent_target_move=cent_move,
                        cent_profit_defense_floor=defense_floor,
                    )
                    self._positions[current_symbol] = state
                else:
                    # Additional partial fills can change the actual weighted
                    # entry for either scalp profile. Profit R and giveback
                    # defense must use the reconciled fill ledger, not the
                    # first partial fill's entry price.
                    state.entry_price = entry_price
                    if cent_move is not None:
                        state.target_price = target
                        state.cent_target_move = cent_move
                if any(not item.is_terminal for item in buys):
                    self.engine.mark_partially_filled(
                        current_symbol, generation, at=self._clock(),
                    )
                else:
                    self.engine.mark_entered(
                        current_symbol, generation, at=self._clock(),
                    )
                self._ensure_protection(state, int(net))
            elif not working:
                prior_state = self._positions.pop(current_symbol, None)
                self.ownership.release(
                    current_symbol, StrategyOwner.QUICK_SCALPER, identity,
                )
                if (
                    prior_state is not None
                    and identity not in self._closed_lifecycles
                ):
                    self.scalper.guard.record_close(
                        current_symbol, self._clock(),
                        self._realized_pnl(orders),
                    )
                    self._closed_lifecycles.add(identity)
                self._emit("SCALP_COMPLETED", current_symbol,
                           generation=identity)
                self.engine.complete(
                    current_symbol,
                    prior_state.generation_id if prior_state is not None else identity,
                    at=self._clock(),
                )

    def _ensure_protection(
        self, state: _ScalpPositionState, quantity: int,
    ) -> None:
        # A full exit uses the bridge's market liquidation. Rebuilding the normal
        # target during its acknowledgement or partial fills can replace that
        # liquidation order and send the remaining inventory back to holding.
        # Inspect durable orders as well so restart recovery preserves exits.
        if state.full_exit_submitting or any(
            order.request.strategy_lifecycle_id == state.lifecycle_id
            and order.request.side is OrderSide.SELL
            and order.request.execution_reason in {
                "SCALP_MAX_HOLD", "SCALP_MOMENTUM_STALL",
            }
            for order in self.order_book.open_orders_for_symbol(state.symbol)
        ):
            return
        triggered = [order for order in self.order_book.open_orders_for_symbol(state.symbol)
            if order.request.strategy_lifecycle_id == state.lifecycle_id
            and order.request.side is OrderSide.SELL
            and order.request.order_type is OrderType.STOP
            and order.request.metadata.get("strategy_owner") == OWNER
            and order.request.metadata.get("stop_triggered") is True]
        if len(triggered) == 1 and quantity > 0 and triggered[0].remaining_quantity == Decimal(quantity):
            # An activated stop is already liquidating exactly the remaining
            # inventory. Preserve it through partial fills and rebounds; do
            # not submit a replacement stop or recreate its cancelled target.
            stop = triggered[0]
            identity = (stop.order_id, stop.remaining_quantity)
            if state.last_triggered_stop != identity:
                state.last_triggered_stop = identity
                self._exit_progress_reasons['TRIGGERED_STOP_WORKING'] += 1
                self._emit('SCALP_EXIT_IN_PROGRESS', state.symbol,
                    generation=state.generation_id, reason='TRIGGERED_STOP_WORKING', qty=quantity)
                try:
                    recorder = getattr(self._observer_context_tap, '_journal', None)
                    if recorder is not None:
                        recorder.submit('SCALPER_EXIT_IN_PROGRESS', dict(symbol=state.symbol,
                            lifecycle_id=state.lifecycle_id, order_id=stop.order_id,
                            remaining_quantity=str(stop.remaining_quantity), reason='TRIGGERED_STOP_WORKING'))
                except Exception:
                    pass
            return
        # A reconciliation (including a later partial fill) must not ask the
        # canonical gateway to lower an already working profit-defense stop.
        # Use only the protective SELL STOP for this lifecycle.
        protection = self.bridge.ensure_exit(
            state.symbol, quantity, self._current_stop(state), "STOP",
            state.lifecycle_id, strategy_owner=OWNER,
        )
        if not protection.requested_order_active:
            self._exit_failure_evidence(state, "STOP", protection)
            return
        target = self.bridge.ensure_exit(
            state.symbol, quantity, state.target_price, "SCALP_TARGET",
            state.lifecycle_id, target_stage_only=True, strategy_owner=OWNER,
        )
        if target.request_succeeded:
            self._emit("SCALP_PROTECTION_ACTIVE", state.symbol,
                       generation=state.generation_id, qty=quantity)
            self.engine.mark_protected(
                state.symbol, state.generation_id, at=self._clock(),
            )
            self.engine.mark_managing(
                state.symbol, state.generation_id, at=self._clock(),
            )

    def _authorize_and_submit(
        self, assessed: QuickScalpAssessment,
    ) -> CanonicalScalpSubmission:
        opportunity = assessed.opportunity
        source = self._snapshots.get(
            (opportunity.symbol, opportunity.generation_id)
        )
        if not self.enabled or source is None:
            return CanonicalScalpSubmission(
                False, False, False, False, "PAPER_ONLY_DISABLED",
            )
        stale_preview_refresh = assessed.reason == "PROVIDER_DATA_STALE"
        if stale_preview_refresh:
            performance_diagnostics.increment(
                "quick_scalper_stale_preview_refresh_attempts"
            )
        # Exactly one authoritative confirmation call per authorization.
        performance_diagnostics.increment("quick_scalper_authorization_attempts")
        quote = self.execution_quote_source(opportunity.symbol)
        if quote is None:
            performance_diagnostics.increment("quick_scalper_execution_quote_unavailable")
            performance_diagnostics.increment("quick_scalper_rejections")
            return CanonicalScalpSubmission(
                False, False, False, False, "EXECUTION_QUOTE_UNAVAILABLE",
            )
        if stale_preview_refresh:
            performance_diagnostics.increment(
                "quick_scalper_stale_preview_refresh_available"
            )
        evaluated_at = self._clock()
        window = scalp_entry_window(evaluated_at, self.config.maximum_holding_seconds,
            extended_sessions='AFTER_HOURS' in self.config.allowed_sessions)
        if window is None or evaluated_at >= window[1] or source.session != window[0]:
            performance_diagnostics.increment("quick_scalper_rejections")
            self._record_quote_decision(evaluated_at, quote, "REJECTED", "SCALP_SESSION_WINDOW")
            return CanonicalScalpSubmission(False, False, False, False, "SCALP_SESSION_WINDOW")
        refreshed = replace(
            source, decision_at=evaluated_at, observed_at=evaluated_at,
            last=quote.last, bid=quote.bid, ask=quote.ask,
            last_timestamp=quote.last_timestamp,
            bid_timestamp=quote.bid_timestamp, ask_timestamp=quote.ask_timestamp,
            observed_bid_advance=(
                None if source.observed_bid_advance is None else
                source.observed_bid_advance + quote.bid - source.bid
            ),
            observed_ask_advance=(
                None if source.observed_ask_advance is None else
                source.observed_ask_advance + quote.ask - source.ask
            ),
        )
        confirmed = self.scalper.policy.assess(refreshed)
        if self._observer_context_tap is not None:
            try:
                from app.asset_modules.engine_catalog import EngineId
                self._observer_context_tap.record(engine=EngineId.SCALPER,quote=quote,
                    source=self.execution_quote_source,at=evaluated_at,preview=source,
                    baseline_result=('ENTRY_CANDIDATE' if confirmed.decision is ScalpDecision.EXECUTABLE
                                     else 'WAIT' if confirmed.decision is ScalpDecision.WAIT else 'BLOCKED'),
                    setup_state=('TRIGGERED' if confirmed.decision is ScalpDecision.EXECUTABLE
                                 else 'FORMING' if confirmed.decision is ScalpDecision.WAIT else 'UNKNOWN'))
            except Exception:
                pass
        if (
            confirmed.decision is not ScalpDecision.EXECUTABLE
            and confirmed.reason == "PROVIDER_DATA_STALE"
        ):
            limit_ms = int(
                self.config.provider_freshness_seconds * Decimal("1000")
            )
            performance_diagnostics.record_quick_scalper_freshness(
                last_age_ms=int(
                    (evaluated_at - quote.last_timestamp).total_seconds() * 1000
                ),
                bid_age_ms=int(
                    (evaluated_at - quote.bid_timestamp).total_seconds() * 1000
                ),
                ask_age_ms=int(
                    (evaluated_at - quote.ask_timestamp).total_seconds() * 1000
                ),
                limit_ms=limit_ms,
            )
        if confirmed.decision is ScalpDecision.EXECUTABLE and stale_preview_refresh:
            performance_diagnostics.increment(
                "quick_scalper_stale_preview_refresh_advanced"
            )
        if confirmed.decision is not ScalpDecision.EXECUTABLE:
            diagnostic = dict(symbol=refreshed.symbol,
                reason=confirmed.reason,
                preview_bid_at=source.bid_timestamp,
                confirmation_bid_at=quote.bid_timestamp,
                bid_age_seconds=Decimal(str((evaluated_at-quote.bid_timestamp).total_seconds())),
                ask_age_seconds=Decimal(str((evaluated_at-quote.ask_timestamp).total_seconds())),
                book_regressed=(quote.bid_timestamp < source.bid_timestamp
                    or quote.ask_timestamp < source.ask_timestamp),
                target_move=confirmed.target_move,
                round_trip_cost=confirmed.round_trip_cost,
                expected_move=confirmed.expected_move,
                required_bid_move=confirmed.required_bid_move)
            if self._observer_context_tap is not None:
                try:
                    self._observer_context_tap.record_scalper_confirmation(diagnostic)
                except Exception:
                    pass
            self._emit('SCALP_REJECTED', refreshed.symbol, reason=confirmed.reason)
            performance_diagnostics.increment("quick_scalper_reconfirm_not_executable")
            self._increment_reconfirm_reason(confirmed.reason)
            self._record_quote_decision(
                evaluated_at, quote, "REJECTED", confirmed.reason,
            )
            performance_diagnostics.increment("quick_scalper_rejections")
            return CanonicalScalpSubmission(
                False, False, False, False, confirmed.reason,
            )
        account = self.account_context_source()
        if account is None:
            performance_diagnostics.increment("quick_scalper_account_unavailable")
            performance_diagnostics.increment("quick_scalper_rejections")
            return CanonicalScalpSubmission(
                False, False, False, False, "ACCOUNT_UNAVAILABLE",
            )
        risk = quote.ask - refreshed.structural_stop
        if self.config.cent_fill_anchored_economics:
            risk += (confirmed.round_trip_cost-(quote.ask-quote.bid))/2
        sized = size_execution_position(
            symbol=refreshed.symbol, reference_price=quote.ask,
            risk_per_share=risk, account_equity=account.equity,
            buying_power=account.buying_power,
            allowed_symbols=account.allowed_symbols,
            # This explicit mode grants only this enabled, internally assessed
            # PAPER path dynamic authority. Warrior-only and static modes keep
            # requiring allowlist membership for QuickScalper.
            symbol_authorized=(
                account.symbol_authorization_mode
                is PaperSymbolAuthorizationMode.DYNAMIC_WARRIOR_AND_QUICK_SCALPER
                or refreshed.symbol in account.allowed_symbols
            ),
            existing_exposure=account.existing_exposure,
            exposure_limit=account.exposure_limit,
            risk_engine_approved=account.risk_engine_approved,
            broker_restriction=account.broker_restriction,
            config=self.risk_config,
            quantity_cap=resolve_entry_quantity_cap(self._entry_quantity_cap, refreshed.symbol),
            diagnostic=self._risk_diagnostic,
        )
        if not sized.approved:
            performance_diagnostics.increment("quick_scalper_risk_rejected")
            performance_diagnostics.increment("quick_scalper_rejections")
            self._record_quote_decision(
                evaluated_at, quote, "REJECTED", "RISK_REJECTED",
            )
            return CanonicalScalpSubmission(
                False, False, False, False, "RISK_REJECTED",
            )
        shares = sized.shares
        if source.executable_ask_size is not None:
            executable_cap = int((
                source.executable_ask_size
                * self.config.maximum_top_of_book_participation_fraction
            ).to_integral_value(rounding=ROUND_FLOOR))
            shares = min(shares, executable_cap)
            if shares <= 0:
                performance_diagnostics.increment("quick_scalper_insufficient_executable_size")
                performance_diagnostics.increment("quick_scalper_rejections")
                self._record_quote_decision(
                    evaluated_at, quote, 'REJECTED',
                    'INSUFFICIENT_EXECUTABLE_SIZE',
                )
                return CanonicalScalpSubmission(
                    False, False, False, False,
                    'INSUFFICIENT_EXECUTABLE_SIZE',
                )
        lifecycle = confirmed.opportunity.lifecycle_id
        opportunity_id = (
            f"QUICK_SCALPER|{refreshed.symbol}|{refreshed.generation_id}"
        )
        intent = QuickScalperExecutionIntent(
            symbol=refreshed.symbol, timestamp=evaluated_at,
            setup_type=refreshed.setup_type,
            entry_session_deadline=window[1],
            extended_entry_sessions='AFTER_HOURS' in self.config.allowed_sessions,
            maximum_holding_seconds=self.config.maximum_holding_seconds,
            session=refreshed.session, entry_trigger=quote.ask,
            reference_price=quote.ask, stop_price=refreshed.structural_stop,
            risk_per_share=risk, adaptive_target=confirmed.target_price,
            lifecycle_id=lifecycle, opportunity_id=opportunity_id,
            generation_id=refreshed.generation_id,
            authorization_id=uuid4().hex, execution_quote_id=uuid4().hex,
            execution_quote_timestamp=quote.confirmed_at or evaluated_at,
            provider_last_timestamp=quote.last_timestamp,
            provider_bid_timestamp=quote.bid_timestamp,
            provider_ask_timestamp=quote.ask_timestamp,
            execution_bid=quote.bid,
            execution_cost=confirmed.round_trip_cost,
            expected_move=confirmed.expected_move,
            required_bid_move=confirmed.required_bid_move,
            net_target_reward_r=confirmed.opportunity.remaining_final_target_r,
            short_horizon_range=refreshed.short_horizon_range,
            velocity_cents_per_minute=refreshed.velocity_cents_per_minute,
            stream_sample_count=refreshed.stream_sample_count,
            stream_elapsed_seconds=refreshed.stream_elapsed_seconds,
            observed_bid_advance=refreshed.observed_bid_advance,
            momentum_confidence=confirmed.momentum_confidence,
            required_net_target_reward_r=confirmed.required_net_target_reward_r,
            stream_upward_updates=refreshed.stream_upward_updates,
            stream_price_change_updates=refreshed.stream_price_change_updates,
            observed_ask_advance=refreshed.observed_ask_advance,
            cent_target_move=(confirmed.target_move if self.config.cent_target_minimum is not None else None),
            cent_profit_defense_floor=self.config.cent_profit_defense_floor,
            support_source=refreshed.support_source,
            support_timestamp=refreshed.support_timestamp,
        )
        if self._paper_entry_reviewer is not None:
            from app.asset_modules.grok_native_review import NativeReviewReceipt
            try:
                receipt = self._paper_entry_reviewer(intent, shares, risk * shares)
                if isinstance(receipt, NativeReviewReceipt) and receipt.pending and len(receipt.candidate_ids) == 1:
                    self._emit("SCALP_REVIEW_PENDING", refreshed.symbol, generation=refreshed.generation_id)
                    performance_diagnostics.record_entry_funnel(refreshed.symbol,
                        stage="ENTRY_REVIEW_PENDING", outcome="PENDING_REVIEW", timestamp=evaluated_at,
                        lifecycle_id=lifecycle)
                    return CanonicalScalpSubmission(False, True, False, False,
                        "AI_REVIEW_PENDING", lifecycle, review_pending=True,
                        review_candidate_id=receipt.candidate_ids[0])
                if isinstance(receipt, NativeReviewReceipt) and receipt.state == "NOT_SENT" and receipt.reason == "BUSY":
                    return CanonicalScalpSubmission(False, False, False, False,
                        "AI_REVIEW_BUSY", lifecycle, recoverable=True)
                if not isinstance(receipt, NativeReviewReceipt) or receipt.pending:
                    raise ValueError("Unbound review outcome")
            except Exception:
                # An explicit reviewer may have entered dispatch before failing.
                # Preserve the claim; never fall back to another buy.
                return CanonicalScalpSubmission(False, True, False, False,
                    "AI_REVIEW_RECONCILIATION_REQUIRED", lifecycle, review_pending=True,
                    review_candidate_id="UNCERTAIN|" + lifecycle)
            return CanonicalScalpSubmission(False, False, False, False,
                "AI_REVIEW_NOT_SENT", lifecycle)
        self._emit(
            "SCALP_ORDER_INTENT", refreshed.symbol,
            generation=refreshed.generation_id, qty=shares,
        )
        performance_diagnostics.increment("quick_scalper_bridge_reached")
        decision = self.bridge.submit_entry_decision(
            intent, shares, risk * shares,
            opportunity_id=opportunity_id, opportunity_anchor=quote.ask,
            provenance="QUICK_SCALPER_CANONICAL_ENTRY",
        )
        accepted = (
            decision.result is PaperEntryAuthorizationResult.AUTHORIZED
        )
        if not accepted:
            self._bridge_rejection_reasons[decision.reason.value]+=1
            service_reason=(getattr(self.bridge.trading_service, 'last_reason', None)
                if getattr(decision,'submission_attempted',False) and hasattr(self.bridge,'trading_service') else None)
            if isinstance(service_reason,str) and service_reason.isupper() and len(service_reason)<=80 and len(self._bridge_rejection_reasons)<64:
                self._bridge_rejection_reasons['CONTROLLER_'+service_reason]+=1
            performance_diagnostics.record_entry_funnel(symbol=refreshed.symbol,stage='SCALPER_BRIDGE_REJECTED',
                outcome='REJECTED',reason=decision.reason.value,timestamp=evaluated_at,
                controller_reason=service_reason,lifecycle_id=lifecycle)
        performance_diagnostics.increment(
            "quick_scalper_bridge_authorized"
            if accepted else "quick_scalper_bridge_rejected"
        )
        self._record_quote_decision(
            evaluated_at, quote, "ACCEPTED" if accepted else "REJECTED",
            None if accepted else decision.reason.value,
        )
        self._emit(
            "SCALP_AUTHORIZED" if accepted else "SCALP_REJECTED",
            refreshed.symbol, generation=refreshed.generation_id,
            qty=shares, reason=decision.reason.value,
        )
        if accepted:
            performance_diagnostics.increment("quick_scalper_orders_submitted")
            self._emit(
                "SCALP_ORDER_SUBMITTED", refreshed.symbol,
                generation=refreshed.generation_id, qty=shares,
                reason=decision.reason.value,
            )
        return CanonicalScalpSubmission(
            accepted, decision.order_constructed, accepted, False,
            decision.reason.value, lifecycle, decision.placement_decision,
        )

    def _stream_snapshot(
        self, observation: ScannerObservation, *, decision_at: datetime,
        session: str, context: MomentumCandidate | None,
    ) -> QuickScalpSnapshot | None:
        symbol = observation.symbol.strip().upper()
        quote_timestamp = observation.quote_timestamp
        last_timestamp = observation.last_price_timestamp
        if (
            not observation.tradable or observation.halted
            or observation.bid is None or observation.ask is None
            or quote_timestamp is None or last_timestamp is None
        ):
            return None
        sample = _StreamQuoteSample(
            quote_timestamp, last_timestamp, observation.price,
            observation.bid, observation.ask, observation.ask_size,
            session.strip().upper(),
        )
        samples = self._stream_samples.get(symbol)
        if samples is None:
            if len(self._stream_samples) >= _MAX_STREAM_SYMBOLS:
                evicted, _ = self._stream_samples.popitem(last=False)
                self._stream_generation_started.pop(evicted, None)
            samples = deque(maxlen=_MAX_STREAM_SAMPLES)
            self._stream_samples[symbol] = samples
        else:
            self._stream_samples.move_to_end(symbol)
        if samples and quote_timestamp < samples[-1].provider_timestamp:
            return None
        if (
            samples
            and (quote_timestamp - samples[-1].provider_timestamp > _STREAM_WINDOW
                 or sample.session != samples[-1].session)
        ):
            samples.clear()
            self._stream_generation_started.pop(symbol, None)
        if samples and quote_timestamp == samples[-1].provider_timestamp:
            # Retain the latest quote at that provider instant without making
            # repeated callbacks look like independent confirmations.
            samples[-1] = sample
        else:
            samples.append(sample)
        cutoff = quote_timestamp - _STREAM_WINDOW
        while samples and samples[0].provider_timestamp < cutoff:
            samples.popleft()
        if len(samples) < 2:
            self._stream_generation_started[symbol] = quote_timestamp
            return None
        first = samples[0]
        elapsed = Decimal(str(
            (quote_timestamp - first.provider_timestamp).total_seconds()
        ))
        if elapsed <= ZERO:
            return None
        move = observation.bid - first.bid
        if move <= ZERO:
            return None
        velocity = move * Decimal('60') / elapsed
        percent_velocity = (
            velocity / first.ask * Decimal('100')
            if first.ask > ZERO else ZERO
        )
        window_low = min(item.bid for item in samples)
        structural_stop = window_low
        support_source = 'WINDOW_LOW'
        support_timestamp = None
        if self.config.cent_pullback_support_enabled:
            # Risk is anchored to an actual, subsequently confirmed local
            # pullback, independently of the earlier impulse measurement.
            # No price is invented or moved merely to fit the cent ceiling.
            support = self._confirmed_cent_support(samples,
                allow_plateau=self.config.cent_fill_anchored_economics)
            if support is not None:
                structural_stop, support_timestamp = support
                support_source = 'CONFIRMED_MICRO_PULLBACK'
        if structural_stop <= ZERO or structural_stop >= observation.ask:
            return None
        short_range = max(item.bid for item in samples) - window_low
        changes = [right.bid - left.bid for left, right in zip(samples, list(samples)[1:])]
        generation_started = self._stream_generation_started.setdefault(
            symbol, first.provider_timestamp,
        )
        generation = sha256(
            f'{symbol}|{sample.session}|{generation_started.isoformat()}|QUICK_SCALP_STREAM'.encode(
                'utf-8'
            )
        ).hexdigest()[:24]
        relative_volume = ZERO
        relative_volume_status = 'UNAVAILABLE'
        if observation.average_30_day_volume > ZERO:
            relative_volume = (
                observation.current_volume / observation.average_30_day_volume
            )
            relative_volume_status = 'AVAILABLE'
        setup_quality = ZERO
        momentum_priority = ZERO
        catalyst_context = observation.catalyst_status.value
        if context is not None:
            setup_quality = context.score.total
            momentum_priority = context.momentum_priority
            catalyst_context = context.catalyst_status.value
            status = getattr(context, 'relative_volume_status', None)
            if status is not None:
                relative_volume_status = status
                relative_volume = context.relative_volume
        return QuickScalpSnapshot(
            symbol=symbol, generation_id=generation,
            setup_type='QUICK_SCALP_STREAM',
            observed_at=observation.timestamp, decision_at=decision_at,
            last=observation.price, bid=observation.bid, ask=observation.ask,
            last_timestamp=last_timestamp,
            bid_timestamp=quote_timestamp, ask_timestamp=quote_timestamp,
            structural_stop=structural_stop,
            short_horizon_range=short_range,
            stream_sample_count=len(samples), stream_elapsed_seconds=elapsed,
            observed_bid_advance=move,
            observed_ask_advance=observation.ask - first.ask,
            stream_upward_updates=sum(change > ZERO for change in changes),
            stream_price_change_updates=sum(change != ZERO for change in changes),
            velocity_cents_per_minute=velocity,
            velocity_percent_per_minute=percent_velocity,
            relative_volume=relative_volume,
            dollar_liquidity=observation.price * observation.current_volume,
            setup_quality=setup_quality,
            momentum_priority=momentum_priority,
            catalyst_context=catalyst_context,
            session=session,
            relative_volume_status=relative_volume_status,
            executable_ask_size=observation.ask_size,
            support_source=support_source,
            support_timestamp=support_timestamp,
        )

    @staticmethod
    def _confirmed_cent_support(samples, *, allow_plateau=False):
        """Most recent strict trough with a later bounce and no subsequent touch.

        Samples already represent distinct, nonregressing provider instants in
        the native 30-second window. A monotonic rise, repeated same-instant
        callbacks, broken trough or unconfirmed last sample supplies no support.
        """
        values = list(samples)
        if allow_plateau:
            # Collapse only adjacent equal-price provider observations. Retain
            # the LAST timestamp of the trough, so a later distinct bounce is
            # still mandatory. A later retouch remains a new, unconfirmed low.
            compressed = []
            for value in values:
                if compressed and compressed[-1].bid == value.bid:
                    compressed[-1] = value
                else:
                    compressed.append(value)
            values = compressed
        later_low = values[-1].bid if values else ZERO
        for index in range(len(values)-2, 0, -1):
            low = values[index]
            if values[index-1].bid > low.bid and later_low > low.bid:
                return low.bid, low.provider_timestamp
            later_low = min(later_low, low.bid)
        return None

    def _snapshot(
        self, point: PointInTimeObservation, candidate: MomentumCandidate,
    ) -> QuickScalpSnapshot | None:
        obs = point.observation
        velocity = candidate.price_velocity_cents_1m
        percent_velocity = candidate.price_velocity_percent_1m
        if (
            not candidate.tradable
            or candidate.halted or obs.bid is None or obs.ask is None
            or velocity is None or velocity <= ZERO
            or percent_velocity is None or percent_velocity <= ZERO
            or not point.bars
        ):
            return None
        evaluated_at = point.evaluation_timestamp or self._clock()
        last_ts = point.last_price_observed_at or obs.last_price_timestamp
        quote_ts = point.quote_observed_at or obs.quote_timestamp
        if last_ts is None or quote_ts is None:
            return None
        recent = point.bars[-3:]
        structural_stop = min(bar.low for bar in recent)
        if structural_stop <= ZERO or structural_stop >= obs.ask:
            return None
        short_range = max(bar.high for bar in recent) - structural_stop
        # Quick Scalper generation identity is independent of Warrior setup
        # maturity and replacement. The completed-bar structure remains stable
        # across streaming reevaluation of the same scalp opportunity.
        material = (
            f"{candidate.symbol}|{recent[-1].timestamp.isoformat()}|"
            f"{structural_stop}"
        )
        generation = sha256(material.encode("utf-8")).hexdigest()[:24]
        return QuickScalpSnapshot(
            symbol=candidate.symbol, generation_id=generation,
            setup_type="QUICK_SCALP_MOMENTUM",
            observed_at=obs.timestamp, decision_at=evaluated_at,
            last=obs.price, bid=obs.bid, ask=obs.ask,
            last_timestamp=last_ts, bid_timestamp=quote_ts,
            ask_timestamp=quote_ts, structural_stop=structural_stop,
            short_horizon_range=short_range,
            velocity_cents_per_minute=velocity,
            velocity_percent_per_minute=percent_velocity,
            relative_volume=candidate.relative_volume,
            dollar_liquidity=candidate.dollar_volume,
            setup_quality=candidate.score.total,
            momentum_priority=candidate.momentum_priority,
            catalyst_context=candidate.catalyst_status.value,
            session=point.session,
            relative_volume_status=(
                getattr(candidate, 'relative_volume_status', None)
                or ('AVAILABLE' if candidate.relative_volume > ZERO else 'UNAVAILABLE')
            ),
            executable_ask_size=getattr(point, 'best_ask_size', None),
        )

    def _manage_open_position(
        self, point: PointInTimeObservation, candidate: MomentumCandidate,
    ) -> None:
        obs = point.observation
        self._manage_open_position_values(
            symbol=candidate.symbol,
            executable_bid=obs.bid,
            quote_timestamp=(point.quote_observed_at or obs.quote_timestamp),
            observed_at=(point.evaluation_timestamp or self._clock()),
            momentum_stalled=(
                getattr(candidate, "price_velocity_cents_1m", None) is not None
                and getattr(candidate, "price_velocity_cents_1m", None) <= ZERO
            ),
        )

    def _manage_open_position_values(
        self, *, symbol: str, executable_bid: Decimal | None,
        quote_timestamp: datetime | None, observed_at: datetime,
        momentum_stalled: bool,
    ) -> None:
        """Manage an owned scalp from canonical executable stream values."""
        state = self._positions.get(symbol)
        if state is None or executable_bid is None or quote_timestamp is None:
            return
        age = Decimal(str((observed_at - quote_timestamp).total_seconds()))
        if age < -self.config.provider_future_tolerance_seconds or age > self.config.provider_freshness_seconds:
            return
        from app.paper_trading.owned_quantity import scalper_open_quantity
        proven = scalper_open_quantity(self.order_book.history(), state.symbol, state.lifecycle_id)
        quantity = max(0, int(proven if proven is not None else self.position_quantity_source(state.symbol)))
        if quantity <= 0:
            self.reconcile(state.symbol)
            return
        # A fill callback can precede the position projection or entry
        # acknowledgement. If protection failed then, no new order event may
        # arrive to retry it. Repair missing/undersized protection on a fresh
        # owned-position quote without waiting for a profit action or max hold.
        if not any(
            order.request.strategy_lifecycle_id == state.lifecycle_id
            and order.request.side is OrderSide.SELL
            and order.request.order_type is OrderType.STOP
            and order.remaining_quantity >= quantity
            for order in self.order_book.open_orders_for_symbol(state.symbol)
        ):
            self.reconcile(state.symbol)
            state = self._positions.get(symbol)
            if state is None:
                return
        decision = ProfitRetentionPolicy(ProfitRetentionConfig(
            scalp_maximum_holding_seconds=self.config.maximum_holding_seconds,
            scalp_minimum_defense_profit=state.cent_profit_defense_floor or ZERO,
        )).evaluate(
            ProfitRetentionPosition(
                StrategyOwner.QUICK_SCALPER, state.symbol, state.lifecycle_id,
                state.entered_at, state.entry_price, state.initial_stop,
                self._current_stop(state), state.peak_bid, state.profit_state,
            ),
            executable_bid=executable_bid, observed_at=observed_at,
            # Cent-profile profit-taking uses its working LIMIT target. A
            # stalled move cannot cancel that target in favor of a market
            # profit exit. Protective stops and max-hold exits still apply.
            momentum_stalled=momentum_stalled and state.cent_target_move is None,
        )
        if decision.action is not ProfitAction.NONE and state.last_exit_diagnostic_second != int(observed_at.timestamp()):
            state.last_exit_diagnostic_second = int(observed_at.timestamp())
            try:
                evidence=dict(symbol=state.symbol,engine=OWNER,lifecycle_id=state.lifecycle_id,
                    observed_at=observed_at,provider_bid_timestamp=quote_timestamp,
                    decision_bid=executable_bid,entry_price=state.entry_price,
                    initial_stop=state.initial_stop,action=decision.action.value,
                    reason=decision.reason,desired_stop=decision.desired_stop)
                performance_diagnostics.record_entry_funnel(symbol=state.symbol,stage='EXIT_DECISION',
                    outcome='INTENT_ONLY',timestamp=observed_at,
                    **{k:v for k,v in evidence.items() if k!='symbol'})
                recorder=getattr(self._observer_context_tap,'record_exit_decision',None)
                if callable(recorder):recorder(evidence)
            except Exception:pass
        prior_profit_state = state.profit_state
        state.peak_bid = decision.position.peak_executable_bid
        state.profit_state = decision.position.state
        if (
            decision.action is ProfitAction.TIGHTEN_STOP
            and decision.desired_stop is not None
        ):
            result = self.bridge.ensure_exit(
                state.symbol, quantity, decision.desired_stop, "STOP",
                state.lifecycle_id, strategy_owner=OWNER,
            )
            if not result.requested_order_active:
                self._exit_failure_evidence(state, decision.reason, result)
                state.profit_state = prior_profit_state
                return
            self._emit(
                "SCALP_PROFIT_DEFENSE", state.symbol,
                generation=state.generation_id, reason=decision.reason,
            )
        elif decision.action is ProfitAction.FULL_EXIT:
            state.full_exit_submitting = True
            try:
                result = self.bridge.ensure_exit(
                    state.symbol, quantity, executable_bid, decision.reason,
                    state.lifecycle_id, strategy_owner=OWNER,
                )
            finally:
                state.full_exit_submitting = False
            if not result.requested_order_active:
                self._exit_failure_evidence(state, decision.reason, result)
                state.profit_state = prior_profit_state
                return
            self._emit(
                "SCALP_EXIT_REQUESTED", state.symbol,
                generation=state.generation_id,
                reason=decision.reason, qty=quantity,
            )
            self.engine.mark_exit_requested(
                state.symbol, state.generation_id, at=observed_at,
            )

    def _exit_failure_evidence(self, state, role, result):
        reason=getattr(getattr(result, 'failure_reason', None), 'value', 'UNAVAILABLE')
        self._exit_failure_reasons[role+'|'+reason]+=1
        self._emit('SCALP_EXIT_SUBMISSION_FAILED', state.symbol,
            generation=state.generation_id, reason=reason, state=role)
        try:
            performance_diagnostics.record_entry_funnel(symbol=state.symbol,stage='EXIT_SUBMISSION_FAILED',
                outcome='REJECTED',reason=reason,lifecycle_id=state.lifecycle_id,exit_role=role,timestamp=self._clock())
            recorder=getattr(self._observer_context_tap,'_journal',None)
            if recorder is not None:recorder.submit('SCALPER_EXIT_SUBMISSION_FAILED',dict(
                symbol=state.symbol,lifecycle_id=state.lifecycle_id,exit_role=role,reason=reason))
        except Exception:pass

    def execution_status(self):
        with self._lock:
            quote_status=getattr(self.execution_quote_source,'status',None)
            return dict(bridge_rejections=dict(self._bridge_rejection_reasons),
                exit_failures=dict(self._exit_failure_reasons),
                exit_progress=dict(self._exit_progress_reasons),
                quote_source=quote_status() if callable(quote_status) else {'source':'REST'},
                owned_positions=[dict(symbol=s.symbol,lifecycle_id=s.lifecycle_id,
                    open_quantity=str(sum((o.filled_quantity*(1 if o.side.value=='BUY' else -1)
                        for o in self.order_book.history() if o.request.strategy_lifecycle_id==s.lifecycle_id),ZERO)),
                    protected_quantity=str(max((o.remaining_quantity for o in self.order_book.open_orders_for_symbol(s.symbol)
                        if o.side is OrderSide.SELL and o.request.order_type is OrderType.STOP
                        and o.request.strategy_lifecycle_id==s.lifecycle_id),default=ZERO)),
                    stop_present=any(o.side is OrderSide.SELL and o.request.order_type is OrderType.STOP
                        and o.request.strategy_lifecycle_id==s.lifecycle_id
                        for o in self.order_book.open_orders_for_symbol(s.symbol))) for s in self._positions.values()])

    def _current_stop(self, state: _ScalpPositionState) -> Decimal:
        values = [
            order.request.stop_price
            for order in self.order_book.open_orders_for_symbol(state.symbol)
            if order.request.strategy_lifecycle_id == state.lifecycle_id
            and order.request.side is OrderSide.SELL
            and order.request.order_type is OrderType.STOP
            and getattr(order.request, "stop_price", None) is not None
        ]
        return max(values, default=state.initial_stop)

    @staticmethod
    def _weighted_entry(orders: list[object]) -> Decimal | None:
        quantity = sum((item.filled_quantity for item in orders), ZERO)
        if quantity <= ZERO:
            return None
        notional = sum(
            (item.filled_quantity * item.average_fill_price
             for item in orders if item.average_fill_price is not None), ZERO,
        )
        return notional / quantity

    @staticmethod
    def _realized_pnl(orders: list[object]) -> Decimal:
        buys = sum(
            (item.filled_quantity * item.average_fill_price
             for item in orders
             if item.request.side is OrderSide.BUY
             and item.average_fill_price is not None), ZERO,
        )
        sells = sum(
            (item.filled_quantity * item.average_fill_price
             for item in orders
             if item.request.side is OrderSide.SELL
             and item.average_fill_price is not None), ZERO,
        )
        return sells - buys

    @staticmethod
    def _decimal(value: object) -> Decimal | None:
        try:
            parsed = Decimal(str(value))
        except Exception:
            return None
        return parsed if parsed.is_finite() and parsed > ZERO else None

    _REASON_METRIC_SUFFIX = {
        "INSUFFICIENT_NET_EXECUTABLE_EDGE": "insufficient_edge",
        "CENT_TARGET_ECONOMICS_WAIT": "insufficient_edge",
        "CENT_SUPPORT_FORMING": "insufficient_edge",
        "PROVIDER_DATA_STALE": "provider_data_stale",
        "INVALID_EXECUTION_QUOTE": "invalid_execution_quote",
        "SESSION_NOT_ALLOWED": "session_not_allowed",
        "PRICE_NOT_ELIGIBLE": "price_not_eligible",
        "RISK_NOT_AUTHORIZED": "risk_not_authorized",
    }

    @staticmethod
    def _increment_reason(stage: str, reason: str | None) -> None:
        # Both assessment phases share reason categories, but their counters
        # remain distinct so existing performance evidence stays comparable.
        suffix = QuickScalperPaperRuntimeAdapter._REASON_METRIC_SUFFIX.get(
            reason, "other",
        )
        performance_diagnostics.increment(f"quick_scalper_{stage}_{suffix}")

    @staticmethod
    def _increment_initial_reason(reason: str | None) -> None:
        QuickScalperPaperRuntimeAdapter._increment_reason("initial", reason)

    @staticmethod
    def _increment_reconfirm_reason(reason: str | None) -> None:
        QuickScalperPaperRuntimeAdapter._increment_reason("reconfirm", reason)

    @staticmethod
    def _risk_diagnostic(reason: str, _details: dict[str, object]) -> None:
        mapping = {
            "RISK_REJECTED_INVALID_INPUT": "quick_scalper_risk_invalid_input",
            "RISK_REJECTED_STOP_DISTANCE": "quick_scalper_risk_stop_distance",
            "RISK_REJECTED_SYMBOL_AUTHORIZATION": "quick_scalper_risk_symbol_authorization",
            "RISK_REJECTED_BROKER_RESTRICTION": "quick_scalper_risk_broker_restriction",
            "RISK_REJECTED_ENGINE": "quick_scalper_risk_engine",
            "RISK_REJECTED_CAMPAIGN_LOSS": "quick_scalper_risk_campaign_loss",
            "RISK_REJECTED_ZERO_SHARES": "quick_scalper_risk_zero_shares",
            "RISK_REJECTED_EXPOSURE": "quick_scalper_risk_exposure",
        }
        performance_diagnostics.increment(
            mapping.get(reason, "quick_scalper_risk_other")
        )

    def _record_quote_decision(
        self, evaluated_at: datetime, quote: ExecutionQuoteSnapshot,
        outcome: str, reason: str | None,
    ) -> None:
        callback = getattr(
            self.execution_quote_source, "record_decision", None,
        )
        if callable(callback):
            try:
                callback(
                    evaluated_at=evaluated_at, snapshot=quote,
                    outcome=outcome, rejection_reason=reason,
                )
            except Exception:
                pass

    def _emit(self, event: str, symbol: str, **details: object) -> None:
        if self._event_sink is None:
            return
        allowed = {
            key: value for key, value in details.items()
            if key in {"generation", "reason", "qty", "state"}
        }
        try:
            self._event_sink(event, {
                "symbol": symbol, "strategy_owner": OWNER, **allowed,
            })
        except Exception:
            pass


__all__ = [
    "QuickScalperExecutionIntent", "QuickScalperPaperRuntimeAdapter",
]
