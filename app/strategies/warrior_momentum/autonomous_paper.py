"""PAPER-only execution bridge with trade-lifecycle idempotency."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_FLOOR
from hashlib import sha256
import json
from threading import RLock
from typing import Callable
from enum import StrEnum

from app.paper_trading.order_book import PaperOrderBook
from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_trading.order_models import OrderSide, OrderType
from app.order_placement import OrderPlacementDecision, OrderPlacementRequest, OrderPlacementResult
from app.services.order_command_factory import OrderCommandFactory, OrderEntryCommand
from app.services.trading_service import TradingService
from app.strategies.warrior_momentum.features import BAR_INTERVAL
from app.performance_diagnostics import performance_diagnostics


_RECENT_LIFECYCLE_LIMIT = 1024
# These intents end holding, rather than stage a profit target at a fixed price.
_IMMEDIATE_EXIT_REASONS = frozenset({
    "SESSION_CLOSE", "OVERNIGHT_CAPABILITY_LOST",
    "SCALP_MAX_HOLD", "SCALP_MOMENTUM_STALL", "GROK_EXIT",
})


# Harvest is an already-earned partial liquidation, not another resting target.
# Keep it separate from full exits: the correlated stop must protect the runner
# and any unfilled harvest quantity throughout partial fills and recovery.
_MARKET_PROFIT_HARVEST_REASONS = frozenset({
    "PROFIT_HARVEST_1", "PROFIT_HARVEST_2", "PROFIT_HARVEST_3",
})
_MARKET_EXIT_REASONS = _IMMEDIATE_EXIT_REASONS | _MARKET_PROFIT_HARVEST_REASONS


class AutonomousPaperReadiness(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    RECONCILING = "RECONCILING"
    READY = "READY"
    BLOCKED = "BLOCKED"


class AutonomousManagementReadiness(StrEnum):
    READY = "READY"
    RECOVERED_READY = "RECOVERED_READY"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
    CONFLICT = "CONFLICT"


class PaperEntryAuthorizationResult(StrEnum):
    AUTHORIZED = "AUTHORIZED"
    REFUSED = "REFUSED"
    DEFERRED = "DEFERRED"
    PREPARED = "PREPARED"


class PaperEntryAuthorizationReason(StrEnum):
    AUTHORIZED = "AUTHORIZED"
    AI_REVIEW_BUSY = "AI_REVIEW_BUSY"
    AI_REVIEW_NOT_SENT = "AI_REVIEW_NOT_SENT"
    AI_REVIEW_RECONCILIATION_REQUIRED = "AI_REVIEW_RECONCILIATION_REQUIRED"
    AI_REVIEW_PENDING = "AI_REVIEW_PENDING"
    ENTRY_PREPARED = "ENTRY_PREPARED"
    PAPER_DISABLED = "PAPER_DISABLED"
    ENVIRONMENT_MISMATCH = "ENVIRONMENT_MISMATCH"
    INVALID_SYMBOL = "INVALID_SYMBOL"
    INVALID_QUANTITY = "INVALID_QUANTITY"
    BROKER_NOT_READY = "BROKER_NOT_READY"
    WORKING_ORDER_EXISTS = "WORKING_ORDER_EXISTS"
    POSITION_EXISTS = "POSITION_EXISTS"
    DUPLICATE_LIFECYCLE = "DUPLICATE_LIFECYCLE"
    ORDER_CONSTRUCTION_FAILED = "ORDER_CONSTRUCTION_FAILED"
    ORDER_PLACEMENT_DISABLED = "ORDER_PLACEMENT_DISABLED"
    SESSION_BLOCKED = "SESSION_BLOCKED"
    GATEWAY_FAILURE = "GATEWAY_FAILURE"
    ORDER_REJECTED = "ORDER_REJECTED"
    EXECUTION_DATA_UNAVAILABLE = "EXECUTION_DATA_UNAVAILABLE"
    AUTHORIZATION_OUTCOME_UNAVAILABLE = "AUTHORIZATION_OUTCOME_UNAVAILABLE"
    EXECUTION_NOT_PERMITTED = "EXECUTION_NOT_PERMITTED"
    STRATEGY_NOT_QUALIFIED = "STRATEGY_NOT_QUALIFIED"
    ACCOUNT_NOT_READY = "ACCOUNT_NOT_READY"
    SYMBOL_NOT_ALLOWED = "SYMBOL_NOT_ALLOWED"
    SPREAD_WIDE = "SPREAD_WIDE"
    HALT_UNKNOWN = "HALT_UNKNOWN"
    RISK_REJECTED = "RISK_REJECTED"
    BROKER_RESTRICTED = "BROKER_RESTRICTED"
    BUYING_POWER_INSUFFICIENT = "BUYING_POWER_INSUFFICIENT"
    EXPOSURE_LIMIT = "EXPOSURE_LIMIT"
    CHASE_WINDOW_EXPIRED = "CHASE_WINDOW_EXPIRED"
    OPPORTUNITY_LIFECYCLE_LIMIT_EXHAUSTED = "OPPORTUNITY_LIFECYCLE_LIMIT_EXHAUSTED"
    PARTIAL_POSITION_EXISTS = "PARTIAL_POSITION_EXISTS"


class PaperExitSubmissionState(StrEnum):
    COMPLETED = "COMPLETED"
    SUBMITTED = "SUBMITTED"
    WORKING = "WORKING"
    UNAVAILABLE = "UNAVAILABLE"


class PaperExitSubmissionFailureReason(StrEnum):
    """Bounded attribution for a non-submitted PAPER exit decision."""

    INVALID_EXIT_REQUEST = "INVALID_EXIT_REQUEST"
    PAPER_DISABLED = "PAPER_DISABLED"
    BRIDGE_NOT_READY = "BRIDGE_NOT_READY"
    POSITION_QUANTITY_INSUFFICIENT = "POSITION_QUANTITY_INSUFFICIENT"
    POSITION_SOURCE_UNAVAILABLE = "POSITION_SOURCE_UNAVAILABLE"
    MANAGEMENT_NOT_READY = "MANAGEMENT_NOT_READY"
    LIFECYCLE_MISMATCH = "LIFECYCLE_MISMATCH"
    PROTECTION_RECONCILIATION_FAILED = "PROTECTION_RECONCILIATION_FAILED"
    CANCELLATION_FAILED = "CANCELLATION_FAILED"
    DUPLICATE_OR_CONFLICTING_EXIT = "DUPLICATE_OR_CONFLICTING_EXIT"
    GATEWAY_REJECTED = "GATEWAY_REJECTED"
    GATEWAY_ACK_UNCERTAIN = "GATEWAY_ACK_UNCERTAIN"
    CORRELATED_PROTECTION_FAILED = "CORRELATED_PROTECTION_FAILED"


class PaperEntryReplacementState(StrEnum):
    SUBMITTED = "SUBMITTED"
    REFUSED = "REFUSED"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class PaperEntryReplacementDecision:
    state: PaperEntryReplacementState
    symbol: str
    lifecycle_id: str
    reason: str
    predecessor_order_id: str | None = None
    replacement_order_id: str | None = None
    replacement_sequence: int = 0
    requested_quantity: int = 0
    cumulative_filled_quantity: Decimal = Decimal("0")

    @property
    def submitted(self) -> bool:
        return self.state is PaperEntryReplacementState.SUBMITTED


@dataclass(frozen=True, slots=True)
class PaperEntryReplacementPolicy:
    max_replacements: int = 2
    min_reprice_interval_seconds: Decimal = Decimal("5.0")
    max_displacement_percent: Decimal = Decimal("1.5")
    max_displacement_absolute: Decimal = Decimal("0.05")

    def __post_init__(self) -> None:
        if self.max_replacements < 0:
            raise ValueError("replacement count cannot be negative")
        if self.min_reprice_interval_seconds < 0:
            raise ValueError("reprice interval cannot be negative")
        if self.max_displacement_percent <= 0 or self.max_displacement_absolute <= 0:
            raise ValueError("displacement caps must be positive")


@dataclass(frozen=True, slots=True)
class PaperExitSubmissionDecision:
    state: PaperExitSubmissionState
    symbol: str
    lifecycle_id: str | None
    reason: str
    order_id: str | None = None
    activation_timestamp: datetime | None = None
    failure_reason: PaperExitSubmissionFailureReason | None = None

    @property
    def role(self) -> str:
        """Requested exit role; retained separately from failure attribution."""
        return self.reason

    @property
    def protection_active(self) -> bool:
        return self.state in {
            PaperExitSubmissionState.SUBMITTED,
            PaperExitSubmissionState.WORKING,
        }


    @property
    def requested_order_active(self) -> bool:
        """The requested action worked; retaining an older exit is not success."""
        return self.failure_reason is None and self.protection_active

    @property
    def request_succeeded(self) -> bool:
        return self.failure_reason is None and self.state in {
            PaperExitSubmissionState.SUBMITTED,
            PaperExitSubmissionState.WORKING,
            PaperExitSubmissionState.COMPLETED,
        }


@dataclass(frozen=True, slots=True)
class PaperEntryGateDecision:
    gate: str
    passed: bool
    observed: str
    required: str


@dataclass(frozen=True, slots=True)
class PaperEntryAuthorizationDecision:
    """Passive account of one attempt at the existing PAPER entry boundary."""

    result: PaperEntryAuthorizationResult
    reason: PaperEntryAuthorizationReason
    symbol: str
    lifecycle_id: str
    gates: tuple[PaperEntryGateDecision, ...]
    order_constructed: bool = False
    submission_attempted: bool = False
    placement_decision: str | None = None

    @property
    def authorized(self) -> bool:
        return self.result is PaperEntryAuthorizationResult.AUTHORIZED


@dataclass(frozen=True, slots=True)
class PaperEntryPreparation:
    """Native command preparation; neither authorization nor submission."""

    decision: PaperEntryAuthorizationDecision
    placement: OrderPlacementRequest | None


def lifecycle_identity(signal: object) -> str:
    """Derive a stable identity from the existing Warrior signal boundary."""
    taxonomy_identity = getattr(signal, "taxonomy_execution_identity", None)
    if taxonomy_identity is not None and str(taxonomy_identity).strip():
        return str(taxonomy_identity).strip()
    explicit = getattr(signal, "lifecycle_id", None)
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    structural_episode = getattr(signal, "structural_episode_id", None) or getattr(signal, "detector_episode_id", None)
    if structural_episode is not None and str(structural_episode).strip():
        values = (
            getattr(signal, "strategy_id", "warrior_momentum"),
            str(getattr(signal, "symbol", "")).strip().upper(),
            str(structural_episode).strip(),
        )
        return "|".join(str(value) for value in values)
    values = (
        getattr(signal, "strategy_id", "warrior_momentum"),
        str(getattr(signal, "symbol", "")).strip().upper(),
        getattr(signal, "timestamp", None),
        getattr(signal, "setup_type", ""),
        getattr(signal, "entry_trigger", ""),
        getattr(signal, "stop_price", ""),
    )
    return "|".join(str(value) for value in values)


def opportunity_identity(signal: object) -> str:
    """Return the authoritative identity for one structural opportunity.

    Structural IDs supplied by discovery own identity.  The legacy fallback is
    deliberately geometry-free: trigger/stop values are evidence on an
    opportunity, not an identity and therefore cannot split on formatting or
    quote-derived jitter.
    """
    taxonomy_opportunity = getattr(signal, "taxonomy_opportunity_id", None)
    if taxonomy_opportunity is not None and str(taxonomy_opportunity).strip():
        return str(taxonomy_opportunity).strip()
    explicit = getattr(signal, "opportunity_id", None)
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    for name in ("structural_episode_id", "detector_episode_id"):
        structural_id = getattr(signal, name, None)
        if structural_id is not None and str(structural_id).strip():
            return str(structural_id).strip()
    legacy_lifecycle = getattr(signal, "lifecycle_id", None)
    if legacy_lifecycle is not None and str(legacy_lifecycle).strip():
        # Compatibility-only callers that predate opportunity IDs expose an
        # explicit lifecycle token.  Prefer that supplied token over
        # reconstructing identity from executable prices.
        return "|".join((
            "LEGACY_LIFECYCLE_OPPORTUNITY", str(getattr(signal, "strategy_id", "warrior_momentum")),
            str(getattr(signal, "symbol", "")).strip().upper(), str(legacy_lifecycle).strip(),
        ))
    anchor = getattr(signal, "taxonomy_opportunity_anchor", None)
    if anchor is not None and str(anchor).strip():
        return "|".join((
            "STRUCTURAL_ANCHOR", str(getattr(signal, "strategy_id", "warrior_momentum")),
            str(getattr(signal, "symbol", "")).strip().upper(),
            str(getattr(signal, "session", "")).strip().upper(), str(anchor).strip(),
        ))
    values = (
        "LEGACY_STRUCTURAL_EPISODE",
        getattr(signal, "strategy_id", "warrior_momentum"),
        str(getattr(signal, "symbol", "")).strip().upper(),
        str(getattr(signal, "session", "")).strip().upper(),
        getattr(getattr(signal, "setup_type", None), "value", getattr(signal, "setup_type", "")),
    )
    return "|".join(str(value) for value in values)


@dataclass(slots=True)
class AutonomousPaperExecutionBridge:
    """Convert approved Warrior signals into the real PAPER order boundary.

    Forward-capture records remain analytical. The paper order book and its
    gateway events are authoritative for accepted orders, fills, positions,
    and P&L. Lifecycle identity is retained until its terminal exit is
    reconciled, allowing a later setup for the same symbol to trade again.
    """

    trading_service: TradingService
    order_command_factory: OrderCommandFactory
    mode: str = "PAPER"
    enabled: bool = True
    order_book: PaperOrderBook | None = None
    durable_store: DurablePaperExecutionStore | None = None
    position_quantity_source: Callable[[str], Decimal] | None = None
    management_context_source: Callable[[str], str | None] | None = None
    protection_amender: Callable[..., bool] | None = None
    correlated_bracket_stager: Callable[[str, OrderPlacementRequest, Decimal], object] | None = None
    strategy_provenance_source: Callable[[object], dict] | None = None
    # Desktop always injects release qualification. Standalone mechanical
    # bridges retain their existing dependency-injected test/research contract.
    entry_qualification: Callable[[object], bool] | None = None
    _seen_entries: OrderedDict[str, None] = field(default_factory=OrderedDict, init=False)
    _active_by_symbol: dict[str, str] = field(default_factory=dict, init=False)
    _entry_orders: dict[str, str] = field(default_factory=dict, init=False)
    _exit_orders: dict[tuple[str, str], str] = field(default_factory=dict, init=False)
    _exit_keys: OrderedDict[tuple[str, str], None] = field(default_factory=OrderedDict, init=False)
    _readiness: AutonomousPaperReadiness = field(default=AutonomousPaperReadiness.READY, init=False)
    _management_incomplete: set[str] = field(default_factory=set, init=False)
    _recovered_symbols: set[str] = field(default_factory=set, init=False)
    _ignored_stale_management_contexts: dict[str, str] = field(
        default_factory=dict, init=False,
    )
    _lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.mode.strip().upper() != "PAPER":
            self.enabled = False

    def _strategy_metadata(self, signal):
        from app.asset_modules.equity_policy_attribution import FIELDS
        try:
            values = self.strategy_provenance_source(signal) if self.strategy_provenance_source else {}
            if (not isinstance(values, dict) or any(k not in FIELDS for k in values)
                    or any(not isinstance(v, str) or not 1 <= len(v) <= 512 for v in values.values())):
                return {}
            return dict(values)
        except Exception:
            # Passive attribution must not introduce an entry/protection gate.
            return {}

    def _lifecycle_strategy_metadata(self, identity):
        from app.asset_modules.equity_policy_attribution import inherited_metadata
        if self.order_book is None:
            return {}
        entries = [o for o in self.order_book.history()
                   if o.request.strategy_lifecycle_id == identity and o.side is OrderSide.BUY]
        if not entries:
            return {}
        original = min(entries, key=lambda o: (o.created_at, o.order_id))
        return inherited_metadata(original.request.metadata)

    @property
    def readiness(self) -> AutonomousPaperReadiness:
        return self._readiness

    def management_readiness(self, symbol: str) -> AutonomousManagementReadiness:
        normalized = symbol.strip().upper()
        active_identity = self._active_by_symbol.get(normalized)
        # A recovered position may not have an in-memory management context
        # after restart.  Durable order/lifecycle identity is still sufficient
        # for a narrowly-scoped bracket reconciliation when the position has
        # one unambiguous contributor and every active order belongs to it.
        if normalized in self._recovered_symbols:
            lifecycle, ambiguous = self._execution_lifecycle(normalized)
            if ambiguous or active_identity is None or active_identity.startswith("recovered:"):
                performance_diagnostics.record_protection_event(
                    state="RECOVERED_MANAGEMENT_CONFLICT",
                    symbol=normalized,
                    lifecycle_id=active_identity,
                )
                return AutonomousManagementReadiness.CONFLICT
            if lifecycle != active_identity or self._authoritative_quantity(normalized) <= 0:
                performance_diagnostics.record_protection_event(
                    state="RECOVERED_MANAGEMENT_CONFLICT",
                    symbol=normalized,
                    lifecycle_id=active_identity,
                )
                return AutonomousManagementReadiness.CONFLICT
            context_identity = None
            if self.management_context_source is not None:
                try:
                    context_identity = self.management_context_source(normalized)
                except Exception:
                    context_identity = None
                if context_identity not in (None, active_identity):
                    if (
                        self._ignored_stale_management_contexts.get(normalized)
                        == context_identity
                    ):
                        context_identity = None
                    else:
                        performance_diagnostics.record_protection_event(
                            state="RECOVERED_MANAGEMENT_CONFLICT",
                            symbol=normalized,
                            lifecycle_id=active_identity,
                        )
                        return AutonomousManagementReadiness.CONFLICT
            # A recovered lifecycle can have valid ownership and context
            # while its protective STOP is still missing, rejected, or
            # unacknowledged. Ownership evidence alone must never override
            # an unresolved protection-reconciliation failure.
            if normalized in self._management_incomplete:
                return AutonomousManagementReadiness.RECONCILIATION_REQUIRED
            if context_identity == active_identity:
                return AutonomousManagementReadiness.READY
            if self.order_book is not None:
                for order in self.order_book.open_orders_for_symbol(normalized):
                    if order.request.strategy_lifecycle_id != active_identity:
                        performance_diagnostics.record_protection_event(
                            state="RECOVERED_MANAGEMENT_CONFLICT",
                            symbol=normalized,
                            lifecycle_id=active_identity,
                        )
                        return AutonomousManagementReadiness.CONFLICT
            performance_diagnostics.record_protection_event(
                state="RECOVERED_MANAGEMENT_READY",
                symbol=normalized,
                lifecycle_id=active_identity,
                authoritative_open_quantity=int(self._authoritative_quantity(normalized)),
            )
            return AutonomousManagementReadiness.RECOVERED_READY
        if (
            normalized in self._recovered_symbols
            and self._authoritative_quantity(normalized) > 0
            and self.management_context_source is None
        ):
            return AutonomousManagementReadiness.RECONCILIATION_REQUIRED
        if (
            self._authoritative_quantity(normalized) > 0
            and active_identity
            and self.management_context_source is not None
            and self.management_context_source(normalized) != active_identity
        ):
            return AutonomousManagementReadiness.RECONCILIATION_REQUIRED
        if (
            (active_identity or "").startswith("recovered:")
            and self._authoritative_quantity(normalized) > 0
            and not (
                self.management_context_source is not None
                and self.management_context_source(normalized) is not None
            )
        ):
            return AutonomousManagementReadiness.RECONCILIATION_REQUIRED
        return (
            AutonomousManagementReadiness.RECONCILIATION_REQUIRED
            if normalized in self._management_incomplete
            else AutonomousManagementReadiness.READY
        )

    def begin_reconciliation(self) -> None:
        """Close the entry gate while authoritative PAPER state is inspected."""
        with self._lock:
            self._readiness = AutonomousPaperReadiness.RECONCILING

    def reconcile(self) -> AutonomousPaperReadiness:
        """Rebuild conservative ownership from restored execution state.

        The order book is authoritative here; analytical Warrior capture state
        is intentionally not consulted.  A contradiction fails closed.
        """
        with self._lock:
            self._readiness = AutonomousPaperReadiness.RECONCILING
            if self.order_book is None:
                self._readiness = AutonomousPaperReadiness.READY
                return self._readiness
            self._management_incomplete.clear()
            self._ignored_stale_management_contexts.clear()
            working = self.order_book.open_orders()
            by_symbol: dict[str, list[object]] = {}
            for order in working:
                by_symbol.setdefault(order.symbol, []).append(order)
            for order in self.order_book.history():
                if order.request.strategy_lifecycle_id is not None:
                    self._remember(
                        self._seen_entries,
                        order.request.strategy_lifecycle_id,
                    )
                if self._authoritative_quantity(order.symbol) > 0:
                    by_symbol.setdefault(order.symbol, [])
            for symbol, orders in by_symbol.items():
                buys = [item for item in orders if item.request.side is OrderSide.BUY]
                sells = [item for item in orders if item.request.side is OrderSide.SELL]
                stops = [item for item in sells if item.request.order_type is OrderType.STOP]
                if len(stops) > 1:
                    identities = {item.request.strategy_lifecycle_id for item in stops}
                    if len(identities) != 1:
                        self._record_recovery_event(
                            "ACTIVE_LIFECYCLE_CONFLICT",
                            symbol,
                            None,
                            next(iter(sorted(
                                str(identity) for identity in identities
                                if identity is not None
                            )), None),
                            "MULTIPLE_ACTIVE_STOP_LIFECYCLES",
                        )
                        self._readiness = AutonomousPaperReadiness.BLOCKED
                        return self._readiness
                    keeper = max(stops, key=lambda item: (item.updated_at, item.order_id))
                    if any(
                        not self._cancel_working_order(item)
                        for item in stops if item.order_id != keeper.order_id
                    ):
                        self._readiness = AutonomousPaperReadiness.BLOCKED
                        return self._readiness
                    sells = [
                        item for item in self.order_book.open_orders_for_symbol(symbol)
                        if item.request.side is OrderSide.SELL
                    ]
                if len(buys) > 1:
                    self._readiness = AutonomousPaperReadiness.BLOCKED
                    return self._readiness

                quantity_for_reconcile = self._authoritative_quantity(symbol)

                if sells and quantity_for_reconcile <= 0:
                    identities = {
                        item.request.strategy_lifecycle_id
                        for item in sells
                    }
                    if (
                        buys
                        or len(identities) != 1
                        or None in identities
                    ):
                        self._record_recovery_event(
                            "ACTIVE_LIFECYCLE_CONFLICT",
                            symbol,
                            None,
                            None,
                            "FLAT_POSITION_EXIT_OWNERSHIP_AMBIGUOUS",
                        )
                        self._readiness = AutonomousPaperReadiness.BLOCKED
                        return self._readiness

                    flat_identity = next(iter(identities))

                    for item in tuple(sells):
                        if not self._cancel_working_order(item):
                            self._management_incomplete.add(symbol)
                            self._record_recovery_event(
                                "ACTIVE_LIFECYCLE_CONFLICT",
                                symbol,
                                flat_identity,
                                None,
                                "FLAT_POSITION_EXIT_CANCELLATION_FAILED",
                            )
                            self._readiness = AutonomousPaperReadiness.BLOCKED
                            return self._readiness

                    for key in tuple(self._exit_orders):
                        if key[0] == flat_identity:
                            self._exit_orders.pop(key, None)
                            self._exit_keys.pop(key, None)

                    self._reconcile_terminal_exits()
                    self._active_by_symbol.pop(symbol, None)
                    self._management_incomplete.discard(symbol)
                    self._recovered_symbols.discard(symbol)

                    try:
                        performance_diagnostics.record_protection_event(
                            state="ZERO_POSITION_EXIT_CLEANUP",
                            symbol=symbol,
                            lifecycle_id=flat_identity,
                            authoritative_open_quantity=0,
                            cancelled_exit_count=len(sells),
                            reason="RESTART_AUTHORITATIVE_POSITION_CLOSED",
                        )
                    except Exception:
                        pass

                    continue

                if buys or sells or self._authoritative_quantity(symbol) > 0:
                    recovered_identity, ambiguous = self._execution_lifecycle(symbol)
                    # A not-yet-filled working entry has no contribution in
                    # the net position reducer, but its opaque correlation
                    # metadata is still authoritative ownership.
                    if recovered_identity is None and len(buys) == 1:
                        recovered_identity = buys[0].request.strategy_lifecycle_id
                    if (
                        recovered_identity is not None
                        and buys
                        and any(
                            item.request.strategy_lifecycle_id not in (None, recovered_identity)
                            for item in buys
                        )
                    ):
                        conflicting_buy = next(
                            item for item in buys
                            if item.request.strategy_lifecycle_id
                            not in (None, recovered_identity)
                        )
                        self._record_recovery_event(
                            "ACTIVE_LIFECYCLE_CONFLICT",
                            symbol,
                            recovered_identity,
                            conflicting_buy.request.strategy_lifecycle_id,
                            "ACTIVE_ENTRY_LIFECYCLE_MISMATCH",
                        )
                        self._readiness = AutonomousPaperReadiness.BLOCKED
                        return self._readiness
                    if ambiguous:
                        self._record_recovery_event(
                            "ACTIVE_LIFECYCLE_CONFLICT",
                            symbol,
                            None,
                            None,
                            "MULTIPLE_POSITION_CONTRIBUTORS",
                        )
                        self._readiness = AutonomousPaperReadiness.BLOCKED
                        return self._readiness
                    context_identity = (
                        None if self.management_context_source is None
                        else self.management_context_source(symbol)
                    )
                    if (
                        recovered_identity is not None
                        and context_identity not in (None, recovered_identity)
                    ):
                        if self._stale_context_can_be_ignored(
                            symbol, recovered_identity, context_identity,
                        ):
                            self._ignored_stale_management_contexts[
                                symbol
                            ] = context_identity
                            self._record_recovery_event(
                                "STALE_MANAGEMENT_CONTEXT_IGNORED",
                                symbol,
                                recovered_identity,
                                context_identity,
                                ("INDEPENDENT_SCALPER_DURABLE_OWNER" if recovered_identity.startswith("QUICK_SCALPER|")
                                 else "TERMINAL_CONTEXT_WITHOUT_ACTIVE_OWNERSHIP"),
                            )
                            self._record_recovery_event(
                                "RECOVERED_LIFECYCLE_SELECTED",
                                symbol,
                                recovered_identity,
                                context_identity,
                                "DURABLE_POSITION_AND_PROTECTION_UNAMBIGUOUS",
                            )
                            context_identity = None
                        else:
                            self._record_recovery_event(
                                "ACTIVE_LIFECYCLE_CONFLICT",
                                symbol,
                                recovered_identity,
                                context_identity,
                                (
                                    "CONTEXT_HAS_ACTIVE_DURABLE_OWNERSHIP"
                                    if self._lifecycle_has_active_ownership(
                                        symbol, context_identity,
                                    )
                                    else "CONTEXT_NOT_PROVEN_STALE"
                                ),
                            )
                            self._readiness = AutonomousPaperReadiness.BLOCKED
                            return self._readiness
                    recovered_identity = recovered_identity or context_identity
                    self._active_by_symbol[symbol] = recovered_identity or f"recovered:{symbol}"
                    if buys and recovered_identity is not None:
                        self._entry_orders[recovered_identity] = buys[0].order_id
                    self._recovered_symbols.add(symbol)
                    if self._authoritative_quantity(symbol) > 0 and (
                        recovered_identity is None or context_identity != recovered_identity
                    ):
                        # Missing analytical management context alone must
                        # not block a recovered lifecycle that already has
                        # one correctly sized, active durable protective STOP.
                        # Other unresolved or ambiguous protection remains
                        # fail-closed. Do not mutate the existing order.
                        covered = (
                            recovered_identity is not None
                            and len(stops) == 1
                            and stops[0].request.strategy_lifecycle_id
                                == recovered_identity
                            and not stops[0].is_terminal
                            and int(stops[0].remaining_quantity)
                                == int(self._authoritative_quantity(symbol))
                            and all(
                                item.request.strategy_lifecycle_id
                                == recovered_identity
                                for item in sells
                            )
                        )
                        if not covered:
                            self._management_incomplete.add(symbol)
                    for sell in sells:
                        sell_identity = sell.request.strategy_lifecycle_id
                        if (
                            recovered_identity
                            and sell_identity
                            and sell_identity != recovered_identity
                        ):
                            self._record_recovery_event(
                                "ACTIVE_LIFECYCLE_CONFLICT",
                                symbol,
                                recovered_identity,
                                sell_identity,
                                "ACTIVE_EXIT_LIFECYCLE_MISMATCH",
                            )
                            self._readiness = AutonomousPaperReadiness.BLOCKED
                            return self._readiness
                        recovered_reason = (
                            sell.request.execution_reason
                            or "LEGACY_EXIT_UNKNOWN"
                        )
                        recovered_key = (
                            self._active_by_symbol[symbol], recovered_reason,
                        )
                        self._exit_orders[recovered_key] = sell.order_id
                        self._remember(self._exit_keys, recovered_key)
                        if (
                            recovered_reason in {
                                "STOP", "STOP_LOSS", "LEGACY_EXIT_UNKNOWN",
                            }
                            and sell.request.order_type is not OrderType.STOP
                        ):
                            # Legacy STOP requests were persisted as LIMITs.
                            # Retain ownership and suppress duplicates, but do
                            # not describe that unmarketable order as healthy
                            # protective management.
                            self._management_incomplete.add(symbol)
            self._readiness = AutonomousPaperReadiness.READY
            for symbol, identity in tuple(self._active_by_symbol.items()):
                if identity.startswith("recovered:") and self._authoritative_quantity(symbol) <= 0 and not self.order_book.open_orders_for_symbol(symbol):
                    self._active_by_symbol.pop(symbol, None)
                    self._management_incomplete.discard(symbol)
                    self._recovered_symbols.discard(symbol)
        return self._readiness

    def _stale_context_can_be_ignored(
        self, symbol: str, current_identity: str, context_identity: str,
    ) -> bool:
        """Prove that context cannot own the canonical position being recovered."""
        from app.paper_trading.owned_quantity import scalper_open_quantity
        if self.order_book is not None:
            proven=scalper_open_quantity(self.order_book.history(),symbol,current_identity)
            if (proven is not None and proven>0
                    and not self._lifecycle_has_active_ownership(symbol,context_identity)
                    and all(o.request.strategy_lifecycle_id==current_identity
                        for o in self.order_book.open_orders_for_symbol(symbol))):
                return True
        if not self._durable_lifecycle_is_current(symbol, current_identity):
            return False
        if self._lifecycle_has_active_ownership(symbol, context_identity):
            return False
        if self.order_book is None:
            return False
        historical = tuple(
            order for order in self.order_book.history()
            if order.symbol == symbol
            and order.request.strategy_lifecycle_id == context_identity
        )
        return bool(historical) and all(order.is_terminal for order in historical)

    def _durable_lifecycle_is_current(
        self, symbol: str, identity: str,
    ) -> bool:
        """Require unambiguous open-position and active-order ownership."""
        if self.order_book is None or self._authoritative_quantity(symbol) <= 0:
            return False
        lifecycle, ambiguous = self._execution_lifecycle(symbol)
        if ambiguous or lifecycle != identity:
            return False
        working = tuple(self.order_book.open_orders_for_symbol(symbol))
        if not working or any(
            order.request.strategy_lifecycle_id != identity
            for order in working
        ):
            return False
        return any(
            order.request.side is OrderSide.SELL
            and order.request.order_type is OrderType.STOP
            for order in working
        )

    def _lifecycle_has_active_ownership(
        self, symbol: str, identity: str,
    ) -> bool:
        if self.order_book is None:
            return False
        net_quantity = Decimal("0")
        for order in self.order_book.history():
            if (
                order.symbol != symbol
                or order.request.strategy_lifecycle_id != identity
            ):
                continue
            if not order.is_terminal:
                return True
            if order.request.side is OrderSide.BUY:
                net_quantity += order.filled_quantity
            else:
                net_quantity -= order.filled_quantity
        return net_quantity > 0

    @staticmethod
    def _lifecycle_hash(identity: str | None) -> str | None:
        if identity is None:
            return None
        return sha256(identity.encode("utf-8")).hexdigest()

    def _record_recovery_event(
        self, state: str, symbol: str, current_identity: str | None,
        context_identity: str | None, reason: str,
    ) -> None:
        try:
            performance_diagnostics.record_protection_event(
                state=state,
                timestamp=datetime.now(UTC),
                symbol=symbol,
                current_lifecycle_hash=self._lifecycle_hash(current_identity),
                context_lifecycle_hash=self._lifecycle_hash(context_identity),
                reason=reason,
            )
        except Exception:
            pass

    def reconcile_protection(self) -> tuple[str, ...]:
        """Ensure every restored authoritative long has one correlated stop."""

        reconciled: list[str] = []
        with self._lock:
            if self.order_book is None or self.readiness is not AutonomousPaperReadiness.READY:
                return ()
            for symbol, identity in tuple(self._active_by_symbol.items()):
                quantity = int(self._authoritative_quantity(symbol))
                if identity is None:
                    continue

                if quantity <= 0:
                    open_sells = tuple(
                        order
                        for order in self.order_book.open_orders_for_symbol(symbol)
                        if (
                            order.request.side is OrderSide.SELL
                            and order.request.strategy_lifecycle_id == identity
                        )
                    )

                    cleanup_ok = True
                    for order in open_sells:
                        if not self._cancel_working_order(order):
                            cleanup_ok = False
                            break

                    if not cleanup_ok:
                        self._management_incomplete.add(symbol)
                        continue

                    for key in tuple(self._exit_orders):
                        if key[0] == identity:
                            self._exit_orders.pop(key, None)
                            self._exit_keys.pop(key, None)

                    self._reconcile_terminal_exits()
                    self._management_incomplete.discard(symbol)
                    self._active_by_symbol.pop(symbol, None)

                    if open_sells:
                        try:
                            performance_diagnostics.record_protection_event(
                                state="ZERO_POSITION_EXIT_CLEANUP",
                                symbol=symbol,
                                lifecycle_id=identity,
                                authoritative_open_quantity=0,
                                cancelled_exit_count=len(open_sells),
                                reason="AUTHORITATIVE_POSITION_CLOSED",
                            )
                        except Exception:
                            pass

                    reconciled.append(symbol)
                    continue

                stop = self._structural_stop(symbol, identity)
                if stop is None:
                    self._management_incomplete.add(symbol)
                    continue
                if not self._reconcile_correlated_exits(symbol, identity):
                    self._management_incomplete.add(symbol)
                    continue
                open_sells = tuple(
                    order for order in self.order_book.open_orders_for_symbol(symbol)
                    if order.request.side is OrderSide.SELL
                    and order.request.strategy_lifecycle_id == identity
                )
                stops = tuple(
                    order for order in open_sells
                    if order.request.order_type is OrderType.STOP
                )
                targets = tuple(
                    order for order in open_sells
                    if order.request.order_type is not OrderType.STOP
                )
                if len(stops) > 1 or len(targets) > 1:
                    self._management_incomplete.add(symbol)
                    continue
                target = targets[0] if targets else None
                desired_stop_quantity = quantity
                contingent_stop = next((
                    order for order in stops
                    if order.request.metadata.get("reservation_mode")
                    == "CONTINGENT_OCO"
                ), None)
                desired_target_id = None if target is None else target.order_id
                if (
                    stops
                    and int(stops[0].remaining_quantity)
                    == desired_stop_quantity
                    and (
                        (target is None and contingent_stop is None)
                        or (
                            contingent_stop is not None
                            and contingent_stop.request.metadata.get(
                                "correlated_target_order_id"
                            ) == desired_target_id
                        )
                    )
                ):
                    self._management_incomplete.discard(symbol)
                    performance_diagnostics.record_protection_event(
                        state="PROTECTION_RECONCILED",
                        symbol=symbol,
                        lifecycle_id=identity,
                        authoritative_open_quantity=quantity,
                        protected_quantity=desired_stop_quantity,
                        stop_price=stops[0].request.stop_price,
                        order_id=stops[0].order_id,
                        reason="RESTORED_BRACKET_MATCHES_POSITION",
                    )
                    reconciled.append(symbol)
                    continue
                if stops and desired_stop_quantity > 0 and self.protection_amender is not None:
                    try:
                        args = (
                            stops[0].order_id, desired_stop_quantity,
                            stops[0].request.stop_price,
                        )
                        amended = (
                            self.protection_amender(*args)
                            if desired_target_id is None else
                            self.protection_amender(*args, desired_target_id)
                        )
                    except Exception:
                        amended = False
                    if amended:
                        self._management_incomplete.discard(symbol)
                        reconciled.append(symbol)
                    else:
                        self._management_incomplete.add(symbol)
                    continue
                if stops and desired_stop_quantity > 0:
                    # A mismatched working STOP cannot safely be replaced
                    # by cancel-first recovery when atomic amendment is
                    # unavailable. Retain its existing protection and keep
                    # reconciliation incomplete for an explicit repair.
                    self._management_incomplete.add(symbol)
                    continue
                if stops and not self._cancel_working_order(stops[0]):
                    self._management_incomplete.add(symbol)
                    continue
                if stops:
                    self._exit_orders.pop((identity, "STOP"), None)
                    self._exit_keys.pop((identity, "STOP"), None)
                    self._reconcile_terminal_exits()
                if desired_stop_quantity == 0:
                    self._management_incomplete.discard(symbol)
                    reconciled.append(symbol)
                    continue
                # Recovery must never dispatch a new STOP without a durable
                # pre-dispatch claim. An absent/closed store is NOT a safe
                # in-memory fallback: the prior process may already have
                # submitted this order and lost its acknowledgment.
                if self.durable_store is None:
                    self._management_incomplete.add(symbol)
                    continue
                try:
                    newly_claimed = self.durable_store.claim_protective_stop_intent(
                        lifecycle_id=identity, symbol=symbol,
                    )
                except Exception:
                    newly_claimed = False
                if not newly_claimed:
                    self._management_incomplete.add(symbol)
                    continue
                try:
                    result = self._place_exit(
                        symbol, desired_stop_quantity, stop, "STOP", identity,
                        contingent_target_order_id=(
                            None if target is None else target.order_id
                        ),
                        protective_intent_preclaimed=True,
                    )
                except Exception:
                    # The gateway may have accepted the order before an
                    # exception or lost acknowledgement. Retain the durable
                    # claim and the unresolved management state; a subsequent
                    # reconciliation must not dispatch a duplicate STOP.
                    self._management_incomplete.add(symbol)
                    continue
                if result.protection_active:
                    self._management_incomplete.discard(symbol)
                    performance_diagnostics.record_protection_event(
                        state="PROTECTION_RECONCILED",
                        symbol=symbol,
                        lifecycle_id=identity,
                        authoritative_open_quantity=quantity,
                        protected_quantity=desired_stop_quantity,
                        stop_price=stop,
                        order_id=result.order_id,
                        reason="RESTORED_BRACKET_PROTECTION_SUBMITTED",
                    )
                    reconciled.append(symbol)
                else:
                    self._management_incomplete.add(symbol)
        return tuple(sorted(set(reconciled)))

    def _structural_stop(self, symbol: str, identity: str) -> Decimal | None:
        if self.order_book is None:
            return None
        for order in reversed(self.order_book.history()):
            if (
                order.symbol == symbol
                and order.request.side is OrderSide.BUY
                and order.request.strategy_lifecycle_id == identity
            ):
                if order.request.structural_stop_price is not None:
                    return order.request.structural_stop_price
                raw_stop = order.request.metadata.get("structural_stop")
                if raw_stop is None:
                    return None
                try:
                    stop = Decimal(str(raw_stop))
                except (TypeError, ValueError):
                    return None
                return stop if stop > Decimal("0") else None
        return None

    def _execution_lifecycle(self, symbol: str) -> tuple[str | None, bool]:
        """Derive the lifecycle contributing the current net position.

        Closed historical lifecycles net to zero and therefore cannot shadow
        a later same-symbol trade.  More than one positive contributor, or an
        unidentified contributor mixed with an identified one, is ambiguous.
        """
        contributions: dict[str | None, Decimal] = {}
        if self.order_book is None:
            return None, False
        for order in self.order_book.history():
            if order.symbol != symbol or order.filled_quantity <= 0:
                continue
            identity = order.request.strategy_lifecycle_id
            delta = order.filled_quantity if order.request.side is OrderSide.BUY else -order.filled_quantity
            contributions[identity] = contributions.get(identity, Decimal("0")) + delta
        active = {identity: value for identity, value in contributions.items() if value > 0}
        if len(active) == 1:
            identity = next(iter(active))
            return identity, identity is None and len(active) > 1
        return None, len(active) > 1

    def submit_entry_decision(
        self, signal: object, shares: int, risk_dollars: Decimal,
        *, opportunity_id: str | None = None,
        opportunity_anchor: Decimal | None = None,
        opportunity_deadline: datetime | None = None,
        lifecycle_number: int = 1,
        max_lifecycles_per_opportunity: int = 3,
        max_displacement_percent: Decimal = Decimal("1.5"),
        max_displacement_absolute: Decimal = Decimal("0.05"),
        provenance: str = "AUTONOMOUS_ORIGINAL_ENTRY",
    ) -> PaperEntryAuthorizationDecision:
        """Run the unchanged PAPER entry path and expose its terminal gate."""
        result = self._entry_decision(
            signal, shares, risk_dollars,
            opportunity_id=opportunity_id, opportunity_anchor=opportunity_anchor,
            opportunity_deadline=opportunity_deadline, lifecycle_number=lifecycle_number,
            max_lifecycles_per_opportunity=max_lifecycles_per_opportunity,
            max_displacement_percent=max_displacement_percent,
            max_displacement_absolute=max_displacement_absolute, provenance=provenance,
        )
        assert isinstance(result, PaperEntryAuthorizationDecision)
        return result

    def prepare_entry_decision(
        self, signal: object, shares: int, risk_dollars: Decimal,
        *, opportunity_id: str | None = None,
        opportunity_anchor: Decimal | None = None,
        opportunity_deadline: datetime | None = None,
        lifecycle_number: int = 1,
        max_lifecycles_per_opportunity: int = 3,
        max_displacement_percent: Decimal = Decimal("1.5"),
        max_displacement_absolute: Decimal = Decimal("0.05"),
        provenance: str = "AUTONOMOUS_ORIGINAL_ENTRY",
    ) -> PaperEntryPreparation:
        """Build the native placement without placing or claiming its lifecycle.

        The caller must retain this exact placement and independently revalidate
        current strategy authorization and controller gates before dispatch.
        Preparation does not reserve capital, queue review, or authorize a buy.
        """
        result = self._entry_decision(
            signal, shares, risk_dollars,
            opportunity_id=opportunity_id, opportunity_anchor=opportunity_anchor,
            opportunity_deadline=opportunity_deadline, lifecycle_number=lifecycle_number,
            max_lifecycles_per_opportunity=max_lifecycles_per_opportunity,
            max_displacement_percent=max_displacement_percent,
            max_displacement_absolute=max_displacement_absolute, provenance=provenance,
            prepare_only=True,
        )
        assert isinstance(result, PaperEntryPreparation)
        return result

    def _entry_decision(
        self, signal: object, shares: int, risk_dollars: Decimal,
        *, opportunity_id: str | None = None,
        opportunity_anchor: Decimal | None = None,
        opportunity_deadline: datetime | None = None,
        lifecycle_number: int = 1,
        max_lifecycles_per_opportunity: int = 3,
        max_displacement_percent: Decimal = Decimal("1.5"),
        max_displacement_absolute: Decimal = Decimal("0.05"),
        provenance: str = "AUTONOMOUS_ORIGINAL_ENTRY",
        prepare_only: bool = False,
    ) -> PaperEntryAuthorizationDecision | PaperEntryPreparation:
        symbol = str(getattr(signal, "symbol", "")).strip().upper()
        strategy_owner = str(
            getattr(signal, "strategy_owner", None)
            or getattr(signal, "strategy_id", "WARRIOR_MOMENTUM_V1")
        ).strip().upper()
        if strategy_owner.startswith("WARRIOR_MOMENTUM"):
            strategy_owner = "WARRIOR_MOMENTUM"
        trigger = Decimal(getattr(signal, "entry_trigger"))
        identity = lifecycle_identity(signal)
        if (
            lifecycle_number > 1
            and getattr(signal, "structural_episode_id", None)
            and not getattr(signal, "taxonomy_execution_identity", None)
            and not getattr(signal, "lifecycle_id", None)
        ):
            identity = f"{identity}|ATTEMPT|{lifecycle_number}"
        opportunity = opportunity_id or opportunity_identity(signal)
        gates: list[PaperEntryGateDecision] = []
        performance_diagnostics.record_entry_counter(
            "entry_preparations" if prepare_only else "entry_authorizations"
        )
        performance_diagnostics.record_entry_lifecycle(
            identity,
            symbol=symbol,
            setup_type=getattr(getattr(signal, "setup_type", None), "value", getattr(signal, "setup_type", None)),
            trigger_price=trigger,
            structural_stop=getattr(signal, "stop_price", None),
            authorization_timestamp=datetime.now(UTC),
            requested_quantity=shares,
            initial_limit=trigger,
            taxonomy_strategy_id=getattr(signal, "taxonomy_strategy_id", None),
            taxonomy_strategy_memberships=getattr(signal, "taxonomy_strategy_memberships", ()),
            opportunity_id=opportunity,
            opportunity_anchor=(
                getattr(signal, "taxonomy_opportunity_anchor", None)
                or opportunity
            ),
            execution_identity=getattr(signal, "taxonomy_execution_identity", None),
            invalidation_reason=getattr(signal, "taxonomy_invalidation_reason", ()),
        )

        def gate(name: str, passed: bool, observed: object, required: object) -> bool:
            gates.append(PaperEntryGateDecision(
                name, passed, str(observed), str(required),
            ))
            return passed

        def refused(
            reason: PaperEntryAuthorizationReason, *, constructed: bool = False,
            attempted: bool = False, placement: str | None = None,
        ) -> PaperEntryAuthorizationDecision | PaperEntryPreparation:
            performance_diagnostics.record_entry_funnel(
                symbol=symbol, stage="ENTRY_PREPARATION" if prepare_only else "PAPER_AUTHORIZATION", outcome="REJECTED",
                reason=reason.value, timestamp=datetime.now(UTC),
            )
            if reason is PaperEntryAuthorizationReason.DUPLICATE_LIFECYCLE:
                performance_diagnostics.record_entry_counter(
                    "same_lifecycle_suppression_after_expiry"
                )
            performance_diagnostics.record_entry_lifecycle(
                identity,
                risk_approved=False,
                terminal_state="PREPARATION_REFUSED" if prepare_only else "AUTHORIZATION_REFUSED",
                expiry_reason=reason.value,
            )
            decision = PaperEntryAuthorizationDecision(
                PaperEntryAuthorizationResult.REFUSED, reason, symbol, identity,
                tuple(gates), constructed, attempted, placement,
            )
            return PaperEntryPreparation(decision, None) if prepare_only else decision

        if self.entry_qualification is not None:
            try:
                qualified = self.entry_qualification(signal) is True
            except Exception:
                qualified = False
            if not gate("strategy_qualification", qualified, qualified, True):
                return refused(PaperEntryAuthorizationReason.STRATEGY_NOT_QUALIFIED)

        if not gate("environment", self.mode.strip().upper() == "PAPER", self.mode, "PAPER"):
            return refused(PaperEntryAuthorizationReason.ENVIRONMENT_MISMATCH)
        if not gate("paper_enabled", self.enabled, self.enabled, True):
            return refused(PaperEntryAuthorizationReason.PAPER_DISABLED)
        if not gate("symbol", bool(symbol), bool(symbol), True):
            return refused(PaperEntryAuthorizationReason.INVALID_SYMBOL)
        if not gate("quantity", shares > 0, shares, "> 0"):
            return refused(PaperEntryAuthorizationReason.INVALID_QUANTITY)
        if not gate(
            "broker_readiness", self.readiness is AutonomousPaperReadiness.READY,
            self.readiness.value, AutonomousPaperReadiness.READY.value,
        ):
            return refused(PaperEntryAuthorizationReason.BROKER_NOT_READY)
        with self._lock:
            self._reconcile_terminal_entries()
            self._reconcile_terminal_exits()
            working = bool(
                self.order_book is not None
                and self.order_book.open_orders_for_symbol(symbol)
            )
            if not gate("working_order_clear", not working, working, False):
                return refused(PaperEntryAuthorizationReason.WORKING_ORDER_EXISTS)
            positioned = self._authoritative_quantity(symbol) > 0
            active = self._active_by_symbol.get(symbol) is not None
            if not gate("position_clear", not (positioned or active), positioned or active, False):
                return refused(PaperEntryAuthorizationReason.POSITION_EXISTS)
            duplicate = self._identity_seen(identity)
            if not duplicate and self.durable_store is None and self._durable_lifecycle_seen(identity):
                duplicate = True
            if not gate("lifecycle_clear", not duplicate, duplicate, False):
                return refused(PaperEntryAuthorizationReason.DUPLICATE_LIFECYCLE)
            if self.durable_store is not None and self.durable_store.consumed_opportunity(opportunity) is not None:
                return refused(PaperEntryAuthorizationReason.DUPLICATE_LIFECYCLE)
            historical_lifecycles = set()
            if self.order_book is not None and self.durable_store is None:
                historical_lifecycles = {
                    str(item.request.strategy_lifecycle_id)
                    for item in self.order_book.history()
                    if item.request.strategy_lifecycle_id
                    and item.request.metadata.get("opportunity_id") == opportunity
                    and item.request.side is OrderSide.BUY
                }
            if len(historical_lifecycles) >= max_lifecycles_per_opportunity:
                return refused(PaperEntryAuthorizationReason.DUPLICATE_LIFECYCLE)
            anchor = opportunity_anchor
            deadline = opportunity_deadline
            if self.order_book is not None:
                for item in self.order_book.history():
                    if item.request.metadata.get("opportunity_id") == opportunity:
                        prior = item.request.metadata
                        if anchor is None and prior.get("opportunity_original_entry") is not None:
                            anchor = Decimal(str(prior["opportunity_original_entry"]))
                        if deadline is None and prior.get("opportunity_deadline") is not None:
                            deadline = datetime.fromisoformat(str(prior["opportunity_deadline"]))
                        break
            anchor = trigger if anchor is None else anchor
            if deadline is None:
                signal_timestamp = getattr(signal, "timestamp", None)
                if isinstance(signal_timestamp, datetime):
                    deadline = signal_timestamp + BAR_INTERVAL
            session_deadline = getattr(signal, "entry_session_deadline", None)
            if strategy_owner == "QUICK_SCALPER" and session_deadline is not None:
                deadline = min(deadline, session_deadline) if deadline is not None else session_deadline
            if trigger > min(
                anchor * (Decimal("1") + max_displacement_percent / Decimal("100")),
                anchor + max_displacement_absolute,
            ):
                return refused(PaperEntryAuthorizationReason.EXPOSURE_LIMIT)
            try:
                request = self.order_command_factory.create_placement_request(
                    OrderEntryCommand(
                        symbol=symbol, side="BUY", quantity=Decimal(shares),
                        order_type="LIMIT", limit_price=trigger,
                        stop_price=None, time_in_force="DAY",
                        strategy_lifecycle_id=identity,
                        metadata={
                            **self._strategy_metadata(signal),
                            "source": "autonomous-paper",
                            "reason": "ENTRY",
                            "provenance": provenance,
                            "strategy_owner": strategy_owner,
                            "strategy_id": str(getattr(signal, "strategy_id", strategy_owner)),
                            "opportunity_id": opportunity,
                            "generation_id": getattr(signal, "generation_id", None),
                            "opportunity_original_entry": str(anchor),
                            "opportunity_deadline": None if deadline is None else deadline.isoformat(),
                            "lifecycle_number": str(lifecycle_number),
                            "max_lifecycles_per_opportunity": str(max_lifecycles_per_opportunity),
                            "risk_dollars": str(risk_dollars),
                            "lifecycle_id": identity,
                            "replacement_sequence": "0",
                            "original_planned_entry": str(trigger),
                            "structural_stop": str(getattr(signal, "stop_price", "")),
                            "adaptive_target": str(getattr(signal, "adaptive_target", "")),
                            "authorization_id": getattr(signal, "authorization_id", None),
                            "execution_quote_id": getattr(signal, "execution_quote_id", None),
                            **({
                                f"scalp_{name}": (
                                    value.isoformat() if isinstance(value, datetime)
                                    else str(value)
                                )
                                for name in (
                                    "execution_bid", "entry_trigger", "stop_price",
                                    "risk_per_share", "adaptive_target",
                                    "execution_cost", "expected_move", "required_bid_move",
                                    "net_target_reward_r",
                                    "short_horizon_range", "velocity_cents_per_minute",
                                    "stream_sample_count", "stream_elapsed_seconds",
                                    "observed_bid_advance", "observed_ask_advance", "momentum_confidence",
                                    "required_net_target_reward_r", "stream_upward_updates",
                                    "stream_price_change_updates",
                                    "cent_target_move",
                                    "cent_profit_defense_floor",
                                    "support_source", "support_timestamp",
                                    "execution_quote_timestamp", "provider_bid_timestamp",
                                    "provider_ask_timestamp",
                                )
                                if (value := getattr(signal, name, None)) is not None
                            } if strategy_owner == "QUICK_SCALPER" else {}),
                            "taxonomy_strategy_id": getattr(signal, "taxonomy_strategy_id", None),
                            "taxonomy_strategy_memberships": list(getattr(signal, "taxonomy_strategy_memberships", ())),
                            "opportunity_anchor": str(getattr(signal, "taxonomy_opportunity_anchor", "")),
                            "execution_identity": getattr(signal, "taxonomy_execution_identity", None),
                            "structural_episode_id": getattr(signal, "structural_episode_id", None)
                            or getattr(signal, "detector_episode_id", None),
                            "taxonomy_invalidation_reason": list(getattr(signal, "taxonomy_invalidation_reason", ())),
                            "entry_validity_seconds": str(
                                int(BAR_INTERVAL.total_seconds())
                            ),
                            **({
                                "scalp_entry_session_deadline": (
                                    signal.entry_session_deadline.isoformat()
                                    if getattr(signal, "entry_session_deadline", None) else None
                                ),
                                "scalp_maximum_holding_seconds": str(getattr(signal, "maximum_holding_seconds", 300)),
                                **({"scalp_extended_entry_sessions": True}
                                   if getattr(signal, "extended_entry_sessions", False) else {}),
                            } if strategy_owner == "QUICK_SCALPER" else {}),
                        },
                    )
                )
            except Exception:
                gate("order_constructible", False, False, True)
                return refused(PaperEntryAuthorizationReason.ORDER_CONSTRUCTION_FAILED)
            gate("order_constructible", True, True, True)
            if prepare_only:
                performance_diagnostics.record_entry_funnel(
                    symbol=symbol, stage="ENTRY_PREPARATION", outcome="PREPARED",
                    timestamp=datetime.now(UTC),
                )
                return PaperEntryPreparation(
                    PaperEntryAuthorizationDecision(
                        PaperEntryAuthorizationResult.PREPARED,
                        PaperEntryAuthorizationReason.ENTRY_PREPARED, symbol, identity,
                        tuple(gates), True, False, None,
                    ),
                    request,
                )
            try:
                result = self.trading_service.place_order(request)
            except Exception:
                gate("submission", False, "EXCEPTION", "SUCCESS")
                return refused(
                    PaperEntryAuthorizationReason.GATEWAY_FAILURE,
                    constructed=True, attempted=True,
                )
            gate("submission", result.success, result.decision.value, "SUCCESS")
            performance_diagnostics.record_entry_funnel(
                symbol=symbol,
                stage="ORDER_ACKNOWLEDGED" if result.success else "ORDER_REJECTED",
                outcome="ACCEPTED" if result.success else "REJECTED",
                reason=None if result.success else result.decision.value,
                timestamp=datetime.now(UTC),
            )
            if not result.success:
                reasons = {
                    OrderPlacementDecision.DISABLED: PaperEntryAuthorizationReason.ORDER_PLACEMENT_DISABLED,
                    OrderPlacementDecision.SESSION_INVALID: PaperEntryAuthorizationReason.SESSION_BLOCKED,
                    OrderPlacementDecision.GATEWAY_FAILURE: PaperEntryAuthorizationReason.GATEWAY_FAILURE,
                    OrderPlacementDecision.ORDER_REJECTED: PaperEntryAuthorizationReason.ORDER_REJECTED,
                }
                return refused(
                    reasons[result.decision], constructed=True, attempted=True,
                    placement=result.decision.value,
                )
            self._remember(self._seen_entries, identity)
            if lifecycle_number > 1:
                performance_diagnostics.record_entry_counter(
                    "new_lifecycle_authorizations_after_expiry"
                )
            self._active_by_symbol[symbol] = identity
            self._entry_orders[identity] = result.broker_order_id
            performance_diagnostics.record_entry_counter("entry_orders_submitted")
            performance_diagnostics.record_entry_funnel(
                symbol=symbol, stage="PAPER_AUTHORIZATION", outcome="ACCEPTED",
                timestamp=datetime.now(UTC),
            )
            performance_diagnostics.record_entry_funnel(
                symbol=symbol, stage="ORDER_SUBMITTED", outcome="ACCEPTED",
                timestamp=datetime.now(UTC),
            )
            performance_diagnostics.record_entry_lifecycle(
                identity,
                risk_approved=True,
                submit_timestamp=datetime.now(UTC),
                broker_order_id=result.broker_order_id,
                working_timestamp=datetime.now(UTC),
                terminal_state="WORKING",
            )
            return PaperEntryAuthorizationDecision(
                PaperEntryAuthorizationResult.AUTHORIZED,
                PaperEntryAuthorizationReason.AUTHORIZED, symbol, identity,
                tuple(gates), True, True, result.decision.value,
            )

    def adopt_entry_acknowledgement(self, placement: OrderPlacementRequest,
                                   result: OrderPlacementResult, *, require_active: bool = False) -> bool:
        """Register an externally reviewed entry only from the canonical book.

        This does not authorize or resubmit an order. Adoption survives entry
        disablement/deadline expiry: an acknowledged position still needs its
        owner. The owning runtime must install management state and reconcile
        subsequent fills before any autonomous integration is activated.
        """
        if (self.mode.strip().upper() != "PAPER" or self.order_book is None
                or not isinstance(placement, OrderPlacementRequest)
                or not isinstance(result, OrderPlacementResult) or not result.success):
            return False
        r = placement.order
        router = getattr(self.trading_service, "router", None)
        if (router is None or r.account_id != router.account_id
                or placement.session_id != router.session_id):
            return False
        identity = r.strategy_lifecycle_id
        owner = r.metadata.get("strategy_owner")
        if (not identity or r.side.value != "BUY" or r.order_type.value != "LIMIT"
                or r.metadata.get("source") != "autonomous-paper"
                or r.metadata.get("reason") != "ENTRY"
                or owner not in {"WARRIOR_MOMENTUM", "QUICK_SCALPER"}
                or not identity.startswith(("WARRIOR_MOMENTUM_V1|" if owner == "WARRIOR_MOMENTUM"
                                            else "QUICK_SCALPER|"))
                or result.request_id != r.request_id):
            return False
        command = sha256((identity + "|" + str(r.metadata.get("replacement_sequence", "0"))).encode()).hexdigest()
        signature = sha256(json.dumps(dict(r.metadata), sort_keys=True, default=str).encode()).hexdigest()
        if result.client_order_id != router.client_id(command):
            return False
        with self._lock:
            try:
                order = self.order_book.get(result.broker_order_id)
                native = order.request
                fields = ("symbol", "quantity", "limit_price", "stop_price",
                          "strategy_lifecycle_id")
                if (any(getattr(native, name) != getattr(r, name) for name in fields)
                        or native.client_order_id != result.client_order_id
                        or native.metadata.get("controller_command_id") != command
                        or native.metadata.get("policy_version") != "DESKTOP_PAPER_ENTRY_V1:" + signature
                        or native.side.value != r.side.value
                        or native.order_type.value != r.order_type.value
                        or native.time_in_force.value != r.time_in_force.value
                        or any(native.metadata.get(k) != r.metadata.get(k) for k in
                               ("source", "reason", "strategy_owner", "opportunity_id",
                                "structural_stop", "risk_dollars", "opportunity_deadline"))
                        or native.metadata.get("chase_deadline") != (
                            r.metadata.get("chase_deadline") or r.metadata.get("opportunity_deadline"))
                        or native.structural_stop_price is None
                        or not 0 < native.structural_stop_price < r.limit_price):
                    return False
                current = self._active_by_symbol.get(r.symbol)
                if current is not None and current != identity:
                    return False
                quantity = sum((item.filled_quantity * (1 if item.request.side is OrderSide.BUY else -1)
                    for item in self.order_book.history()
                    if item.symbol == r.symbol and item.request.strategy_lifecycle_id == identity), Decimal("0"))
                if quantity < 0:
                    return False
                if require_active and order.is_terminal and quantity <= 0:
                    return False
            except Exception:
                return False
            self._remember(self._seen_entries, identity)
            self._entry_orders[identity] = order.order_id
            if not order.is_terminal or quantity > 0:
                self._active_by_symbol[r.symbol] = identity
            return True

    def submit_entry(self, signal: object, shares: int, risk_dollars: Decimal) -> bool:
        """Compatibility boundary retaining the historical boolean contract."""

        return self.submit_entry_decision(signal, shares, risk_dollars).authorized

    def submit_add_on(
        self, signal: object, shares: int, risk_dollars: Decimal, *,
        parent_lifecycle_id: str, add_on_id: str,
    ) -> PaperEntryAuthorizationDecision:
        """Submit one explicitly authorized add-on as a correlated LIMIT BUY."""
        symbol = str(getattr(signal, "symbol", "")).strip().upper()
        identity = str(parent_lifecycle_id).strip()
        if not symbol or not identity or not add_on_id or shares <= 0:
            return PaperEntryAuthorizationDecision(
                PaperEntryAuthorizationResult.REFUSED,
                PaperEntryAuthorizationReason.INVALID_QUANTITY, symbol, identity, (),
            )
        with self._lock:
            if self.readiness is not AutonomousPaperReadiness.READY or self.order_book is None:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.BROKER_NOT_READY, symbol, identity, (),
                )
            if self._authoritative_quantity(symbol) <= 0:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.POSITION_EXISTS, symbol, identity, (),
                )
            history = self.order_book.history()
            if any(item.request.metadata.get("add_on_id") == add_on_id for item in history):
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.WORKING_ORDER_EXISTS, symbol, identity, (),
                )
            if any(
                not item.is_terminal and item.request.side is OrderSide.BUY
                and item.request.strategy_lifecycle_id == identity
                for item in self.order_book.open_orders_for_symbol(symbol)
            ):
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.WORKING_ORDER_EXISTS, symbol, identity, (),
                )
            request = self.order_command_factory.create_placement_request(
                OrderEntryCommand(
                    symbol=symbol, side="BUY", quantity=Decimal(shares),
                    order_type="LIMIT", limit_price=Decimal(getattr(signal, "entry_trigger")),
                    stop_price=None, time_in_force="DAY",
                    strategy_lifecycle_id=identity,
                    metadata={
                        **self._lifecycle_strategy_metadata(identity),
                        "source": "autonomous-paper",
                        "reason": "AUTONOMOUS_ADD_ON_ENTRY",
                        "provenance": "AUTONOMOUS_ADD_ON_ENTRY",
                        "lifecycle_id": identity,
                        "parent_lifecycle_id": identity,
                        "add_on_id": add_on_id,
                        "risk_dollars": str(risk_dollars),
                    },
                )
            )
            try:
                result = self.trading_service.place_order(request)
            except Exception:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.GATEWAY_FAILURE, symbol, identity, (),
                )
            if not result.success:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.ORDER_REJECTED, symbol, identity, (),
                )
            return PaperEntryAuthorizationDecision(
                PaperEntryAuthorizationResult.AUTHORIZED,
                PaperEntryAuthorizationReason.AUTHORIZED, symbol, identity, (),
                True, True, result.decision.value,
            )

    def submit_rearmed_entry(
        self, signal: object, shares: int, risk_dollars: Decimal, *,
        opportunity_id: str | None = None,
        opportunity_anchor: Decimal | None = None,
        max_lifecycles_per_opportunity: int = 3,
        max_displacement_percent: Decimal = Decimal("1.5"),
        max_displacement_absolute: Decimal = Decimal("0.05"),
        now: datetime | None = None,
    ) -> PaperEntryAuthorizationDecision:
        """Start an explicitly re-armed lifecycle without resetting its anchor."""
        opportunity = opportunity_id or opportunity_identity(signal)
        symbol = str(getattr(signal, "symbol", "")).strip().upper()
        identity = lifecycle_identity(signal)
        if max_lifecycles_per_opportunity <= 0:
            return PaperEntryAuthorizationDecision(
                PaperEntryAuthorizationResult.REFUSED,
                PaperEntryAuthorizationReason.EXPOSURE_LIMIT, symbol, identity, (),
            )
        with self._lock:
            if self.order_book is None:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.BROKER_NOT_READY, symbol, identity, (),
                )
            if self._authoritative_quantity(symbol) > 0:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.POSITION_EXISTS, symbol, identity, (),
                )
            if self.order_book.open_orders_for_symbol(symbol):
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.WORKING_ORDER_EXISTS, symbol, identity, (),
                )
            entries = [
                item for item in self.order_book.history()
                if item.request.side is OrderSide.BUY
                and item.request.metadata.get("opportunity_id") == opportunity
            ]
            lifecycle_ids = {
                item.request.strategy_lifecycle_id for item in entries
                if item.request.strategy_lifecycle_id
            }
            if len(lifecycle_ids) >= max_lifecycles_per_opportunity:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.OPPORTUNITY_LIFECYCLE_LIMIT_EXHAUSTED,
                    symbol, identity, (),
                )
            anchor = opportunity_anchor
            deadline = None
            for item in entries:
                value = item.request.metadata.get("opportunity_original_entry")
                if value is not None:
                    anchor = Decimal(str(value))
                if deadline is None and item.request.metadata.get("opportunity_deadline"):
                    deadline = datetime.fromisoformat(
                        str(item.request.metadata["opportunity_deadline"])
                    )
                if anchor is not None and deadline is not None:
                    break
            if deadline is not None and now is not None and now > deadline:
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.CHASE_WINDOW_EXPIRED,
                    symbol, identity, (),
                )
            trigger = Decimal(str(getattr(signal, "entry_trigger")))
            if anchor is not None and trigger > min(
                anchor * (Decimal("1") + max_displacement_percent / Decimal("100")),
                anchor + max_displacement_absolute,
            ):
                return PaperEntryAuthorizationDecision(
                    PaperEntryAuthorizationResult.REFUSED,
                    PaperEntryAuthorizationReason.EXPOSURE_LIMIT, symbol, identity, (),
                )
            lifecycle_number = len(lifecycle_ids) + 1
        return self.submit_entry_decision(
            signal, shares, risk_dollars, opportunity_id=opportunity,
            opportunity_anchor=anchor, lifecycle_number=lifecycle_number,
            max_lifecycles_per_opportunity=max_lifecycles_per_opportunity,
            max_displacement_percent=max_displacement_percent,
            max_displacement_absolute=max_displacement_absolute,
            provenance="AUTONOMOUS_FAST_MOMENTUM_REARM",
        )

    def replace_entry_order(
        self,
        *,
        lifecycle_id: str,
        replacement_limit: Decimal,
        structural_stop: Decimal,
        original_risk_budget: Decimal,
        account_equity: Decimal,
        buying_power: Decimal,
        existing_exposure: Decimal = Decimal("0"),
        maximum_position_equity_percentage: Decimal = Decimal("0.50"),
        maximum_position_dollars: Decimal = Decimal("25000"),
        maximum_quantity: int = 10000,
        revalidate: Callable[[], bool] | None = None,
        reason: str = "adaptive-entry-replacement",
        now: datetime | None = None,
        max_replacements: int = 2,
    ) -> PaperEntryReplacementDecision:
        """Explicitly replace one working entry after full revalidation.

        This is a dormant execution foundation: no runtime path calls it merely
        because a quote moved.  The predecessor is cancelled and verified
        terminal before a new LIMIT is authorized.  All quantity calculations
        are for the same lifecycle, so a new broker order cannot reset its risk
        budget or duplicate an already-filled quantity.
        """
        identity = str(lifecycle_id).strip()
        normalized_reason = str(reason).strip() or "adaptive-entry-replacement"
        if not identity or replacement_limit <= 0 or structural_stop <= 0:
            return PaperEntryReplacementDecision(
                PaperEntryReplacementState.REFUSED, "", identity,
                "INVALID_REPLACEMENT_INPUT",
            )
        if not all(
            value.is_finite() and value >= 0
            for value in (original_risk_budget, account_equity, buying_power,
                          existing_exposure, maximum_position_dollars)
        ) or not maximum_position_equity_percentage.is_finite():
            return PaperEntryReplacementDecision(
                PaperEntryReplacementState.REFUSED, "", identity,
                "INVALID_ACCOUNT_CONTEXT",
            )
        with self._lock:
            if self.readiness is not AutonomousPaperReadiness.READY:
                return self._replacement_refused(identity, "BROKER_NOT_READY")
            if self.order_book is None:
                return self._replacement_refused(identity, "ORDER_BOOK_UNAVAILABLE")
            symbol = ""
            predecessor_id = self._entry_orders.get(identity)
            predecessor = None
            if self.order_book is not None and predecessor_id is not None:
                try:
                    predecessor = self.order_book.get(predecessor_id)
                except Exception:
                    predecessor = None
            if predecessor is None or predecessor.request.strategy_lifecycle_id != identity:
                return self._replacement_refused(identity, "PREDECESSOR_NOT_FOUND")
            symbol = predecessor.symbol
            if predecessor.request.side is not OrderSide.BUY or predecessor.is_terminal:
                return self._replacement_refused(identity, "PREDECESSOR_NOT_WORKING", symbol)
            if predecessor.request.order_type is not OrderType.LIMIT:
                return self._replacement_refused(identity, "PREDECESSOR_NOT_LIMIT", symbol)
            try:
                sequence = int(predecessor.request.metadata.get("replacement_sequence", 0)) + 1
            except (TypeError, ValueError):
                return self._replacement_refused(identity, "INVALID_REPLACEMENT_SEQUENCE", symbol)
            if sequence > max_replacements:
                return self._replacement_refused(identity, "REPLACEMENT_LIMIT_EXHAUSTED", symbol, predecessor_id, sequence)
            deadline = predecessor.request.metadata.get("chase_deadline")
            if deadline is None:
                deadline = predecessor.request.entry_valid_until
            if deadline is not None and now is not None:
                try:
                    deadline_value = (
                        deadline if isinstance(deadline, datetime)
                        else datetime.fromisoformat(str(deadline))
                    )
                except (TypeError, ValueError):
                    return self._replacement_refused(identity, "INVALID_CHASE_DEADLINE", symbol, predecessor_id, sequence)
                if now > deadline_value:
                    return self._replacement_refused(identity, "CHASE_WINDOW_EXPIRED", symbol, predecessor_id, sequence)
            if revalidate is None:
                return self._replacement_refused(identity, "REVALIDATION_REQUIRED", symbol, predecessor_id, sequence)
            if replacement_limit <= structural_stop:
                return self._replacement_refused(identity, "STRUCTURAL_STOP_INVALID", symbol, predecessor_id, sequence)

            if not self._cancel_entry_predecessor(predecessor):
                return self._replacement_refused(identity, "CANCELLATION_NOT_CONFIRMED", symbol, predecessor_id, sequence)
            try:
                cancelled = self.order_book.get(predecessor.order_id)
            except Exception:
                return self._replacement_refused(identity, "PREDECESSOR_STATE_UNAVAILABLE", symbol, predecessor_id, sequence)
            if not cancelled.is_terminal or cancelled.status.value != "CANCELLED":
                return self._replacement_refused(identity, "CANCELLATION_NOT_CONFIRMED", symbol, predecessor_id, sequence)
            try:
                valid = bool(revalidate())
            except Exception:
                valid = False
            if not valid:
                return self._replacement_refused(identity, "REVALIDATION_FAILED", symbol, predecessor_id, sequence)

            filled, consumed_risk, average_fill = self._lifecycle_fill_state(identity, structural_stop)
            remaining_risk = max(Decimal("0"), original_risk_budget - consumed_risk)
            risk_per_share = replacement_limit - structural_stop
            risk_quantity = int((remaining_risk / risk_per_share).to_integral_value(rounding=ROUND_FLOOR)) if risk_per_share > 0 else 0
            position_quantity = self._authoritative_quantity(symbol)
            predecessor_remaining = int(cancelled.remaining_quantity)
            if self.position_quantity_source is not None:
                position_quantity = Decimal(self.position_quantity_source(symbol))
            if position_quantity < filled:
                return self._replacement_refused(identity, "POSITION_STATE_CONTRADICTS_FILLS", symbol, predecessor_id, sequence)
            notional_room = max(
                Decimal("0"),
                min(maximum_position_dollars, account_equity * maximum_position_equity_percentage)
                - existing_exposure,
            )
            notional_quantity = int((notional_room / replacement_limit).to_integral_value(rounding=ROUND_FLOOR))
            buying_power_quantity = int((buying_power / replacement_limit).to_integral_value(rounding=ROUND_FLOOR))
            quantity = max(0, min(
                predecessor_remaining, risk_quantity, notional_quantity,
                buying_power_quantity, int(maximum_quantity),
            ))
            if quantity <= 0:
                return self._replacement_refused(identity, "REMAINING_AUTHORIZATION_EXHAUSTED", symbol, predecessor_id, sequence)
            original_planned = predecessor.request.metadata.get(
                "original_planned_entry", predecessor.request.limit_price,
            )
            try:
                request = self.order_command_factory.create_placement_request(
                    OrderEntryCommand(
                        symbol=symbol, side="BUY", quantity=Decimal(quantity),
                        order_type="LIMIT", limit_price=replacement_limit,
                        stop_price=None, time_in_force="DAY",
                        strategy_lifecycle_id=identity,
                        metadata={
                            **self._lifecycle_strategy_metadata(identity),
                            "source": "autonomous-paper",
                            "reason": "ENTRY_REPLACEMENT",
                            "provenance": "AUTONOMOUS_ADAPTIVE_ENTRY_REPLACEMENT",
                            "lifecycle_id": identity,
                            "predecessor_order_id": predecessor.order_id,
                            **{k: predecessor.request.metadata[k] for k in (
                                "scalp_entry_session_deadline", "scalp_maximum_holding_seconds", "scalp_extended_entry_sessions"
                            ) if k in predecessor.request.metadata},
                            "replacement_sequence": str(sequence),
                            "replacement_reason": normalized_reason,
                            "original_planned_entry": str(original_planned),
                            "opportunity_id": predecessor.request.metadata.get("opportunity_id"),
                            "opportunity_original_entry": predecessor.request.metadata.get(
                                "opportunity_original_entry", str(original_planned),
                            ),
                            "opportunity_deadline": predecessor.request.metadata.get(
                                "opportunity_deadline",
                            ),
                            "structural_stop": str(structural_stop),
                            "risk_dollars": str(original_risk_budget),
                            "risk_consumed": str(consumed_risk),
                            "cumulative_filled_quantity": str(filled),
                            "remaining_requested_quantity": str(quantity),
                            "entry_validity_seconds": str(int(BAR_INTERVAL.total_seconds())),
                            "chase_deadline": (
                                None if deadline is None else str(deadline)
                            ),
                            "last_entry_mutation_at": (
                                None if now is None else now.isoformat()
                            ),
                        },
                    )
                )
                result = self.trading_service.place_order(request)
            except Exception:
                return self._replacement_refused(identity, "REPLACEMENT_SUBMISSION_FAILED", symbol, predecessor_id, sequence, quantity, filled)
            if not result.success:
                return self._replacement_refused(identity, "REPLACEMENT_REJECTED", symbol, predecessor_id, sequence, quantity, filled)
            replacement_id = result.broker_order_id
            try:
                replacement = self.order_book.get(replacement_id)
            except Exception:
                return self._replacement_refused(identity, "REPLACEMENT_STATE_UNAVAILABLE", symbol, predecessor_id, sequence, quantity, filled)
            if replacement.is_terminal or replacement.request.order_type is not OrderType.LIMIT:
                return self._replacement_refused(identity, "REPLACEMENT_NOT_WORKING_LIMIT", symbol, predecessor_id, sequence, quantity, filled)
            self._entry_orders[identity] = replacement_id
            performance_diagnostics.record_entry_counter("replacements_approved")
            performance_diagnostics.record_entry_counter("replacements_submitted")
            performance_diagnostics.record_entry_counter("replacements_succeeded")
            performance_diagnostics.record_pursuit_evaluation(
                reason="REPLACE_APPROVED",
                symbol=symbol,
                lifecycle_id=identity,
                predecessor_order_id=predecessor_id,
                replacement_order_id=replacement_id,
                replacement_count=sequence,
                requested_quantity=quantity,
                cumulative_filled_quantity=filled,
                timestamp=now or datetime.now(UTC),
            )
            performance_diagnostics.record_entry_lifecycle(
                identity,
                broker_order_id=replacement_id,
                replacement_order_id=replacement_id,
                replacement_timestamp=now or datetime.now(UTC),
                filled_quantity=filled,
                remaining_quantity=quantity,
                replacement_count=sequence,
                terminal_state="WORKING",
            )
            return PaperEntryReplacementDecision(
                PaperEntryReplacementState.SUBMITTED, symbol, identity, "SUBMITTED",
                predecessor_id, replacement_id, sequence, quantity, filled,
            )

    def consider_entry_replacement(
        self,
        *,
        lifecycle_id: str,
        current_ask: Decimal,
        now: datetime,
        structural_stop: Decimal,
        original_risk_budget: Decimal,
        account_equity: Decimal,
        buying_power: Decimal,
        existing_exposure: Decimal = Decimal("0"),
        maximum_position_equity_percentage: Decimal = Decimal("0.50"),
        maximum_position_dollars: Decimal = Decimal("25000"),
        maximum_quantity: int = 10000,
        revalidate: Callable[[], bool] | None = None,
        policy: PaperEntryReplacementPolicy = PaperEntryReplacementPolicy(),
        reason: str = "adaptive-entry-chase",
    ) -> PaperEntryReplacementDecision:
        """Evaluate one fresh observation for a bounded LIMIT replacement.

        This method is intentionally explicit and observation-driven.  Nothing
        calls it on a timer or solely because a quote increased.
        """
        identity = str(lifecycle_id).strip()
        performance_diagnostics.record_entry_counter("replacement_candidates")
        if current_ask <= 0 or now.tzinfo is None or now.utcoffset() is None:
            return self._replacement_refused(identity, "CURRENT_QUOTE_UNAVAILABLE")
        with self._lock:
            predecessor_id = self._entry_orders.get(identity)
            if self.order_book is None or predecessor_id is None:
                return self._replacement_refused(identity, "PREDECESSOR_NOT_FOUND")
            try:
                predecessor = self.order_book.get(predecessor_id)
            except Exception:
                return self._replacement_refused(identity, "PREDECESSOR_NOT_FOUND")
            if predecessor.is_terminal or predecessor.request.order_type is not OrderType.LIMIT:
                return self._replacement_refused(identity, "PREDECESSOR_NOT_WORKING", predecessor.symbol)
            predecessor_limit = predecessor.request.limit_price
            original = predecessor.request.metadata.get(
                "original_planned_entry", predecessor_limit,
            )
            try:
                original_price = Decimal(str(original))
            except Exception:
                return self._replacement_refused(identity, "ORIGINAL_ENTRY_UNAVAILABLE", predecessor.symbol)
            sequence = int(predecessor.request.metadata.get("replacement_sequence", 0))
            if sequence >= policy.max_replacements:
                return self._replacement_refused(identity, "REPLACEMENT_LIMIT_EXHAUSTED", predecessor.symbol, predecessor_id, sequence + 1)
            if predecessor_limit is None or current_ask <= predecessor_limit:
                return self._replacement_refused(identity, "PRICE_NOT_MOVED_ABOVE_PREDECESSOR", predecessor.symbol, predecessor_id, sequence + 1)
            last_mutation = predecessor.request.metadata.get(
                "last_entry_mutation_at",
            ) or predecessor.created_at
            try:
                last_mutation = (
                    last_mutation if isinstance(last_mutation, datetime)
                    else datetime.fromisoformat(str(last_mutation))
                )
            except (TypeError, ValueError):
                return self._replacement_refused(
                    identity, "INVALID_REPRICE_TIMESTAMP", predecessor.symbol,
                )
            if now - last_mutation < timedelta(seconds=float(
                policy.min_reprice_interval_seconds
            )):
                return self._replacement_refused(
                    identity, "REPRICE_INTERVAL_NOT_ELAPSED", predecessor.symbol,
                    predecessor_id, sequence + 1,
                )
            maximum = min(
                original_price * (Decimal("1") + policy.max_displacement_percent / Decimal("100")),
                original_price + policy.max_displacement_absolute,
            )
            if current_ask > maximum:
                return self._replacement_refused(identity, "CHASE_LIMIT_EXCEEDED", predecessor.symbol, predecessor_id, sequence + 1)
            replacement_limit = min(current_ask, maximum)
        return self.replace_entry_order(
            lifecycle_id=identity, replacement_limit=replacement_limit,
            structural_stop=structural_stop, original_risk_budget=original_risk_budget,
            account_equity=account_equity, buying_power=buying_power,
            existing_exposure=existing_exposure,
            maximum_position_equity_percentage=maximum_position_equity_percentage,
            maximum_position_dollars=maximum_position_dollars,
            maximum_quantity=maximum_quantity, revalidate=revalidate,
            reason=reason, now=now, max_replacements=policy.max_replacements,
        )

    consider_adaptive_entry = consider_entry_replacement

    # Explicit alias for callers that name the coordinator operation directly.
    replace_entry = replace_entry_order

    def _cancel_entry_predecessor(self, order: object) -> bool:
        try:
            cancellation = self.trading_service.cancel_order(
                self.order_command_factory.create_cancellation_request(
                    order.order_id, order.request.client_order_id,
                    source="autonomous-paper-entry-replace",
                )
            )
        except Exception:
            return False
        return cancellation is not None and cancellation.success

    def _lifecycle_fill_state(self, identity: str, structural_stop: Decimal) -> tuple[Decimal, Decimal, Decimal | None]:
        filled = Decimal("0")
        notional = Decimal("0")
        if self.order_book is None:
            return filled, Decimal("0"), None
        for order in self.order_book.history():
            if order.request.strategy_lifecycle_id != identity or order.request.side is not OrderSide.BUY:
                continue
            filled += order.filled_quantity
            if order.average_fill_price is not None:
                notional += order.filled_quantity * order.average_fill_price
        average = notional / filled if filled else None
        consumed = Decimal("0") if average is None else filled * max(Decimal("0"), average - structural_stop)
        return filled, consumed, average

    def _replacement_refused(
        self,
        identity: str, reason: str, symbol: str = "", predecessor: str | None = None,
        sequence: int = 0, quantity: int = 0, filled: Decimal = Decimal("0"),
    ) -> PaperEntryReplacementDecision:
        performance_diagnostics.record_pursuit_evaluation(
            reason=reason,
            symbol=symbol,
            lifecycle_id=identity,
            predecessor_order_id=predecessor,
            replacement_count=sequence,
            requested_quantity=quantity,
            cumulative_filled_quantity=filled,
            timestamp=datetime.now(UTC),
        )
        if str(reason).upper() in {
            "REPLACEMENT_SUBMISSION_FAILED", "REPLACEMENT_REJECTED",
            "REPLACEMENT_STATE_UNAVAILABLE", "REPLACEMENT_NOT_WORKING_LIMIT",
        }:
            performance_diagnostics.record_entry_counter("replacements_failed")
        return PaperEntryReplacementDecision(
            PaperEntryReplacementState.REFUSED, symbol, identity, reason,
            predecessor, None, sequence, quantity, filled,
        )

    def submit_exit(
        self, symbol: str, quantity: int, price: Decimal, reason: str,
        lifecycle_id: str | None = None,
    ) -> bool:
        return self.ensure_exit(
            symbol, quantity, price, reason, lifecycle_id,
        ).state is PaperExitSubmissionState.SUBMITTED

    def _exit_failure(
        self, *, state: PaperExitSubmissionState,
        symbol: str, lifecycle_id: str | None, role: str,
        failure_reason: PaperExitSubmissionFailureReason,
        order_id: str | None = None,
        activation_timestamp: datetime | None = None,
    ) -> PaperExitSubmissionDecision:
        """Return and expose one bounded exit-submission failure."""
        try:
            performance_diagnostics.record_management_event(
                state="PAPER_EXIT_SUBMISSION_FAILED",
                timestamp=datetime.now(UTC),
                symbol=symbol,
                lifecycle_id=lifecycle_id,
                exit_role=role,
                submission_state=state.value,
                failure_reason=failure_reason.value,
                order_id=order_id,
            )
        except Exception:
            # Exit behavior must never depend on observability availability.
            pass
        return PaperExitSubmissionDecision(
            state, symbol, lifecycle_id, role, order_id,
            activation_timestamp, failure_reason,
        )

    def ensure_exit(
        self, symbol: str, quantity: int, price: Decimal, reason: str,
        lifecycle_id: str | None = None, *, target_stage_only: bool = False,
        strategy_owner: str | None = None,
    ) -> PaperExitSubmissionDecision:
        normalized = symbol.strip().upper()
        reason_key = reason.strip().upper()
        protective = reason_key in {"STOP", "STOP_LOSS"}
        if protective and quantity > 0:
            performance_diagnostics.record_protection_event(
                state="PROTECTION_REQUIRED",
                symbol=normalized,
                lifecycle_id=lifecycle_id,
                authoritative_open_quantity=quantity,
                stop_price=price,
                reason=reason_key,
            )
        if not normalized or quantity <= 0:
            return self._exit_failure(
                state=PaperExitSubmissionState.UNAVAILABLE,
                symbol=normalized, lifecycle_id=lifecycle_id, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.INVALID_EXIT_REQUEST,
            )
        if not self.enabled or self.mode.strip().upper() != "PAPER":
            return self._exit_failure(
                state=PaperExitSubmissionState.UNAVAILABLE,
                symbol=normalized, lifecycle_id=lifecycle_id, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.PAPER_DISABLED,
            )
        if self.readiness is not AutonomousPaperReadiness.READY:
            return self._exit_failure(
                state=PaperExitSubmissionState.UNAVAILABLE,
                symbol=normalized, lifecycle_id=lifecycle_id, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.BRIDGE_NOT_READY,
            )
        from app.paper_trading.owned_quantity import scalper_open_quantity
        proven = scalper_open_quantity(self.order_book.history(), normalized, lifecycle_id) if self.order_book is not None else None
        available = (proven if proven is not None else
            Decimal(self.position_quantity_source(normalized)) if self.position_quantity_source is not None else None)
        if available is not None and available < Decimal(quantity):
            return self._exit_failure(
                state=PaperExitSubmissionState.UNAVAILABLE,
                symbol=normalized, lifecycle_id=lifecycle_id, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.POSITION_QUANTITY_INSUFFICIENT,
            )
        with self._lock:
            self._reconcile_terminal_entries()
            self._reconcile_terminal_exits()
            if self._active_by_symbol.get(normalized, "").startswith("recovered:") and self._authoritative_quantity(normalized) > 0:
                self._management_incomplete.add(normalized)
            active = self._active_by_symbol.get(normalized)
            management_ready = (
                self.management_readiness(normalized)
                in {
                    AutonomousManagementReadiness.READY,
                    AutonomousManagementReadiness.RECOVERED_READY,
                }
            )
            # The first protective stop may race the asynchronous capture
            # writer immediately after an entry fill.  The bridge's own
            # active, non-recovered lifecycle is sufficient authority for
            # that stop only; target actions still require persisted context.
            initial_protection_race = (
                reason_key in {"STOP", "STOP_LOSS"}
                and active is not None
                and active == lifecycle_id
                and not active.startswith("recovered:")
            )
            # A recovered authoritative position can become stuck in
            # RECONCILIATION_REQUIRED after an earlier protection attempt
            # failed transiently.  Once durable Warrior management context
            # proves the same lifecycle identity, permit only the protective
            # STOP to heal that state.  Profit targets remain fail-closed
            # until protection is actually working.
            recovered_protection_repair = False
            if (
                reason_key in {"STOP", "STOP_LOSS"}
                and active is not None
                and active == lifecycle_id
                and self._authoritative_quantity(normalized) > 0
                and self.management_context_source is not None
            ):
                try:
                    recovered_protection_repair = (
                        self.management_context_source(normalized) == active
                    )
                except Exception:
                    recovered_protection_repair = False
            # A canceled or completed target deliberately marks management
            # incomplete until its next required milestone is durable.  Permit
            # that narrowly-scoped repair when the same lifecycle is still
            # authoritative, persisted management context agrees, and a
            # durable stop already protects the entire open position.
            recovered_target_repair = False
            profit_target_roles = {
                "FIRST_TARGET", "SECOND_TARGET", "SCALP_TARGET",
                "PROFIT_HARVEST_1", "PROFIT_HARVEST_2", "PROFIT_HARVEST_3",
            }
            if (
                reason_key in profit_target_roles
                and active is not None
                and active == lifecycle_id
                and self._authoritative_quantity(normalized) > 0
                and self.management_context_source is not None
                and self.order_book is not None
            ):
                try:
                    authoritative = self._authoritative_quantity(normalized)
                    recovered_target_repair = (
                        self.management_context_source(normalized) == active
                        and any(
                            order.request.side is OrderSide.SELL
                            and order.request.order_type is OrderType.STOP
                            and order.request.strategy_lifecycle_id == active
                            and not order.is_terminal
                            and int(order.remaining_quantity) >= authoritative
                            for order in self.order_book.open_orders_for_symbol(
                                normalized
                            )
                        )
                    )
                except Exception:
                    recovered_target_repair = False
            strategy_owned = (
                bool(strategy_owner)
                and active is not None
                and active == lifecycle_id
                and self._durable_strategy_owner(active)
                == str(strategy_owner).strip().upper()
            )
            if (
                not management_ready
                and not initial_protection_race
                and not recovered_protection_repair
                and not recovered_target_repair
                and not strategy_owned
            ):
                if protective:
                    performance_diagnostics.record_protection_event(
                        state="PROTECTION_SUBMIT_FAILED",
                        symbol=normalized,
                        lifecycle_id=lifecycle_id,
                        authoritative_open_quantity=quantity,
                        protected_quantity=0,
                        stop_price=price,
                        reason="MANAGEMENT_NOT_READY",
                    )
                return self._exit_failure(
                    state=PaperExitSubmissionState.UNAVAILABLE,
                    symbol=normalized, lifecycle_id=lifecycle_id, role=reason_key,
                    failure_reason=PaperExitSubmissionFailureReason.MANAGEMENT_NOT_READY,
                )
            identity = lifecycle_id or active
            if identity is None or active != identity:
                return self._exit_failure(
                    state=PaperExitSubmissionState.UNAVAILABLE,
                    symbol=normalized, lifecycle_id=identity, role=reason_key,
                    failure_reason=PaperExitSubmissionFailureReason.LIFECYCLE_MISMATCH,
                )
            if self.order_book is not None:
                if reason_key in _IMMEDIATE_EXIT_REASONS:
                    # A full exit must not leave a residual entry able to refill
                    # the lifecycle as price falls. Cancel it while the current
                    # stop/target bracket is still intact; failed cancellation
                    # must not dismantle that protection.
                    self.cancel_working_entry_lifecycle(normalized, identity, reason_key)
                    if any(order.request.side is OrderSide.BUY
                           and order.request.strategy_lifecycle_id == identity
                           for order in self.order_book.open_orders_for_symbol(normalized)):
                        return self._exit_failure(
                            state=PaperExitSubmissionState.UNAVAILABLE,
                            symbol=normalized, lifecycle_id=identity, role=reason_key,
                            failure_reason=PaperExitSubmissionFailureReason.CANCELLATION_FAILED,
                        )
                triggered_stop = next((order for order in self.order_book.open_orders_for_symbol(normalized)
                    if order.request.strategy_lifecycle_id == identity
                    and order.request.order_type is OrderType.STOP
                    and order.request.metadata.get("stop_triggered") is True), None)
                if triggered_stop is not None:
                    # Never replace a partially executed stop with a fresh,
                    # untriggered order or a new profit target on a rebound.
                    return self._exit_failure(
                        state=PaperExitSubmissionState.WORKING,
                        symbol=normalized, lifecycle_id=identity, role=reason_key,
                        failure_reason=PaperExitSubmissionFailureReason.DUPLICATE_OR_CONFLICTING_EXIT,
                        order_id=triggered_stop.order_id,
                        activation_timestamp=triggered_stop.created_at,
                    )
            if self.order_book is not None and reason_key in profit_target_roles:
                attempts = sorted((order for order in self.order_book.history()
                    if order.symbol == normalized and order.request.side is OrderSide.SELL
                    and order.request.strategy_lifecycle_id == identity
                    and order.request.execution_reason == reason_key),
                    key=lambda order: (order.created_at, order.order_id))
                if attempts:
                    budget = int(attempts[0].quantity)
                    filled = sum(int(order.filled_quantity) for order in attempts)
                    if (
                        filled >= budget
                        and (
                            reason_key != "SCALP_TARGET"
                            or self._authoritative_quantity(normalized) <= 0
                        )
                    ):
                        return PaperExitSubmissionDecision(
                            PaperExitSubmissionState.COMPLETED, normalized,
                            identity, reason_key, attempts[-1].order_id,
                        )
                    # A canceled, unfilled target is not a completed
                    # milestone.  Incremental entry fills may have increased
                    # the authoritative allocation, so allow reconciliation
                    # to replace that stale attempt with the current desired
                    # quantity.  Once any target shares have actually filled,
                    # preserve the original milestone remainder.
                    if filled > 0 and reason_key != "SCALP_TARGET":
                        quantity = min(quantity, budget - filled)
            if self.order_book is not None:
                # A valid target/stop bracket already reserves the complete
                # authoritative position.  Recognize it before any mutating
                # reconciliation helper can collapse the target back into a
                # full-size stop.
                if protective:
                    correlated_sells = tuple(
                        order
                        for order in self.order_book.open_orders_for_symbol(normalized)
                        if order.request.side is OrderSide.SELL
                        and order.request.strategy_lifecycle_id == identity
                    )
                    target_reservation = sum(
                        int(order.remaining_quantity)
                        for order in correlated_sells
                        if order.request.order_type is not OrderType.STOP
                    )
                    correlated_stop = next((
                        order for order in correlated_sells
                        if order.request.order_type is OrderType.STOP
                    ), None)
                    authoritative_quantity = (
                        int(self._management_quantity(normalized, identity))
                        if self.position_quantity_source is not None
                        else int(self._authoritative_quantity(normalized))
                    )
                    desired_stop = max(
                        0,
                        authoritative_quantity - target_reservation,
                    )
                    if (
                        correlated_stop is not None
                        and correlated_stop.request.metadata.get(
                            "reservation_mode"
                        ) == "CONTINGENT_OCO"
                    ):
                        desired_stop = authoritative_quantity
                    if (
                        target_reservation
                        and correlated_stop is not None
                        and correlated_stop.request.stop_price is not None
                        and Decimal(price) > Decimal(correlated_stop.request.stop_price)
                    ):
                        # Amend/replace only the stop while preserving the
                        # already-working target sibling.
                        if self.protection_amender is not None:
                            correlated_target = next((
                                order for order in correlated_sells
                                if order.request.order_type is not OrderType.STOP
                            ), None)
                            amended = self.protection_amender(
                                correlated_stop.order_id, quantity, Decimal(price),
                                None if correlated_target is None else correlated_target.order_id,
                            )
                            if amended:
                                return PaperExitSubmissionDecision(
                                    PaperExitSubmissionState.WORKING,
                                    normalized, identity, reason_key,
                                    correlated_stop.order_id,
                                    correlated_stop.created_at,
                                )
                            return self._exit_failure(
                                state=PaperExitSubmissionState.UNAVAILABLE,
                                symbol=normalized, lifecycle_id=identity,
                                role=reason_key,
                                failure_reason=PaperExitSubmissionFailureReason.PROTECTION_RECONCILIATION_FAILED,
                                order_id=correlated_stop.order_id,
                                activation_timestamp=correlated_stop.created_at,
                            )
                        # No atomic amendment port: preserve the working
                        # correlated stop and target instead of canceling
                        # protection before an unconfirmed replacement.
                        self._management_incomplete.add(normalized)
                        return self._exit_failure(
                            state=PaperExitSubmissionState.WORKING,
                            symbol=normalized, lifecycle_id=identity,
                            role=reason_key,
                            failure_reason=PaperExitSubmissionFailureReason.PROTECTION_RECONCILIATION_FAILED,
                            order_id=correlated_stop.order_id,
                            activation_timestamp=correlated_stop.created_at,
                        )
                    if (
                        target_reservation
                        and correlated_stop is not None
                        and int(correlated_stop.remaining_quantity)
                        == desired_stop
                        and (
                            correlated_stop.request.stop_price is None
                            or Decimal(correlated_stop.request.stop_price)
                            >= Decimal(price)
                        )
                    ):
                        self._management_incomplete.discard(normalized)
                        performance_diagnostics.record_protection_event(
                            state="PROTECTION_ALREADY_PRESENT",
                            symbol=normalized,
                            lifecycle_id=identity,
                            authoritative_open_quantity=quantity,
                            protected_quantity=desired_stop,
                            stop_price=correlated_stop.request.stop_price,
                            order_id=correlated_stop.order_id,
                            reason="CORRELATED_TARGET_RESERVED",
                        )
                        return PaperExitSubmissionDecision(
                            PaperExitSubmissionState.WORKING, normalized,
                            identity, reason_key, correlated_stop.order_id,
                            correlated_stop.created_at,
                        )
                if not self._reconcile_correlated_exits(normalized, identity):
                    self._management_incomplete.add(normalized)
                    return self._exit_failure(
                        state=PaperExitSubmissionState.UNAVAILABLE,
                        symbol=normalized, lifecycle_id=identity, role=reason_key,
                        failure_reason=PaperExitSubmissionFailureReason.DUPLICATE_OR_CONFLICTING_EXIT,
                    )
                if not self._reconcile_protective_quantity(normalized, identity):
                    # A completed target leaves the previous contingent stop
                    # temporarily covering the pre-fill quantity until the
                    # next target is installed.  Let the correlated target
                    # transition atomically replace that sibling; rejecting
                    # here strands the lifecycle with STOP only and prevents
                    # SECOND_TARGET staging.
                    target_transition = reason_key in profit_target_roles
                    if not target_transition:
                        self._management_incomplete.add(normalized)
                        return self._exit_failure(
                            state=PaperExitSubmissionState.UNAVAILABLE,
                            symbol=normalized, lifecycle_id=identity,
                            role=reason_key,
                            failure_reason=PaperExitSubmissionFailureReason.PROTECTION_RECONCILIATION_FAILED,
                        )
                working_sells = tuple(
                    order
                    for order in self.order_book.open_orders_for_symbol(
                        normalized
                    )
                    if order.request.side is OrderSide.SELL
                    and order.request.strategy_lifecycle_id == identity
                )
                # Durable recovery is ordered by opaque order ID, not by the
                # target/stop relationship.  Once reconciliation has proved
                # the bracket valid, prefer the already-working milestone
                # over an earlier-sorting stop.  Otherwise a recovered
                # FIRST_TARGET can incorrectly replace a healthy bracket and
                # create a duplicate target.
                working_sell = next((
                    order for order in working_sells
                    if not protective
                    and order.request.execution_reason == reason_key
                ), None)
                if working_sell is None:
                    working_sell = next(iter(working_sells), None)
                if working_sell is not None:
                    protective = reason_key in {"STOP", "STOP_LOSS"}
                    if not protective and working_sell.request.order_type is OrderType.STOP:
                        return self._place_target_with_correlated_protection(
                            normalized, quantity, price, reason_key, identity,
                            working_sell, promote_stop=not target_stage_only,
                        )
                    if (
                        not protective
                        and working_sell.request.order_type is not OrderType.STOP
                        and (
                            int(working_sell.remaining_quantity) != int(quantity)
                            or (
                                reason_key in _MARKET_EXIT_REASONS
                                and working_sell.request.order_type is not OrderType.MARKET
                            )
                            or (
                                reason_key not in _MARKET_EXIT_REASONS
                                and (working_sell.request.limit_price is None
                                     or Decimal(working_sell.request.limit_price) != Decimal(price))
                            )
                        )
                    ):
                        # A target can become stale when allocation or target
                        # geometry changes.  Replace it through the same
                        # correlated bracket path; durable role/identity
                        # remains the idempotency key.
                        if not self._cancel_working_order(working_sell):
                            self._management_incomplete.add(normalized)
                            return self._exit_failure(
                                state=PaperExitSubmissionState.UNAVAILABLE,
                                symbol=normalized, lifecycle_id=identity,
                                role=reason_key,
                                failure_reason=PaperExitSubmissionFailureReason.CANCELLATION_FAILED,
                                order_id=working_sell.order_id,
                            )
                        self._exit_orders.pop((identity, reason_key), None)
                        self._exit_keys.pop((identity, reason_key), None)
                        self._reconcile_terminal_exits()
                        replacement_stop = next((
                            order for order in self.order_book.open_orders_for_symbol(normalized)
                            if order.request.side is OrderSide.SELL
                            and order.request.strategy_lifecycle_id == identity
                            and order.request.order_type is OrderType.STOP
                        ), None)
                        if replacement_stop is None:
                            return self._place_exit(
                                normalized, quantity, price, reason_key, identity,
                            )
                        return self._place_target_with_correlated_protection(
                            normalized, quantity, price, reason_key, identity,
                            replacement_stop, promote_stop=not target_stage_only,
                        )
                    if (
                        protective
                        and working_sell.request.order_type is not OrderType.STOP
                    ):
                        try:
                            cancellation = self.trading_service.cancel_order(
                                self.order_command_factory.create_cancellation_request(
                                    working_sell.order_id,
                                    working_sell.request.client_order_id,
                                    source="autonomous-paper-protective-replace",
                                )
                            )
                        except Exception:
                            cancellation = None
                        if cancellation is None or not cancellation.success:
                            self._management_incomplete.add(normalized)
                            return self._exit_failure(
                                state=PaperExitSubmissionState.UNAVAILABLE,
                                symbol=normalized, lifecycle_id=identity,
                                role=reason_key,
                                failure_reason=PaperExitSubmissionFailureReason.CANCELLATION_FAILED,
                                order_id=working_sell.order_id,
                            )
                        self._reconcile_terminal_exits()
                        return self._place_exit(
                            normalized, quantity, price, reason_key, identity,
                        )
                    if protective and working_sell.request.stop_price is not None and Decimal(price) > Decimal(working_sell.request.stop_price):
                        if self.protection_amender is not None:
                            amended = self.protection_amender(working_sell.order_id, quantity, Decimal(price))
                            if amended:
                                return PaperExitSubmissionDecision(
                                    PaperExitSubmissionState.WORKING,
                                    normalized, identity, reason_key,
                                    working_sell.order_id,
                                    working_sell.created_at,
                                )
                            return self._exit_failure(
                                state=PaperExitSubmissionState.UNAVAILABLE,
                                symbol=normalized, lifecycle_id=identity,
                                role=reason_key,
                                failure_reason=PaperExitSubmissionFailureReason.PROTECTION_RECONCILIATION_FAILED,
                                order_id=working_sell.order_id,
                                activation_timestamp=working_sell.created_at,
                            )
                        # A tighter stop is optional until it can be amended
                        # atomically. Do not cancel a working protective stop
                        # to attempt a new submission that may fail.
                        self._management_incomplete.add(normalized)
                        return self._exit_failure(
                            state=PaperExitSubmissionState.WORKING,
                            symbol=normalized, lifecycle_id=identity,
                            role=reason_key,
                            failure_reason=PaperExitSubmissionFailureReason.PROTECTION_RECONCILIATION_FAILED,
                            order_id=working_sell.order_id,
                            activation_timestamp=working_sell.created_at,
                        )
                    if protective:
                        self._management_incomplete.discard(normalized)
                        performance_diagnostics.record_protection_event(
                            state="PROTECTION_ALREADY_PRESENT",
                            symbol=normalized,
                            lifecycle_id=identity,
                            authoritative_open_quantity=quantity,
                            protected_quantity=int(working_sell.remaining_quantity),
                            stop_price=working_sell.request.stop_price,
                            order_id=working_sell.order_id,
                            reason=reason_key,
                        )
                    return PaperExitSubmissionDecision(
                        PaperExitSubmissionState.WORKING, normalized,
                        identity, reason_key, working_sell.order_id,
                        working_sell.created_at,
                    )
            key = (identity, reason_key)
            if key in self._exit_keys:
                return self._exit_failure(
                    state=PaperExitSubmissionState.UNAVAILABLE,
                    symbol=normalized, lifecycle_id=identity, role=reason_key,
                    failure_reason=PaperExitSubmissionFailureReason.DUPLICATE_OR_CONFLICTING_EXIT,
                    order_id=self._exit_orders.get(key),
                )
            result = self._place_exit(
                normalized, quantity, price, reason_key, identity,
                strategy_owner=strategy_owner,
            )
            if protective and result.protection_active:
                self._management_incomplete.discard(normalized)
            return result

    def _place_exit(
        self, normalized: str, quantity: int, price: Decimal,
        reason_key: str, identity: str, *,
        contingent_target_order_id: str | None = None,
        strategy_owner: str | None = None,
        protective_intent_preclaimed: bool = False,
    ) -> PaperExitSubmissionDecision:
        protective = reason_key in {"STOP", "STOP_LOSS"}
        immediate = reason_key in _MARKET_EXIT_REASONS
        # All STOP placement routes that carry a durable PAPER store use
        # the same one-way pre-dispatch claim. Recovery has already claimed
        # under the bridge lock; it must not attempt a second claim here.
        # Never infer definitive rejection from a failed gateway response.
        if protective and self.durable_store is not None:
            if not protective_intent_preclaimed:
                try:
                    claimed = self.durable_store.claim_protective_stop_intent(
                        lifecycle_id=identity, symbol=normalized,
                    )
                except Exception:
                    claimed = False
                if not claimed:
                    self._management_incomplete.add(normalized)
                    return self._exit_failure(
                        state=PaperExitSubmissionState.UNAVAILABLE,
                        symbol=normalized, lifecycle_id=identity,
                        role=reason_key,
                        failure_reason=(
                            PaperExitSubmissionFailureReason
                            .DUPLICATE_OR_CONFLICTING_EXIT
                        ),
                    )
        if protective:
            performance_diagnostics.record_protection_event(
                state="PROTECTION_SUBMIT_ATTEMPT",
                symbol=normalized,
                lifecycle_id=identity,
                authoritative_open_quantity=quantity,
                protected_quantity=quantity,
                stop_price=price,
                reason=reason_key,
            )
        try:
            result = self.trading_service.place_order(
                self.order_command_factory.create_placement_request(
                    OrderEntryCommand(
                        symbol=normalized, side="SELL", quantity=Decimal(quantity),
                        order_type="STOP" if protective else "MARKET" if immediate else "LIMIT",
                        limit_price=None if protective or immediate else Decimal(price),
                        stop_price=Decimal(price) if protective else None,
                        # Position management must survive DAY rollover.  Entry
                        # validity is handled separately before exposure exists.
                        time_in_force="GTC",
                        strategy_lifecycle_id=identity,
                        metadata={
                            **self._lifecycle_strategy_metadata(identity),
                            "source": "autonomous-paper",
                            "reason": reason_key,
                            "lifecycle_id": identity,
                            "strategy_owner": (
                                str(strategy_owner).strip().upper()
                                if strategy_owner else self._durable_strategy_owner(identity)
                            ),
                            **(
                                {
                                    "reservation_mode": "CONTINGENT_OCO",
                                    "correlated_target_order_id": (
                                        contingent_target_order_id
                                    ),
                                }
                                if contingent_target_order_id is not None
                                else {}
                            ),
                        },
                    )
                )
            )
        except Exception as exc:
            if protective:
                performance_diagnostics.record_protection_event(
                    state="PROTECTION_SUBMIT_FAILED",
                    symbol=normalized,
                    lifecycle_id=identity,
                    authoritative_open_quantity=quantity,
                    protected_quantity=0,
                    stop_price=price,
                    reason=type(exc).__name__,
                )
            raise
        if not result.success:
            # A gateway exception or lost provider ACK does not prove that
            # the attempted protective order was rejected or absent.
            # Do not expose uncertain placement as a confirmed rejection.
            uncertain = (
                getattr(result, "decision", None)
                is OrderPlacementDecision.GATEWAY_FAILURE
            )
            if protective:
                self._management_incomplete.add(normalized)
                performance_diagnostics.record_protection_event(
                    state="PROTECTION_SUBMIT_FAILED",
                    symbol=normalized,
                    lifecycle_id=identity,
                    authoritative_open_quantity=quantity,
                    protected_quantity=0,
                    stop_price=price,
                    reason=getattr(result, "decision", None),
                )
            return self._exit_failure(
                state=PaperExitSubmissionState.UNAVAILABLE,
                symbol=normalized, lifecycle_id=identity, role=reason_key,
                failure_reason=(
                    PaperExitSubmissionFailureReason.GATEWAY_ACK_UNCERTAIN
                    if uncertain else
                    PaperExitSubmissionFailureReason.GATEWAY_REJECTED
                ),
            )
        key = (identity, reason_key)
        self._remember(self._exit_keys, key)
        self._exit_orders[key] = result.broker_order_id
        if protective:
            performance_diagnostics.record_protection_event(
                state="PROTECTION_SUBMIT_ACCEPTED",
                symbol=normalized,
                lifecycle_id=identity,
                authoritative_open_quantity=quantity,
                protected_quantity=quantity,
                stop_price=price,
                order_id=result.broker_order_id,
                reason=reason_key,
            )
        return PaperExitSubmissionDecision(
            PaperExitSubmissionState.SUBMITTED, normalized,
            identity, reason_key, result.broker_order_id,
            self._order_created_at(result.broker_order_id),
        )

    def _durable_strategy_owner(self, lifecycle_id: str) -> str | None:
        """Resolve lifecycle ownership from canonical durable order metadata."""
        if self.order_book is None:
            return None
        owners = {
            str(order.request.metadata.get("strategy_owner", "")).strip().upper()
            for order in self.order_book.history()
            if order.request.strategy_lifecycle_id == lifecycle_id
            and order.request.metadata.get("strategy_owner")
        }
        return next(iter(owners)) if len(owners) == 1 else None

    def cancel_working_entries(self, reason: str = "SESSION_ENTRY_CUTOFF") -> tuple[str, ...]:
        """Cancel autonomous BUY orders while preserving protective SELL orders."""
        if self.order_book is None:
            return ()
        cancelled: list[str] = []
        with self._lock:
            for order in tuple(self.order_book.open_orders()):
                if order.request.side is not OrderSide.BUY:
                    continue
                if self._cancel_working_order(order):
                    cancelled.append(order.order_id)
        return tuple(cancelled)

    def cancel_working_entry_lifecycle(
        self, symbol: str, lifecycle_id: str,
        reason: str = "STRATEGY_LIFECYCLE_COMPLETE",
    ) -> tuple[str, ...]:
        """Cancel only residual BUY quantity owned by one lifecycle."""
        if self.order_book is None:
            return ()
        normalized = symbol.strip().upper()
        identity = lifecycle_id.strip()
        if not normalized or not identity:
            return ()
        cancelled: list[str] = []
        with self._lock:
            for order in tuple(
                self.order_book.open_orders_for_symbol(normalized)
            ):
                if (
                    order.request.side is not OrderSide.BUY
                    or order.request.strategy_lifecycle_id != identity
                ):
                    continue
                if self._cancel_working_order(order):
                    cancelled.append(order.order_id)
            self._reconcile_terminal_entries()
        return tuple(cancelled)

    def cancel_flat_lifecycle_orders(
        self, symbol: str, lifecycle_id: str, *, strategy_owner: str,
    ) -> tuple[str, ...]:
        """Cancel residual orders only after an owned lifecycle has closed."""
        if self.order_book is None:
            return ()
        normalized = symbol.strip().upper()
        identity = lifecycle_id.strip()
        owner = strategy_owner.strip().upper()
        if not normalized or not identity or not owner:
            return ()
        cancelled: list[str] = []
        with self._lock:
            orders = tuple(
                order for order in self.order_book.history()
                if order.symbol == normalized
                and order.request.strategy_lifecycle_id == identity
                and str(order.request.metadata.get("strategy_owner", "")).upper() == owner
            )
            net = sum((
                order.filled_quantity if order.request.side is OrderSide.BUY
                else -order.filled_quantity for order in orders
            ), Decimal("0"))
            closed = any(
                order.request.side is OrderSide.SELL and order.filled_quantity > 0
                for order in orders
            )
            if net != 0 or not closed:
                return ()
            for order in orders:
                if not order.is_terminal and self._cancel_working_order(order):
                    cancelled.append(order.order_id)
        return tuple(cancelled)

    def _order_created_at(self, order_id: str | None) -> datetime | None:
        if self.order_book is None or order_id is None:
            return None
        try:
            return self.order_book.get(order_id).created_at
        except Exception:
            return None

    def _cancel_working_order(self, order) -> bool:
        try:
            cancellation = self.trading_service.cancel_order(
                self.order_command_factory.create_cancellation_request(
                    order.order_id,
                    order.request.client_order_id,
                    source="autonomous-paper-correlated-exit",
                )
            )
        except Exception:
            return False
        return cancellation is not None and cancellation.success

    def _place_target_with_correlated_protection(
        self, normalized: str, quantity: int, price: Decimal,
        reason_key: str, identity: str, protective_order,
        *, promote_stop: bool = True,
    ) -> PaperExitSubmissionDecision:
        """Reserve a target while a non-reserving stop covers all inventory."""
        if self.position_quantity_source is None:
            return self._exit_failure(
                state=PaperExitSubmissionState.WORKING,
                symbol=normalized, lifecycle_id=identity, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.POSITION_SOURCE_UNAVAILABLE,
                order_id=protective_order.order_id,
                activation_timestamp=protective_order.created_at,
            )
        if self.correlated_bracket_stager is not None:
            # The desktop PAPER gateway owns one durable mutation that stages
            # the target and upgrades this existing STOP. No cancel-first gap.
            replacement_stop_price = Decimal(protective_order.request.stop_price)
            if reason_key == "FIRST_TARGET" and promote_stop:
                _filled, _consumed, average_entry = self._lifecycle_fill_state(
                    identity, replacement_stop_price,
                )
                if average_entry is not None:
                    replacement_stop_price = max(
                        replacement_stop_price, average_entry,
                    )
            target_request = self.order_command_factory.create_placement_request(
                OrderEntryCommand(
                    symbol=normalized, side="SELL", quantity=Decimal(quantity),
                    order_type=(
                        "MARKET" if reason_key in _MARKET_EXIT_REASONS
                        else "LIMIT"
                    ),
                    limit_price=(
                        None if reason_key in _MARKET_EXIT_REASONS
                        else Decimal(price)
                    ),
                    stop_price=None, time_in_force="GTC",
                    strategy_lifecycle_id=identity,
                    metadata={
                        **self._lifecycle_strategy_metadata(identity),
                        "source": "autonomous-paper",
                        "reason": reason_key,
                        "lifecycle_id": identity,
                        "strategy_owner": self._durable_strategy_owner(identity),
                    },
                ),
            )
            try:
                accepted = self.correlated_bracket_stager(
                    protective_order.order_id,
                    target_request,
                    replacement_stop_price,
                )
            except Exception:
                self._management_incomplete.add(normalized)
                return self._exit_failure(
                    state=PaperExitSubmissionState.UNAVAILABLE,
                    symbol=normalized, lifecycle_id=identity, role=reason_key,
                    failure_reason=PaperExitSubmissionFailureReason.CORRELATED_PROTECTION_FAILED,
                    order_id=protective_order.order_id,
                )
            if not getattr(accepted, "accepted", False):
                self._management_incomplete.add(normalized)
                return self._exit_failure(
                    state=PaperExitSubmissionState.UNAVAILABLE,
                    symbol=normalized, lifecycle_id=identity, role=reason_key,
                    failure_reason=PaperExitSubmissionFailureReason.CORRELATED_PROTECTION_FAILED,
                    order_id=protective_order.order_id,
                )
            target_id = getattr(accepted, "broker_order_id", None)
            try:
                target_order = self.order_book.get(target_id)
                still_protected = self.order_book.get(protective_order.order_id)
                verified = (
                    not target_order.is_terminal
                    and not still_protected.is_terminal
                    and still_protected.request.metadata.get("reservation_mode")
                    == "CONTINGENT_OCO"
                    and still_protected.request.metadata.get(
                        "correlated_target_order_id"
                    ) == target_id
                    and int(still_protected.remaining_quantity)
                    == int(self._management_quantity(normalized, identity))
                )
            except Exception:
                verified = False
                target_order = None
            if not verified:
                self._management_incomplete.add(normalized)
                return self._exit_failure(
                    state=PaperExitSubmissionState.UNAVAILABLE,
                    symbol=normalized, lifecycle_id=identity, role=reason_key,
                    failure_reason=PaperExitSubmissionFailureReason.CORRELATED_PROTECTION_FAILED,
                    order_id=target_id,
                )
            self._remember(self._exit_keys, (identity, reason_key))
            self._exit_orders[(identity, reason_key)] = target_id
            self._management_incomplete.discard(normalized)
            return PaperExitSubmissionDecision(
                PaperExitSubmissionState.SUBMITTED,
                normalized, identity, reason_key,
                target_id, target_order.created_at,
            )
        # Never remove a working STOP to enter the legacy cancel-first
        # replacement path when durable intent tracking is active. The
        # lifetime claim cannot safely authorize a second STOP dispatch;
        # require an atomic correlated-bracket port instead.
        if self.durable_store is not None:
            self._management_incomplete.add(normalized)
            return self._exit_failure(
                state=PaperExitSubmissionState.WORKING,
                symbol=normalized, lifecycle_id=identity, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.CORRELATED_PROTECTION_FAILED,
                order_id=protective_order.order_id,
                activation_timestamp=protective_order.created_at,
            )
        # Legacy standalone research bridges without a durable store retain
        # their previous behavior. Production must inject the atomic port.
        if not self._cancel_working_order(protective_order):
            return self._exit_failure(
                state=PaperExitSubmissionState.WORKING,
                symbol=normalized, lifecycle_id=identity, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.CANCELLATION_FAILED,
                order_id=protective_order.order_id,
                activation_timestamp=protective_order.created_at,
            )
        self._exit_orders.pop((identity, "STOP"), None)
        self._exit_keys.pop((identity, "STOP"), None)
        self._reconcile_terminal_exits()
        target = self._place_exit(normalized, quantity, price, reason_key, identity)
        replacement_stop_price = protective_order.request.stop_price
        if reason_key == "FIRST_TARGET" and promote_stop:
            # Once price has reached the first planned reward milestone, the
            # unreserved remainder must no longer retain the original-loss
            # stop.  Use authoritative fill history rather than the planned
            # trigger so limit-price improvement is respected.
            _filled, _consumed, average_entry = self._lifecycle_fill_state(
                identity, Decimal(replacement_stop_price),
            )
            if average_entry is not None:
                replacement_stop_price = max(
                    Decimal(replacement_stop_price), average_entry,
                )
        if not target.protection_active:
            # A failed target placement follows cancellation of the original
            # stop. Restore protection immediately and retain an incomplete
            # reconciliation state even if the restore succeeds: the intended
            # target/stop bracket was never installed.
            self._management_incomplete.add(normalized)
            restored = self._place_exit(
                normalized,
                int(self._management_quantity(normalized, identity)),
                replacement_stop_price,
                "STOP",
                identity,
            )
            if not restored.protection_active:
                self._management_incomplete.add(normalized)
            return target
        if reason_key in _IMMEDIATE_EXIT_REASONS:
            return target
        # The target owns the share reservation.  The correlated stop owns
        # trigger authority for every remaining share without independently
        # reserving them.  On a downside quote the gateway atomically cancels
        # the target and promotes this stop to active protection before match.
        protection = self._place_exit(
            normalized,
            int(self._management_quantity(normalized, identity)),
            replacement_stop_price,
            "STOP",
            identity,
            contingent_target_order_id=target.order_id,
        )
        if not protection.protection_active:
            self._management_incomplete.add(normalized)
            try:
                target_order = self.order_book.get(target.order_id)
            except Exception:
                target_order = None
            if target_order is not None and not target_order.is_terminal:
                self._cancel_working_order(target_order)
            self._exit_orders.pop((identity, reason_key), None)
            self._exit_keys.pop((identity, reason_key), None)
            self._reconcile_terminal_exits()
            restored = self._place_exit(
                normalized,
                int(self._management_quantity(normalized, identity)),
                replacement_stop_price,
                "STOP",
                identity,
            )
            if not restored.protection_active:
                self._management_incomplete.add(normalized)
            return self._exit_failure(
                state=PaperExitSubmissionState.UNAVAILABLE,
                symbol=normalized, lifecycle_id=identity, role=reason_key,
                failure_reason=PaperExitSubmissionFailureReason.CORRELATED_PROTECTION_FAILED,
                order_id=target.order_id,
            )
        return target

    def _reconcile_correlated_exits(self, normalized: str, identity: str) -> bool:
        """Collapse duplicate working protection before any new exit exists."""
        if self.order_book is None:
            return True
        sells = tuple(
            order for order in self.order_book.open_orders_for_symbol(normalized)
            if order.request.side is OrderSide.SELL
            and order.request.strategy_lifecycle_id == identity
        )
        stops = tuple(order for order in sells if order.request.order_type is OrderType.STOP)
        if len(stops) <= 1:
            return True
        # Keep the newest confirmed protection and retire every predecessor.
        keeper = max(stops, key=lambda order: (order.updated_at, order.order_id))
        for order in stops:
            if order.order_id == keeper.order_id:
                continue
            if not self._cancel_working_order(order):
                return False
        self._reconcile_terminal_exits()
        return all(
            self.order_book.get(order.order_id).is_terminal
            for order in stops if order.order_id != keeper.order_id
        )

    def _reconcile_protective_quantity(self, normalized: str, identity: str) -> bool:
        if self.order_book is None or self.position_quantity_source is None:
            return True
        open_orders = tuple(
            order for order in self.order_book.open_orders_for_symbol(normalized)
            if order.request.side is OrderSide.SELL
            and order.request.strategy_lifecycle_id == identity
        )
        stops = tuple(
            order for order in open_orders
            if order.request.order_type is OrderType.STOP
        )
        if len(stops) > 1:
            self._management_incomplete.add(normalized)
            return False
        stop = stops[0] if stops else None
        if stop is None:
            return True
        reserved = sum(
            (int(order.remaining_quantity) for order in open_orders
             if order.request.order_type is not OrderType.STOP),
            0,
        )
        authoritative = int(self._management_quantity(normalized, identity))
        contingent = (
            stop.request.metadata.get("reservation_mode") == "CONTINGENT_OCO"
        )
        targets = tuple(
            order for order in open_orders
            if order.request.order_type is not OrderType.STOP
        )
        if len(targets) > 1:
            self._management_incomplete.add(normalized)
            return False
        target = targets[0] if targets else None
        desired = authoritative if contingent or target is not None else max(
            0, authoritative - reserved,
        )
        target_id = None if target is None else target.order_id
        correct_mode = (
            contingent
            and target is not None
            and stop.request.metadata.get("correlated_target_order_id")
            == target_id
        ) or (not contingent and target is None) or (
            contingent and target is None and int(stop.remaining_quantity) == desired
        )
        if int(stop.remaining_quantity) == desired and correct_mode:
            return True
        if desired > 0 and self.protection_amender is not None:
            try:
                args = (stop.order_id, desired, stop.request.stop_price)
                amended = (
                    self.protection_amender(*args)
                    if target_id is None else
                    self.protection_amender(*args, target_id)
                )
            except Exception:
                amended = False
            if not amended:
                self._management_incomplete.add(normalized)
            return amended
        if target is not None:
            # Replacing a legacy reduced stop requires one durable atomic
            # amendment.  Never create a cancel gap or a double reservation
            # when that capability is unavailable.
            self._management_incomplete.add(normalized)
            return False
        if desired > 0:
            # Without an atomic quantity amendment, retain the old stop
            # and report unresolved coverage. Cancel-first replacement can
            # produce a gap after a rejected new STOP.
            self._management_incomplete.add(normalized)
            return False
        if not self._cancel_working_order(stop):
            self._management_incomplete.add(normalized)
            return False
        self._exit_orders.pop((identity, "STOP"), None)
        self._exit_keys.pop((identity, "STOP"), None)
        self._reconcile_terminal_exits()
        return True

    def _reconcile_terminal_exits(self) -> None:
        if self.order_book is None:
            return
        for (identity, reason), order_id in tuple(self._exit_orders.items()):
            try:
                order = self.order_book.get(order_id)
            except Exception:
                continue
            if not order.is_terminal:
                continue
            symbol = next(
                (symbol for symbol, value in self._active_by_symbol.items() if value == identity),
                None,
            )
            if symbol is not None and self._authoritative_quantity(symbol) <= 0:
                # A partially-filled entry may retain residual BUY quantity
                # when its filled lot exits. Flatness completes that lifecycle:
                # cancel the residual before releasing ownership so it cannot
                # reopen the completed trade without a new generation.
                for entry in tuple(
                    self.order_book.open_orders_for_symbol(symbol)
                ):
                    if (
                        entry.request.side is OrderSide.BUY
                        and entry.request.strategy_lifecycle_id == identity
                        and not entry.is_terminal
                    ):
                        self._cancel_working_order(entry)
                lifecycle_still_working = any(
                    candidate.request.strategy_lifecycle_id == identity
                    and not candidate.is_terminal
                    for candidate in self.order_book.open_orders_for_symbol(symbol)
                )
                if not lifecycle_still_working:
                    self._active_by_symbol.pop(symbol, None)
                    self._management_incomplete.discard(symbol)
                    self._recovered_symbols.discard(symbol)
            elif self._authoritative_quantity(symbol) > 0:
                # Any terminal exit that leaves quantity open is incomplete,
                # including a partial terminal fill. Retain position ownership
                # and release only this attempt so management can retry the
                # authoritative remainder deterministically.
                self._exit_orders.pop((identity, reason), None)
                self._exit_keys.pop((identity, reason), None)

    def has_execution_ownership(self, symbol: str) -> bool:
        normalized = symbol.strip().upper()
        with self._lock:
            self._reconcile_terminal_entries()
            self._reconcile_terminal_exits()
            return normalized in self._active_by_symbol

    def latest_exit_fill_role(
        self, symbol: str, lifecycle_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Return the role of the most recently updated filled SELL order.

        This is intentionally derived from the durable order identity, not
        mutable management context such as ``exit_reason``.  It is used only
        for attribution when the authoritative position projection reports a
        reduction.
        """
        if self.order_book is None:
            return None, None
        normalized = symbol.strip().upper()
        identity = None if lifecycle_id is None else str(lifecycle_id).strip()
        try:
            candidates = [
                order for order in self.order_book.history()
                if order.symbol == normalized
                and order.request.side is OrderSide.SELL
                and order.filled_quantity > 0
                and (identity is None or order.request.strategy_lifecycle_id == identity)
            ]
            if not candidates:
                return None, None
            latest = max(candidates, key=lambda item: (item.updated_at, item.order_id))
            role = latest.request.execution_reason
            if role in {"STOP", "STOP_LOSS"}:
                role = "PROTECTIVE_STOP"
            elif role == "RUNNER_TARGET":
                role = "RUNNER_EXIT"
            return role, latest.order_id
        except Exception:
            return None, None

    def has_working_entry(self, symbol: str, lifecycle_id: str) -> bool:
        """Return whether a specific lifecycle still has a working entry."""
        normalized = symbol.strip().upper()
        identity = str(lifecycle_id).strip()
        with self._lock:
            self._reconcile_terminal_entries()
            order_id = self._entry_orders.get(identity)
            if order_id is None:
                return False
            try:
                order = self.order_book.get(order_id) if self.order_book is not None else None
            except Exception:
                return False
            return bool(
                order is not None
                and order.symbol == normalized
                and not order.is_terminal
                and order.remaining_quantity > 0
            )

    def _reconcile_terminal_entries(self) -> None:
        if self.order_book is None:
            return
        for identity, order_id in tuple(self._entry_orders.items()):
            try:
                order = self.order_book.get(order_id)
            except Exception:
                continue
            if (
                not order.is_terminal
                or order.filled_quantity > 0
                or self._authoritative_quantity(order.symbol) > 0
            ):
                continue
            if self._active_by_symbol.get(order.symbol) == identity:
                self._active_by_symbol.pop(order.symbol, None)
                self._management_incomplete.discard(order.symbol)
                self._recovered_symbols.discard(order.symbol)
            self._entry_orders.pop(identity, None)

    def _identity_seen(self, identity: str) -> bool:
        return identity in self._seen_entries

    def _durable_lifecycle_seen(self, identity: str) -> bool:
        """Consult the authoritative in-memory projection at authorization.

        ``PaperOrderBook`` is restored from the durable PAPER store at startup.
        This boundary check protects an exact replay after bounded hot-cache
        eviction without adding a database read to market-event processing.
        """
        if self.order_book is None:
            return False
        return any(
            item.request.side is OrderSide.BUY
            and item.request.strategy_lifecycle_id == identity
            for item in self.order_book.history()
        )

    def _management_quantity(self, symbol, identity):
        from app.paper_trading.owned_quantity import scalper_open_quantity
        proven=scalper_open_quantity(self.order_book.history(),symbol,identity) if self.order_book is not None else None
        if proven is not None:return proven
        return Decimal(self.position_quantity_source(symbol))

    def _authoritative_quantity(self, symbol: str) -> Decimal:
        quantity = Decimal("0")
        if self.order_book is None:
            return quantity
        for order in self.order_book.history():
            if order.symbol != symbol:
                continue
            if order.request.side is OrderSide.BUY:
                quantity += order.filled_quantity
            else:
                quantity -= order.filled_quantity
        return max(quantity, Decimal("0"))

    @staticmethod
    def _remember(store: OrderedDict, key: object) -> None:
        store[key] = None
        store.move_to_end(key)
        while len(store) > _RECENT_LIFECYCLE_LIMIT:
            store.popitem(last=False)

    def _authorized(self, symbol: str) -> bool:
        return bool(self.enabled and self.mode.strip().upper() == "PAPER" and symbol)


__all__ = [
    "AutonomousPaperExecutionBridge", "AutonomousManagementReadiness",
    "AutonomousPaperReadiness", "PaperEntryAuthorizationDecision",
    "PaperEntryAuthorizationReason", "PaperEntryAuthorizationResult",
    "PaperEntryPreparation", "PaperEntryGateDecision", "lifecycle_identity", "opportunity_identity",
    "PaperEntryReplacementDecision", "PaperEntryReplacementState",
    "PaperExitSubmissionDecision", "PaperExitSubmissionFailureReason",
    "PaperExitSubmissionState",
]
