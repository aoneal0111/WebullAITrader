from __future__ import annotations
from app.asset_modules.paper_profiles import GROK_CONTROL_PROFILES

import logging
from types import SimpleNamespace
from time import monotonic
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.configuration import load_configuration
from app.operations_core import ApplicationStateStore, OperationsBus
from app.order_cancellation import OrderCancellationRuntime
from app.order_placement import OrderPlacementRuntime
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.execution_engine import PaperExecutionEngine
from app.services import OrderCommandFactory, RuntimeService, TradingService
from app.operations.runtime import PaperRuntimeEvent
from app.webull.client_factories import (
    market_data_configuration,
    trading_configuration,
)
from app.webull.request_audit import RequestIsolationGuard
from app.webull.market_data_session import utc_now
from app.strategies.warrior_momentum.desktop_sidecar import (
    CompositeMarketEventObserver, WarriorDesktopSidecar,
    strategy_configuration_fingerprint,
)
from app.strategies.warrior_momentum.autonomous_paper import AutonomousPaperExecutionBridge
from app.strategies.warrior_momentum.quick_scalper import (
    QuickScalperConfig, SymbolOwnershipRegistry,
)
from app.strategies.warrior_momentum.quick_scalper_runtime import (
    QuickScalperPaperRuntimeAdapter,
)
from app.strategies.warrior_momentum.forward_runtime import management_context_available
from app.trade_intelligence.taxonomy_paper_bridge import TaxonomyPaperExecutionBridge
from app.trade_intelligence.decision_intelligence import HistoricalDecisionIntelligence
from app.trade_intelligence.decision_intelligence.service import configured_historical_decision_intelligence
from app.trade_intelligence.decision_intelligence.entry_timing import (
    EntryIntelligenceConfig, HistoricalPaperEntryTimingPolicy, PAPER_ONLY,
)
from app.memory_observability import MemoryObservability
from app.performance_diagnostics import performance_diagnostics
from app.diagnostics.paper_validation_capture import (
    PaperValidationCapture,
    composition_snapshot,
)
from app.daily_review import DailyReviewExporter
from app.crypto_research import (
    CryptoCatalystAcquisitionRuntime,
    CryptoIntelligenceResearchRuntime,
    CryptoResearchRuntime,
)
from .desktop_optional_research import create_optional_research_runtimes
from .desktop_observability import RuntimeDriverMetricsSource, create_desktop_memory_observability
from .desktop_market_services import create_desktop_market_services
from .desktop_trading_state import DesktopTradingStateSources
from .desktop_intelligence import create_desktop_intelligence_composition
from .desktop_projections import create_desktop_projection_composition
from .desktop_finalization import finalize_desktop_runtime
from .desktop_research_observers import (
    create_adaptive_entry_research_observer,
    create_entry_opportunity_value_observer,
)

from .desktop_runtime import create_desktop_runtime_service
from .desktop_runtime_config import DesktopRuntimeConfiguration
from .runtime_projection_pipeline import (
    RuntimeProjectionPipeline,
    create_runtime_projection_pipeline,
)
from app.paper_trading.command_composition import (
    PAPER_ACCOUNT_ID,
    PaperTradingCommandComposition,
    create_paper_trading_command_composition,
)
from app.paper_gateway.durable_store import NO_ACTIVE_PAPER_CAMPAIGN_ID
from app.portfolio_intelligence import PortfolioIntelligenceService, PortfolioRiskLimits, load_portfolio_intelligence_configuration
from app.symbol_intelligence.composition import SymbolIntelligenceComposition, create_symbol_intelligence_composition
from app.composition.sec_shadow_runtime import (
    SecShadowRuntimeComposition,
    create_sec_shadow_runtime,
)
from .desktop_symbol_intelligence import (
    create_desktop_symbol_intelligence_bundle,
    start_desktop_symbol_intelligence,
)


def _composition_startup_phase(started: float, phase: str) -> None:
    """Record payload-free startup checkpoints, never changing control flow."""
    try:
        logging.getLogger("atlas.startup").info(
            "ATLAS_COMPOSITION_PHASE phase=%s elapsed_ms=%d",
            phase, max(0, round((monotonic() - started) * 1000)),
        )
    except Exception:
        pass


def _configured_management_context_source(
    storage_path, configuration_fingerprint: str,
):
    """Bind management recovery to the active runtime configured policy."""
    def source(symbol: str) -> str | None:
        return management_context_available(
            storage_path,
            symbol,
            configuration_fingerprint=configuration_fingerprint,
            allow_compatible_generation=True,
        )

    return source


@dataclass(slots=True)
class DesktopComposition:
    bus: OperationsBus
    state_store: ApplicationStateStore
    runtime_service: RuntimeService
    trading_service: TradingService | None = None
    order_command_factory: OrderCommandFactory | None = None
    paper_order_book: PaperOrderBook | None = None
    paper_execution_engine: PaperExecutionEngine | None = None
    paper_trading_commands: PaperTradingCommandComposition | None = None
    runtime_projections: RuntimeProjectionPipeline | None = None
    chart_market_data_service: ChartMarketDataService | None = None
    chart_default_symbol: str | None = None
    warrior_forward_sidecar: WarriorDesktopSidecar | None = None
    autonomous_paper_bridge: AutonomousPaperExecutionBridge | None = None
    paper_controller_service: object | None = None
    grok_suite: object | None = None
    quick_scalper_runtime: QuickScalperPaperRuntimeAdapter | None = None
    paper_entry_intelligence: HistoricalPaperEntryTimingPolicy | None = None
    trade_intelligence_observer: TradeIntelligenceRuntimeObserver | None = None
    entry_opportunity_value_observer: EntryOpportunityValueRuntimeObserver | None = None
    adaptive_entry_research_observer: AdaptiveWorkingEntryObserver | None = None
    crypto_research_runtime: CryptoResearchRuntime | None = None
    optional_research: object | None = None
    crypto_intelligence_runtime: CryptoIntelligenceResearchRuntime | None = None
    crypto_catalyst_acquisition_runtime: CryptoCatalystAcquisitionRuntime | None = None
    memory_observability: MemoryObservability | None = None
    symbol_intelligence: SymbolIntelligenceComposition | None = None
    sec_shadow_runtime: SecShadowRuntimeComposition | None = None
    symbol_intelligence_activation_state: str = "DISABLED"
    daily_review_exporter: DailyReviewExporter | None = None
    paper_validation_capture: PaperValidationCapture | None = None
    learning_collector: object | None = None
    daily_research: object | None = None
    equity_paper_experiment: object | None = None

    def close(self, *, timeout_seconds: float = 5.0) -> bool:
        from .desktop_lifecycle import close_desktop_composition

        return close_desktop_composition(
            self,
            timeout_seconds=timeout_seconds,
        )

def create_desktop_composition(
    driver_factory: Callable[[], object] | None = None,
    *,
    configuration: DesktopRuntimeConfiguration = DesktopRuntimeConfiguration(),
    placement_runtime: OrderPlacementRuntime | None = None,
    cancellation_runtime: OrderCancellationRuntime | None = None,
    order_command_factory: OrderCommandFactory | None = None,
    paper_order_book: PaperOrderBook | None = None,
    paper_persistence_path: str | Path | None = None,
    paper_clock: Callable[[], datetime] | None = None,
    startup_inspection_only: bool = False,
    startup_recovery_probe_only: bool = False,
    operational_launcher: bool = False,
    catalyst_providers: Sequence[object] = (),
    shadow_runtime_factory: Callable[..., SecShadowRuntimeComposition] = create_sec_shadow_runtime,
    observer_context_tap: object | None = None,
) -> DesktopComposition:
    """Construct the desktop application dependency graph."""

    # PR163: the configured operator launcher is never a recovery authority.
    # Reject before allocating a bus, loading configuration, opening a
    # simulator store, constructing broker drivers, or mutating orders.
    # Simulator tests use the explicit non-operational composition path.
    if operational_launcher:
        raise RuntimeError(
            "OPERATIONAL_ATLAS_START_NOT_AUTHORIZED: "
            "simulator recovery disposition and mutation lease unverified"
        )

    _startup_started = monotonic()
    performance_diagnostics.start_run()
    bus = OperationsBus()
    state_store = ApplicationStateStore(bus)
    _composition_startup_phase(_startup_started, "state_store_created")

    if (placement_runtime is None) != (cancellation_runtime is None):
        raise ValueError(
            "placement_runtime and cancellation_runtime must be provided together"
        )

    operational_configuration = load_configuration()
    if startup_recovery_probe_only and startup_inspection_only:
        raise ValueError("ONLY_ONE_STARTUP_PROBE_ALLOWED")
    if startup_recovery_probe_only:
        from .paper_recovery_probe import probe_disposable_paper_recovery
        # Exercise restored synthetic orders through the actual desktop
        # entrypoint, but never reach broker construction or normal recovery.
        probe_disposable_paper_recovery(
            paper_persistence_path,
            runtime_mode=configuration.runtime_mode.value,
            environment=operational_configuration.environment.value,
            live_trading_enabled=operational_configuration.live_trading_enabled,
            warrior_enabled=operational_configuration.warrior_forward_paper_enabled,
            scalper_enabled=operational_configuration.quick_scalper_enabled,
            driver_factory=driver_factory,
            placement_runtime=placement_runtime,
            cancellation_runtime=cancellation_runtime,
            order_book=paper_order_book,
        )
        raise AssertionError("RECOVERY_PROBE_MUST_NOT_RETURN_TO_OPERATIONAL_STARTUP")
    if startup_inspection_only:
        from .paper_startup_inspection import inspect_disposable_paper_startup
        # Aborts *before* building the desktop broker driver, PAPER recovery,
        # working-BUY quarantine, protection reconciliation or workers.
        inspect_disposable_paper_startup(
            paper_persistence_path,
            runtime_mode=configuration.runtime_mode.value,
            environment=operational_configuration.environment.value,
            live_trading_enabled=operational_configuration.live_trading_enabled,
            warrior_enabled=operational_configuration.warrior_forward_paper_enabled,
            scalper_enabled=operational_configuration.quick_scalper_enabled,
            driver_factory=driver_factory,
            placement_runtime=placement_runtime,
            cancellation_runtime=cancellation_runtime,
            order_book=paper_order_book,
        )
        raise AssertionError("INSPECTION_MUST_NOT_RETURN_TO_OPERATIONAL_STARTUP")
    from .grok_research_boundary import (
        require_native_trading_with_research_only_grok,
        legacy_grok_execution_trial_requested,
        configured_equity_experiment_path,
    )
    # Reject legacy model-directed entries before constructing any provider,
    # account controller or background order-review worker.
    require_native_trading_with_research_only_grok(operational_configuration)
    if legacy_grok_execution_trial_requested():
        raise ValueError(
            "GROK_EXECUTION_TRIAL_RETIRED: Grok is post-trade research only"
        )
    # Inspect the experiment manifest before constructing its mutable
    # attempt ledger or starting a journal/provider worker. Legacy Grok
    # execution profiles must be rejected without touching their database.
    from app.equity_overhaul.paper_experiment import load as load_equity_experiment_manifest
    experiment_path = configured_equity_experiment_path()
    if experiment_path:
        _, experiment_spec = load_equity_experiment_manifest(
            experiment_path, allow_expired=True,
        )
        require_native_trading_with_research_only_grok(
            operational_configuration, SimpleNamespace(spec=experiment_spec),
        )
    from app.asset_modules.daily_research import configured_research
    daily_research = configured_research(operational_configuration, configuration.runtime_mode, observer_context_tap)
    if daily_research is not None:
        observer_context_tap = daily_research.tap
    if observer_context_tap is not None:
        from app.asset_modules.grok_observer_runtime_tap import RuntimeContextTap
        if (not isinstance(observer_context_tap,RuntimeContextTap)
                or configuration.runtime_mode.value!='PAPER'
                or operational_configuration.environment.value!='PAPER'
                or operational_configuration.live_trading_enabled
                or (operational_configuration.grok_paper_entries_enabled
                    and (daily_research is None or daily_research.grok_execution is None))):
            raise ValueError('Passive context capture requires explicit injection and safe PAPER flags')
    from app.composition.learning_collection import create_learning_collector
    learning_collector = create_learning_collector(operational_configuration,
        configuration.runtime_mode, paper_persistence_path=paper_persistence_path)
    # Grok has no PAPER execution suite in the post-trade research architecture.
    grok_suite = None
    intelligence_composition = create_desktop_intelligence_composition(
        operational_configuration=operational_configuration,
    )
    _composition_startup_phase(_startup_started, "intelligence_composition_created")
    warrior_observability = intelligence_composition.warrior_observability
    warrior_strategy_config = intelligence_composition.warrior_strategy_config
    from app.equity_overhaul.paper_experiment import configured as configured_equity_experiment
    equity_experiment = configured_equity_experiment(operational_configuration, configuration.runtime_mode.value)
    require_native_trading_with_research_only_grok(operational_configuration, equity_experiment)
    if equity_experiment is not None:
        if daily_research is None:raise ValueError('EXPERIMENT_RECORDING_NOT_AVAILABLE')
        def capture_ready():
            status=daily_research.journal.status()
            return status['writer_alive'] and status['evidence_complete'] and not status['closed']
        equity_experiment.capture_ready=capture_ready
        if not (equity_experiment.account_sizing or equity_experiment.controlled_native_sizing):
            warrior_strategy_config = replace(warrior_strategy_config, risk=replace(warrior_strategy_config.risk,
                configured_per_trade_risk=min(warrior_strategy_config.risk.configured_per_trade_risk, Decimal('1')),
                maximum_quantity=min(warrior_strategy_config.risk.maximum_quantity, 10),
                maximum_position_dollars=min(warrior_strategy_config.risk.maximum_position_dollars, Decimal('100'))))
        warrior_strategy_config = equity_experiment.warrior_config(warrior_strategy_config)
    warrior_configuration_fingerprint = strategy_configuration_fingerprint(
        warrior_strategy_config
    )
    if equity_experiment is not None and equity_experiment.spec.get('profile') in GROK_CONTROL_PROFILES:
        from hashlib import sha256
        warrior_configuration_fingerprint=sha256((equity_experiment.spec['profile']+'|'+warrior_configuration_fingerprint).encode()).hexdigest()
    warrior_management_context_source = _configured_management_context_source(
        operational_configuration.warrior_forward_capture_path,
        warrior_configuration_fingerprint,
    )
    trade_intelligence_observer = (
        intelligence_composition.trade_intelligence_observer
    )

    chart_market_configuration = market_data_configuration(
        operational_configuration
    )
    chart_request_guard = RequestIsolationGuard(
        trading_configuration(operational_configuration),
        chart_market_configuration,
    )
    # Subscriptions and execution permissions are not chart selections. Atlas
    # candidates and explicit operator interaction own chart focus.
    chart_default_symbol = None

    projection_composition = create_desktop_projection_composition(
        bus=bus,
        state_store=state_store,
        operational_configuration=operational_configuration,
    )
    _composition_startup_phase(_startup_started, "projection_composition_created")
    runtime_projections = projection_composition.runtime_projections
    trading_state_sources = projection_composition.trading_state_sources
    paper_campaign_holder = projection_composition.paper_campaign_holder
    trade_intelligence_observer.bind_authoritative_focus_sources(
        position_source=lambda: runtime_projections.position_projection.snapshot,
        order_source=lambda: runtime_projections.order_projection.snapshot,
    )
    market_services = create_desktop_market_services(
        chart_market_configuration=chart_market_configuration,
        chart_request_guard=chart_request_guard,
        runtime_projections=runtime_projections,
    )
    _composition_startup_phase(_startup_started, "market_services_created")
    shared_rest_market_data = market_services.shared_rest_market_data
    chart_market_data_service = market_services.chart_market_data_service
    execution_quote_source = market_services.execution_quote_source
    warrior_execution_quote_source = execution_quote_source


    paper_trading_commands = None
    decision_intelligence_observer = None
    paper_environment = operational_configuration.environment.value == "PAPER"
    paper_entry_intelligence = HistoricalPaperEntryTimingPolicy(
        config=EntryIntelligenceConfig(
            enabled=(
                paper_environment
                and operational_configuration.historical_entry_experiment_enabled
            ),
            mode=operational_configuration.historical_entry_experiment_mode,
            environment=PAPER_ONLY,
            trading_environment=operational_configuration.environment.value,
            live_trading_enabled=operational_configuration.live_trading_enabled,
            warrior_forward_paper_enabled=operational_configuration.warrior_forward_paper_enabled,
            paper_symbol_authorization_mode=operational_configuration.paper_symbol_authorization_mode.value,
            journal_path=(
                str(operational_configuration.historical_entry_experiment_path)
                if paper_environment else None
            ),
        )
    )
    market_event_observer = None
    warrior_forward_sidecar = None
    if placement_runtime is None:
        from app.asset_modules.native_fill_funnel import NativeFillFunnel
        native_fill_funnel = NativeFillFunnel(
            lambda order_id: paper_order_book.get(order_id),
            performance_diagnostics.record_entry_funnel,
            started_at=(paper_clock or utc_now)(),
            evidence_sink=daily_research.journal.submit if daily_research is not None else None,
        )
        def paper_runtime_event_sink(event: PaperRuntimeEvent) -> None:
            native_fill_funnel.observe(event)
            if daily_research is not None:
                daily_research.journal.observe_paper_event(event)
            runtime_projections.sink(event)
            symbol = event.symbol
            if symbol is None:
                return
            order_id = None if event.order is None else event.order.order_id
            lifecycle_id = None
            if order_id is not None and paper_order_book is not None:
                try:
                    lifecycle_id = paper_order_book.get(order_id).request.strategy_lifecycle_id
                except Exception:
                    lifecycle_id = None
            fill = event.fill
            if decision_intelligence_observer is not None:
                decision_intelligence_observer.observe_paper_event(event)
            paper_entry_intelligence.observe_paper_event(event)
            if warrior_forward_sidecar is not None:
                warrior_forward_sidecar.observe_paper_event(event)
            trade_intelligence_observer.observe_paper_fact(
                observation_id=f"{event.source}:{event.sequence}:{event.event_type}",
                observed_at=event.timestamp, event_type=event.event_type,
                symbol=symbol, order_id=order_id,
                fill_id=None if fill is None else fill.request_id,
                side=(
                    event.order.side if event.order is not None
                    else None if fill is None else fill.side
                ),
                price=None if fill is None else fill.fill_price,
                quantity=(
                    Decimal(event.order.quantity) if event.order is not None
                    else None if fill is None else fill.quantity
                ),
                strategy_lifecycle_id=lifecycle_id,
            )
        from app.paper_trading.entry_exposure import PaperEntryExposureLimits
        entry_exposure_limits = None
        if (equity_experiment is not None and not equity_experiment.account_sizing
                and not equity_experiment.continuous):
            entry_exposure_limits = PaperEntryExposureLimits.from_bounded_experiment(
                equity_experiment.spec["limits"], operational_configuration.max_open_positions,
                controlled_native_sizing=equity_experiment.controlled_native_sizing,
            )
        _composition_startup_phase(_startup_started, "paper_gateway_create_started")
        paper_trading_commands = create_paper_trading_command_composition(
            order_book=paper_order_book,
            event_sink=paper_runtime_event_sink,
            persistence_path=paper_persistence_path,
            position_average_cost_source=trading_state_sources.position_average_cost,
            position_quantity_source=trading_state_sources.position_quantity,
            clock=paper_clock,
            entry_exposure_limits=entry_exposure_limits,
        )
        _composition_startup_phase(_startup_started, "paper_gateway_created")
        if paper_trading_commands.durable_store is not None:
            # Keep durable cross-campaign history in SQLite.  The hot projection
            # restores only the active campaign so GUI refreshes never rebuild
            # the entire historical order book.
            runtime_projections.order_projection.reconcile_authoritative_orders(
                paper_trading_commands.durable_store.orders()
            )
        _composition_startup_phase(_startup_started, "paper_order_projection_restored")
        paper_campaign_holder["id"] = paper_trading_commands.paper_campaign_id
        paper_campaign_holder["capital"] = (
            paper_trading_commands.durable_store.active_campaign_capital()
            if paper_trading_commands.durable_store is not None else None
        )
        runtime_projections.paper_account_projection.refresh()
        placement_runtime = paper_trading_commands.placement_runtime
        cancellation_runtime = paper_trading_commands.cancellation_runtime
        order_command_factory = (
            order_command_factory
            or paper_trading_commands.order_command_factory
        )
        paper_order_book = paper_trading_commands.order_book
        market_event_observer = (
            paper_trading_commands.gateway.process_market_event
        )


    # A single desktop dispatch boundary covers Warrior, Scalper, controller,
    # prepared AI dispatch and add-ons even when optional controller flags vary.
    from app.equity_overhaul.admission import engine_owner, production_policy, QualifiedEquityTradingService
    equity_qualification = equity_experiment if equity_experiment is not None else production_policy()
    qualified_equity_service = None
    if paper_trading_commands is not None:
        qualified_equity_service = QualifiedEquityTradingService(
            paper_trading_commands.trading_service, equity_qualification,
            entry_exposure_check=(paper_trading_commands.gateway.precheck_entry_exposure
                                  if entry_exposure_limits is not None else None))
        paper_trading_commands = replace(paper_trading_commands, trading_service=qualified_equity_service)

    entry_quantity_cap = (
        paper_trading_commands.gateway.entry_quantity_cap
        if paper_trading_commands is not None
        and paper_trading_commands.gateway.entry_exposure_limits is not None
        and paper_trading_commands.gateway.entry_exposure_limits.displayed_depth_participation_fraction is not None
        else None
    )
    autonomous_paper_bridge = None
    paper_controller_service = None
    quick_scalper_runtime = None
    shared_strategy_ownership = SymbolOwnershipRegistry()
    paper_strategy_enabled = (
        operational_configuration.warrior_forward_paper_enabled
        or operational_configuration.quick_scalper_enabled
    )
    if paper_trading_commands is not None:
        autonomous_paper_bridge = AutonomousPaperExecutionBridge(
            paper_trading_commands.trading_service,
            paper_trading_commands.order_command_factory,
            mode=configuration.runtime_mode.value,
            enabled=paper_strategy_enabled,
            order_book=paper_trading_commands.order_book,
            durable_store=paper_trading_commands.durable_store,
            protection_amender=paper_trading_commands.gateway.amend_protective_stop,
            correlated_bracket_stager=paper_trading_commands.gateway.stage_correlated_target_with_stop,
            position_quantity_source=trading_state_sources.position_quantity,
            management_context_source=warrior_management_context_source,
            entry_qualification=lambda signal: equity_qualification.permits(
                {**autonomous_paper_bridge._strategy_metadata(signal),
                 'strategy_owner': engine_owner(signal)}),
        )
        # Restore the read model from the authoritative PAPER order book before
        # any management/protection callbacks can observe a live quote.  The
        # bridge is deliberately held in reconciliation until this seed is
        # complete.
        _composition_startup_phase(_startup_started, "position_reconciliation_started")
        restored_paper_orders = paper_trading_commands.order_book.history()
        _composition_startup_phase(_startup_started, "paper_order_history_loaded")
        runtime_projections.position_projection.reconcile_from_paper_orders(
            restored_paper_orders,
        )
        runtime_projections.paper_account_projection.reconcile_from_paper_orders(
            restored_paper_orders,
        )
        autonomous_paper_bridge.begin_reconciliation()
        autonomous_paper_bridge.reconcile()
        _composition_startup_phase(_startup_started, "position_reconciliation_completed")
        _composition_startup_phase(_startup_started, "working_buy_quarantine_started")
        quarantine_ok = qualified_equity_service.quarantine_working_buys(
            paper_trading_commands.order_book, paper_trading_commands.order_command_factory)
        _composition_startup_phase(_startup_started, "working_buy_quarantine_completed")
        # This is the last startup gate before potentially order-mutating
        # STOP recovery. Failed/uncertain BUY quarantine forbids that dispatch.
        from .paper_startup_quarantine_gate import (
            reconcile_protection_after_confirmed_quarantine,
        )
        reconcile_protection_after_confirmed_quarantine(
            quarantine_ok=quarantine_ok,
            close_commands=paper_trading_commands.close,
            reconcile_protection=autonomous_paper_bridge.reconcile_protection,
        )
        _composition_startup_phase(_startup_started, "protection_reconciliation_completed")
        scalper_execution_quote_source=execution_quote_source
        if equity_experiment is not None and equity_experiment.spec.get('scalper_clock_policy'):
            from app.strategies.warrior_momentum.paper_stream_quote import PaperStreamQuoteSource, WarriorPaperStreamQuoteSource
            scalper_execution_quote_source=PaperStreamQuoteSource(execution_quote_source,clock=paper_clock or utc_now)
            warrior_execution_quote_source = WarriorPaperStreamQuoteSource(execution_quote_source,clock=paper_clock or utc_now)
            original_market_observer=market_event_observer
            def observe_paper_market(event):
                scalper_execution_quote_source.observe_market_event(event)
                warrior_execution_quote_source.observe_market_event(event)
                return original_market_observer(event)
            market_event_observer=observe_paper_market
        if operational_configuration.paper_controller_enabled:
            if not paper_environment or operational_configuration.live_trading_enabled:
                raise ValueError("The entry controller is PAPER-only with live trading disabled")
            from .paper_controller import attach_paper_controller
            paper_controller_service = attach_paper_controller(
                paper_trading_commands, autonomous_paper_bridge,
                account_source=trading_state_sources.warrior_account_context,
                quote_source=warrior_execution_quote_source,
                risk_config=warrior_strategy_config.risk,
                native_scalper_quote_age_seconds=(5 if equity_experiment is not None and equity_experiment.spec.get('profile') in GROK_CONTROL_PROFILES else 2),
                clock=paper_clock,
                native_scalper_future_tolerance_seconds=(.25 if equity_experiment is not None and equity_experiment.spec.get('scalper_clock_policy') else 0),
                scalper_quote_source=scalper_execution_quote_source,
            )
            paper_trading_commands = replace(paper_trading_commands, trading_service=paper_controller_service)
        scalper_config = QuickScalperConfig(enabled=operational_configuration.quick_scalper_enabled)
        if equity_experiment is not None:
            scalper_config = equity_experiment.scalper_config(scalper_config)
        quick_scalper_runtime = QuickScalperPaperRuntimeAdapter(
            observer_context_tap=observer_context_tap,
            config=scalper_config,
            bridge=autonomous_paper_bridge,
            order_book=paper_trading_commands.order_book,
            account_context_source=trading_state_sources.warrior_account_context,
            position_quantity_source=trading_state_sources.position_quantity,
            execution_quote_source=scalper_execution_quote_source,
            risk_config=warrior_strategy_config.risk,
            entry_quantity_cap=entry_quantity_cap,
            live_trading_enabled=operational_configuration.live_trading_enabled,
            environment=operational_configuration.environment.value,
            ownership=shared_strategy_ownership,
            event_sink=lambda event, payload: warrior_observability.emit_warrior(
                event=event, **payload,
            ),
            clock=paper_clock or utc_now,
        )
        from dataclasses import asdict
        from hashlib import sha256
        from app.asset_modules.equity_policy_attribution import EquityPolicyAttribution
        from app.strategies.warrior_momentum.forward_models import canonical_json
        scalper_configuration = sha256(canonical_json({
            "scalper": asdict(quick_scalper_runtime.config),
            "shared_warrior_configuration": warrior_configuration_fingerprint,
        }).encode()).hexdigest()
        attribution = EquityPolicyAttribution({
            "WARRIOR_MOMENTUM_V1": warrior_configuration_fingerprint,
            "QUICK_SCALPER": scalper_configuration,
        })
        if equity_experiment is not None:
            equity_experiment.bind(attribution)
            def trial_attribution(signal):
                return {**attribution(signal,native_only=equity_experiment.cent_early and not equity_experiment.warrior_library_enabled),
                        'strategy_trial_id': equity_experiment.spec['trial_id']}
            autonomous_paper_bridge.strategy_provenance_source = trial_attribution
        else:
            autonomous_paper_bridge.strategy_provenance_source = attribution

    _composition_startup_phase(_startup_started, "paper_strategy_wiring_completed")
    entry_opportunity_value_observer = create_entry_opportunity_value_observer(
        operational_configuration=operational_configuration,
        trade_intelligence_observer=trade_intelligence_observer,
        paper_order_book=paper_order_book,
    )


    taxonomy_execution_bridge = None
    if operational_configuration.environment.value == "PAPER":
        decision_intelligence_observer = configured_historical_decision_intelligence()
        _composition_startup_phase(_startup_started, "taxonomy_recovery_started")
        taxonomy_execution_bridge = TaxonomyPaperExecutionBridge(
            recovery=decision_intelligence_observer.taxonomy_recovery
        )
        _composition_startup_phase(_startup_started, "taxonomy_recovery_completed")
    _composition_startup_phase(_startup_started, "warrior_sidecar_construction_started")
    warrior_forward_sidecar = WarriorDesktopSidecar(
        enabled=paper_strategy_enabled,
        storage_path=operational_configuration.warrior_forward_capture_path,
        environment=operational_configuration.environment.value,
        strategy_config=warrior_strategy_config,
        configuration_fingerprint=warrior_configuration_fingerprint,
        account_context_source=trading_state_sources.warrior_account_context,
        paper_entry_submitter=(None if autonomous_paper_bridge is None else autonomous_paper_bridge.submit_entry_decision),
        paper_order_source=(None if paper_trading_commands is None else paper_trading_commands.order_book.get),
        paper_acknowledgement_adopter=(None if autonomous_paper_bridge is None else autonomous_paper_bridge.adopt_entry_acknowledgement),
        paper_entry_replacer=(None if autonomous_paper_bridge is None else autonomous_paper_bridge.consider_entry_replacement),
        paper_entry_rearmer=(None if autonomous_paper_bridge is None else autonomous_paper_bridge.submit_rearmed_entry),
        paper_exit_submitter=(None if autonomous_paper_bridge is None else autonomous_paper_bridge.ensure_exit),
        paper_entry_canceller=(None if autonomous_paper_bridge is None else autonomous_paper_bridge.cancel_working_entries),
        paper_position_quantity_source=(None if paper_trading_commands is None else trading_state_sources.position_quantity),
        paper_execution_ownership_source=(
            None if autonomous_paper_bridge is None
            else autonomous_paper_bridge.has_execution_ownership
        ),
        paper_exit_fill_source=(
            None if autonomous_paper_bridge is None
            else autonomous_paper_bridge.latest_exit_fill_role
        ),
        paper_working_entry_source=(
            None if autonomous_paper_bridge is None
            else autonomous_paper_bridge.has_working_entry
        ),
        execution_quote_source=warrior_execution_quote_source,
        entry_quantity_cap=entry_quantity_cap,
        order_flow_client=shared_rest_market_data,
        research_observer=trade_intelligence_observer,
        entry_value_observer=entry_opportunity_value_observer,
        paper_campaign_id=(
            None if paper_trading_commands is None
            else paper_trading_commands.paper_campaign_id
            or NO_ACTIVE_PAPER_CAMPAIGN_ID
        ),
        taxonomy_execution_bridge=taxonomy_execution_bridge,
        decision_intelligence_observer=decision_intelligence_observer,
        paper_entry_intelligence=paper_entry_intelligence,
        quick_scalper_observer=quick_scalper_runtime,
        observer_context_tap=observer_context_tap,
        strategy_ownership=shared_strategy_ownership,
        async_observation_records=True,
        async_decision_intelligence=True,
        observability=warrior_observability,
    )
    _composition_startup_phase(_startup_started, "warrior_sidecar_constructed")
    # No Grok native-review producer, director or provider can attach to an
    # execution bridge. Post-session research consumes immutable exports only.
    _composition_startup_phase(_startup_started, "native_only_execution_bound")
    if paper_trading_commands is not None:
        _composition_startup_phase(_startup_started, "warrior_lifecycle_restore_started")
        warrior_forward_sidecar.restore_execution_lifecycles(
            paper_trading_commands.order_book.history()
        )
        _composition_startup_phase(_startup_started, "warrior_lifecycle_restore_completed")

    adaptive_entry_research_observer = create_adaptive_entry_research_observer(
        operational_configuration=operational_configuration,
        paper_order_book=paper_order_book,
        position_source=trading_state_sources.adaptive_position,
        warrior_forward_sidecar=warrior_forward_sidecar,
    )

    optional_research = create_optional_research_runtimes(
        operational_configuration=operational_configuration,
        chart_market_configuration=chart_market_configuration,
        chart_request_guard=chart_request_guard,
        catalyst_providers=catalyst_providers,
    )
    crypto_research_runtime = optional_research.crypto_research_runtime
    crypto_catalyst_acquisition_runtime = (
        optional_research.crypto_catalyst_acquisition_runtime
    )
    crypto_intelligence_runtime = optional_research.crypto_intelligence_runtime
    _composition_startup_phase(_startup_started, "optional_research_created")

    runtime_driver_metrics = RuntimeDriverMetricsSource()

    memory_observability = create_desktop_memory_observability(
        operational_configuration=operational_configuration,
        warrior_forward_sidecar=warrior_forward_sidecar,
        runtime_driver_metrics=runtime_driver_metrics,
        trade_intelligence_observer=trade_intelligence_observer,
        adaptive_entry_research_observer=adaptive_entry_research_observer,
        crypto_research_runtime=crypto_research_runtime,
        paper_order_book=paper_order_book,
        runtime_projections=runtime_projections,
        state_store=state_store,
        bus=bus,
        observability_factory=MemoryObservability,
    )

    _composition_startup_phase(_startup_started, "memory_observability_created")
    if warrior_forward_sidecar.enabled or trade_intelligence_observer.enabled:
        market_event_observer = CompositeMarketEventObserver(
            market_event_observer, warrior_forward_sidecar,
            trade_intelligence_observer, adaptive_entry_research_observer,
            async_projections=True,
            async_warrior_observation=True,
        )

    if daily_research is not None:
        from app.asset_modules.daily_research_journal import RecordingMarketObserver
        market_event_observer = RecordingMarketObserver(
            market_event_observer, daily_research.journal,
        )

    # Markets are activated explicitly from the desktop market controls.

    # D2B1 consumes the existing D1 predicate.  Repository opening is local;
    # all network-capable construction remains behind lease authorization.
    symbol_intelligence_bundle = create_desktop_symbol_intelligence_bundle(
        operational_configuration=operational_configuration,
        shadow_runtime_factory=shadow_runtime_factory,
        symbol_intelligence_factory=create_symbol_intelligence_composition,
    )
    _composition_startup_phase(_startup_started, "symbol_intelligence_bundle_created")
    symbol_intelligence = symbol_intelligence_bundle.symbol_intelligence
    symbol_intelligence_activation_state = (
        symbol_intelligence_bundle.activation_state
    )
    sec_shadow_runtime = symbol_intelligence_bundle.sec_shadow_runtime

    runtime_service, trading_service = finalize_desktop_runtime(
        runtime_service_factory=create_desktop_runtime_service,
        bus=bus,
        driver_factory=driver_factory,
        runtime_mode=configuration.runtime_mode,
        event_sink=runtime_projections.sink,
        market_event_observer=market_event_observer,
        sec_shadow_runtime=sec_shadow_runtime,
        placement_runtime=placement_runtime,
        cancellation_runtime=cancellation_runtime,
        runtime_driver_metrics=runtime_driver_metrics,
        symbol_intelligence=symbol_intelligence,
        memory_observability=memory_observability,
    )
    _composition_startup_phase(_startup_started, "desktop_runtime_finalized")
    if paper_trading_commands is not None:
        trading_service = paper_trading_commands.trading_service
    elif configuration.runtime_mode.value == "PAPER":
        trading_service = QualifiedEquityTradingService(trading_service, equity_qualification)

    result = DesktopComposition(
        learning_collector=learning_collector,
        bus=bus,
        state_store=state_store,
        runtime_service=runtime_service,
        trading_service=trading_service,
        order_command_factory=order_command_factory,
        paper_order_book=paper_order_book,
        paper_execution_engine=(
            None
            if paper_trading_commands is None
            else paper_trading_commands.execution_engine
        ),
        paper_trading_commands=paper_trading_commands,
        daily_research=daily_research,
        equity_paper_experiment=equity_experiment,
        runtime_projections=runtime_projections,
        chart_market_data_service=chart_market_data_service,
        chart_default_symbol=chart_default_symbol,
        warrior_forward_sidecar=warrior_forward_sidecar,
        autonomous_paper_bridge=autonomous_paper_bridge,
        paper_controller_service=paper_controller_service,
        grok_suite=grok_suite,
        quick_scalper_runtime=quick_scalper_runtime,
        paper_entry_intelligence=paper_entry_intelligence,
        trade_intelligence_observer=trade_intelligence_observer,
        entry_opportunity_value_observer=entry_opportunity_value_observer,
        adaptive_entry_research_observer=adaptive_entry_research_observer,
        crypto_research_runtime=crypto_research_runtime,
        crypto_intelligence_runtime=crypto_intelligence_runtime,
        optional_research=optional_research,
        crypto_catalyst_acquisition_runtime=crypto_catalyst_acquisition_runtime,
        memory_observability=memory_observability,
        symbol_intelligence=symbol_intelligence,
        sec_shadow_runtime=sec_shadow_runtime,
        daily_review_exporter=DailyReviewExporter(
            operational_configuration.execution_database_path.parent
            / "daily_reviews",
            retention_days=14,
            clock=paper_clock or utc_now,
            catalyst_watch_path=(
                operational_configuration.execution_database_path.with_name(
                    "catalyst_watch_seeds.json"
                )
            ),
        ),
    )
    if daily_research is not None:
        daily_research.bind_baseline(result)
    result.symbol_intelligence_activation_state = (
        start_desktop_symbol_intelligence(symbol_intelligence_bundle)
    )
    result.symbol_intelligence = symbol_intelligence_bundle.symbol_intelligence
    capture = PaperValidationCapture.from_environment(
        lambda: composition_snapshot(result)
    )
    result.paper_validation_capture = capture
    capture.start()
    return result
__all__ = [
    "DesktopComposition",
    "create_desktop_composition",
]
