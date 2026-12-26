"""Configuration-aware broker composition for the desktop runtime."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import logging

from app.broker_plugins import BrokerRuntime, create_broker_runtime
from app.catalysts import (
    CatalystAggregator,
    build_catalyst_providers,
)
from app.catalysts.sec_shadow_parity import SecCatalystShadowEvaluator
from app.catalysts.discovery import (
    CatalystDiscoveryRuntime,
    CatalystDiscoveryService,
)
from app.composition.desktop_infrastructure import (
    create_desktop_scanner_infrastructure,
)
from app.configuration import OperationalConfiguration, TradingEnvironment, load_configuration
from app.dynamic_momentum_discovery import (
    DynamicMomentumDiscoveryRuntime,
    ProductionUniverseComparisonTracker,
    UniverseAdmissionObserverFanout,
    WebullBroadDiscoveryProvider,
)
from app.momentum_radar import MomentumRadar, RadarConfig
from app.momentum_scanner import (
    ChartPremarketHistorySource,
    CurrentPremarketVolumeAccumulator,
    PremarketProfilePrioritySnapshot,
    PremarketProfileRuntime,
    PremarketProfileWorker,
    PremarketRvolShadow,
    PremarketVolumeProfilePipeline,
)
from app.live_execution.account_polling import (
    BrokerAccountSnapshot,
    poll_broker_account,
)
from app.live_execution.broker_factory import (
    build_webull_broker,
    build_webull_market_data_stream,
)
from app.market.nasdaq_halts import (
    NasdaqHaltFeedStatus,
    NasdaqTradeHaltSource,
)
from app.operations.runtime import RuntimeEventSink
from app.paper_trade_experiment import (
    PaperTradeExperimentJournal,
    PaperTradeExperimentWorker,
)
from app.reference_data import ReferenceDataCache, ReferenceDataService
from app.scanner_adapter import (
    MarketEventScannerAdapter,
    ScannerReferenceData,
    ScannerReferenceStore,
)
from app.scanner_universe_observability import ScannerUniverseAdmissionObserver
from app.services.chart_market_data import ChartMarketDataService
from app.services.runtime_drivers.broker import (
    Clock,
    DesktopBrokerRuntimeDriver,
    utc_now,
)
from app.universe import (
    SecurityType, UniverseFilterConfig, UniverseService,
)
from app.webull.sdk_market_data import (
    LazyOfficialDataClient,
    WebullScannerReferenceProvider,
    WebullScannerUniverseProvider,
)
from app.webull.client_factories import (
    MarketDataClientFactory,
    market_data_cache_scope,
    market_data_configuration,
)
from app.webull.market_data_probe import MarketDataCapabilityProbe
from app.webull.startup_validation import RuntimeStartupValidator
from app.webull.client_factories import trading_configuration
from app.webull.request_audit import AuditedMarketDataClient, RequestIsolationGuard
from app.webull.market_data_session import current_market_data_session


ConfigurationLoader = Callable[[], OperationalConfiguration]
BrokerRuntimeFactory = Callable[..., BrokerRuntime]


_SCANNER_LOGGER = logging.getLogger("atlas.scanner")


class _LazyResearchScreener:
    """Use the existing official data client without owning another client."""

    def __init__(self, data_client: LazyOfficialDataClient) -> None:
        self._data_client = data_client

    def get_gainers_losers(self, *args, **kwargs):
        return self._data_client.get().screener.get_gainers_losers(*args, **kwargs)

    def get_most_active(self, *args, **kwargs):
        return self._data_client.get().screener.get_most_active(*args, **kwargs)


class _ResearchFanoutDecisionSink:
    """Publish authoritative decisions to research without sharing lifecycle ownership."""

    def __init__(self, primary: object | None, research: Callable[[object], object]) -> None:
        self.primary = primary
        self.research = research

    def __call__(self, decision: object) -> None:
        if callable(self.primary):
            self.primary(decision)
        try:
            self.research(decision)
        except Exception:
            pass

    def reset_symbol(self, symbol: str) -> None:
        primary_reset = getattr(self.primary, "reset_symbol", None)
        if callable(primary_reset):
            primary_reset(symbol)
        research_owner = getattr(self.research, "__self__", None)
        research_reset = getattr(research_owner, "reset_symbol", None)
        if callable(research_reset):
            research_reset(symbol)

    def close(self) -> None:
        primary_close = getattr(self.primary, "close", None)
        if callable(primary_close):
            primary_close()


def _build_desktop_webull_broker(configuration: OperationalConfiguration):
    # Desktop PAPER orders are handled by the Atlas simulator. The actual
    # Webull account driver is observation-only; it is not a recovery issuer.
    # Enforce the transport AND SDK POST firewall on the default real driver.
    if configuration.environment is TradingEnvironment.PAPER:
        return build_webull_broker(configuration, pr163_read_only_recovery=True)
    return build_webull_broker(configuration)


def create_configured_desktop_broker_driver(
    *,
    event_sink: RuntimeEventSink,
    account_snapshot_sink: Callable[[BrokerAccountSnapshot], None],
    configuration_loader: ConfigurationLoader = load_configuration,
    broker_runtime_factory: BrokerRuntimeFactory = create_broker_runtime,
    webull_broker_factory: Callable[[object], object] = _build_desktop_webull_broker,
    webull_market_data_factory: Callable[
        [object], object
    ] = build_webull_market_data_stream,
    account_poller: Callable[..., BrokerAccountSnapshot] = poll_broker_account,
    market_event_observer: Callable[[object], object] | None = None,
    clock: Clock = utc_now,
    source: str = "desktop-broker-runtime",
    sec_shadow_evaluator: SecCatalystShadowEvaluator | None = None,
) -> DesktopBrokerRuntimeDriver:
    """Load configuration and resolve its broker through the plugin registry."""

    if not callable(configuration_loader):
        raise TypeError("configuration_loader must be callable")
    if not callable(broker_runtime_factory):
        raise TypeError("broker_runtime_factory must be callable")
    if not callable(webull_broker_factory):
        raise TypeError("webull_broker_factory must be callable")
    if not callable(webull_market_data_factory):
        raise TypeError("webull_market_data_factory must be callable")
    if not callable(account_snapshot_sink):
        raise TypeError("account_snapshot_sink must be callable")
    if not callable(account_poller):
        raise TypeError("account_poller must be callable")
    if (
        market_event_observer is not None
        and not callable(market_event_observer)
    ):
        raise TypeError(
            "market_event_observer must be callable or None"
        )

    configuration = configuration_loader()
    if not isinstance(configuration, OperationalConfiguration):
        raise TypeError(
            "configuration_loader must return OperationalConfiguration"
        )

    runtime_market_data_factory = webull_market_data_factory
    if webull_market_data_factory is build_webull_market_data_stream:
        runtime_market_data_factory = lambda value: build_webull_market_data_stream(
            value, clock=clock
        )
    broker_runtime = broker_runtime_factory(
        provider=configuration.broker_provider,
        configuration=configuration,
        webull_broker_factory=webull_broker_factory,
        webull_market_data_factory=runtime_market_data_factory,
    )

    market_data_configuration_value = market_data_configuration(configuration)
    request_guard = RequestIsolationGuard(
        trading_configuration(configuration), market_data_configuration_value
    )
    data_client = LazyOfficialDataClient(
        lambda: AuditedMarketDataClient(
            MarketDataClientFactory(market_data_configuration_value).create(),
            request_guard,
            market_data_configuration_value,
        )
    )
    warrior_history_service = ChartMarketDataService(
        data_client,
        bar_count=120,
    )

    scanner_coordinator = None
    dynamic_momentum_runtime = None
    premarket_profile_runtime = None
    if broker_runtime.market_data is not None:
        universe_admission_observer = ScannerUniverseAdmissionObserver(
            enabled=configuration.scanner_universe_observability_enabled,
            path=configuration.scanner_universe_observability_path,
            capacity=configuration.scanner_universe_observability_queue_capacity,
            clock=clock,
        )
        dynamic_environment = trading_configuration(configuration).environment.value
        dynamic_enabled = (
            configuration.dynamic_momentum_discovery_enabled
            and not configuration.live_trading_enabled
            and dynamic_environment in {"PAPER", "TEST", "SANDBOX"}
        )
        if dynamic_enabled:
            research_data_client = LazyOfficialDataClient(
                lambda: AuditedMarketDataClient(
                    MarketDataClientFactory(
                        market_data_configuration_value
                    ).create(timeout_seconds=10.0),
                    request_guard,
                    market_data_configuration_value,
                )
            )
            production_comparison = ProductionUniverseComparisonTracker(
                maximum_symbols=1000,
            )
            universe_admission_observer = UniverseAdmissionObserverFanout(
                universe_admission_observer,
                production_comparison,
            )
            dynamic_momentum_runtime = DynamicMomentumDiscoveryRuntime(
                WebullBroadDiscoveryProvider(
                    _LazyResearchScreener(research_data_client),
                    page_size=50,
                    maximum_breadth=100,
                ),
                enabled=True,
                path=configuration.dynamic_momentum_discovery_path,
                comparison_source=production_comparison.stages_for,
                comparison_memory_source=(
                    production_comparison.estimated_retained_bytes
                ),
                comparison_retained_source=production_comparison.retained_symbols,
                breadth=configuration.dynamic_momentum_discovery_breadth,
                refresh_seconds=(
                    configuration.dynamic_momentum_discovery_refresh_seconds
                ),
                queue_capacity=(
                    configuration.dynamic_momentum_discovery_queue_capacity
                ),
                maximum_retained_symbols=1000,
                clock=clock,
                session_source=lambda observed_at: current_market_data_session(
                    lambda: observed_at
                ).value,
            )
        experiment_decision_sink = None
        experiment_execution_environment = trading_configuration(
            configuration
        ).environment.value
        if (
            experiment_execution_environment in {"PAPER", "TEST"}
            and not configuration.live_trading_enabled
        ):
            experiment_path = configuration.execution_database_path.with_name(
                "paper_trade_experiment.sqlite3"
            )
            experiment_decision_sink = PaperTradeExperimentWorker(
                experiment_path,
                execution_environment=experiment_execution_environment,
                journal_factory=PaperTradeExperimentJournal,
            )
        research_decision_sink = getattr(
            market_event_observer, "observe_scanner_decision", None,
        )
        scanner_decision_sink = experiment_decision_sink
        if callable(research_decision_sink):
            scanner_decision_sink = _ResearchFanoutDecisionSink(
                experiment_decision_sink, research_decision_sink,
            )
        universe_provider = WebullScannerUniverseProvider(
            data_client,
            clock=clock,
            radar=MomentumRadar(RadarConfig(minimum_promotion_change_percent=Decimal("10"))),
            # Discovery breadth is expanded independently from the existing
            # bounded real-time promotion/subscription budget.
            maximum_breadth=250,
            legacy_source_limit=50,
            accelerator_capacity=10,
            production_symbol_capacity=100,
            sources=(
                "SESSION_GAINERS", "RELATIVE_VOLUME_10D",
                "VOLUME_LEADERS", "TURNOVER_LEADERS",
            ),
            retention_seconds=300,
            mover_retention_seconds=3600,
            admission_observer=universe_admission_observer,
        )
        catalyst_providers = build_catalyst_providers(
            data_client, configuration,
            sec_shadow_evaluator=sec_shadow_evaluator,
        )
        discovery_story_sources = tuple(
            provider
            for provider in catalyst_providers
            if callable(getattr(provider, "recent_stories", None))
        )
        discovery_symbol_directory = next(
            (
                provider
                for provider in catalyst_providers
                if callable(getattr(provider, "listed_symbols", None))
            ),
            None,
        )
        catalyst_discovery_runtime = (
            CatalystDiscoveryRuntime(
                CatalystDiscoveryService(
                    discovery_story_sources,
                    discovery_symbol_directory.listed_symbols,
                    path=configuration.execution_database_path.with_name(
                        "catalyst_watch_seeds.json"
                    ),
                    maximum_seeds=25,
                    clock=clock,
                )
            )
            if discovery_story_sources and discovery_symbol_directory is not None
            else None
        )
        reference_provider = WebullScannerReferenceProvider(
            data_client,
            universe_provider,
            clock=clock,
            environment=market_data_configuration_value.environment.value,
            identity_scope=market_data_cache_scope(
                market_data_configuration_value
            )[1],
            catalyst_aggregator=CatalystAggregator(
                catalyst_providers,
                clock=clock,
            ),
        )
        reference_store = ScannerReferenceStore()
        nasdaq_halt_source = (
            NasdaqTradeHaltSource()
            if configuration.nasdaq_trade_halts_enabled
            else None
        )

        def store_reference(record) -> None:
            halt_snapshot = (
                None
                if nasdaq_halt_source is None
                else nasdaq_halt_source.snapshot()
            )
            halt_record = (
                halt_snapshot.active_for_symbol(record.symbol)
                if (
                    halt_snapshot is not None
                    and halt_snapshot.status is NasdaqHaltFeedStatus.AVAILABLE
                )
                else None
            )
            regulatory_halted = halt_record is not None
            reference_store.put(
                ScannerReferenceData(
                    symbol=record.symbol,
                    previous_close=record.previous_close,
                    average_30_day_volume=record.average_30_day_volume,
                    float_shares=record.float_shares,
                    float_provenance=record.float_provenance,
                    catalyst=record.catalyst,
                    catalyst_headline=record.catalyst_headline,
                    catalyst_status=record.catalyst_status,
                    tradable=(record.tradable and not regulatory_halted),
                    updated_at=record.as_of,
                    current_volume=record.current_volume,
                    extended_volume=record.extended_volume,
                    overnight_volume=record.overnight_volume,
                    catalyst_source=record.catalyst_source,
                    catalyst_published_at=record.catalyst_published_at,
                    catalyst_source_url=record.catalyst_source_url,
                    corroborating_sources=record.corroborating_sources,
                    catalyst_evidence_count=record.catalyst_evidence_count,
                    catalyst_event_count=record.catalyst_event_count,
                    regulatory_halted=regulatory_halted,
                )
            )

            needs_history = getattr(
                market_event_observer,
                "needs_historical_preload",
                None,
            )
            preload_history = getattr(
                market_event_observer,
                "preload_historical_bars",
                None,
            )

            if (
                callable(needs_history)
                and callable(preload_history)
                and needs_history(record.symbol)
            ):
                bars = warrior_history_service.load_historical_bars(
                    record.symbol,
                    "1M",
                )
                preload_history(record.symbol, bars)

        scanner_adapter = MarketEventScannerAdapter(
            reference_store,
            price_observer=(
                None if experiment_decision_sink is None else
                experiment_decision_sink.observe_price
            ),
        )
        scanner_infrastructure = create_desktop_scanner_infrastructure(
            market_data_client=broker_runtime.market_data,
            universe_service=UniverseService(
                universe_provider,
                config=(
                    UniverseFilterConfig(
                        stock_minimum_price=Decimal('1.00'),
                        stock_maximum_price=None,
                        stock_security_types=(
                            SecurityType.COMMON_STOCK,
                            SecurityType.ETF,
                        ),
                    )
                    if configuration.quick_scalper_enabled else None
                ),
                ordering_source=universe_provider,
                admission_observer=universe_admission_observer,
            ),
            reference_data_service=ReferenceDataService(
                reference_provider,
                cache=ReferenceDataCache(
                    scope=market_data_cache_scope(
                        market_data_configuration_value
                    )
                ),
            ),
            scanner_adapter=scanner_adapter,
            reference_sink=store_reference,
            clock=clock,
            # Bound one production drain so ranking snapshots and lifecycle
            # telemetry are published promptly on an active multi-symbol feed.
            maximum_events_per_cycle=100,
            scanner_decision_sink=(
                scanner_decision_sink
            ),
            scanner_universe_admission_observer=universe_admission_observer,
        )
        scanner_coordinator = scanner_infrastructure.coordinator
        binder = getattr(market_event_observer, "bind_scanner_adapter", None)
        if callable(binder):
            binder(scanner_adapter)
        decision_binder = getattr(
            market_event_observer, "bind_scanner_decision_source", None,
        )
        if callable(decision_binder):
            decision_binder(
                scanner_infrastructure.pipeline.latest_decision,
                lambda symbol: any(
                    item.symbol == symbol.strip().upper()
                    for item in scanner_infrastructure.pipeline.ranked()
                ),
            )
        retained = getattr(
            market_event_observer,
            "retained_symbols_nonblocking",
            None,
        )
        if not callable(retained):
            retained = getattr(market_event_observer, "retained_symbols", None)
        if callable(retained):
            scanner_coordinator.set_retained_channels_source(retained)
        if catalyst_discovery_runtime is not None:
            accelerator_setter = getattr(
                scanner_coordinator,
                "set_accelerator_channels_source",
                None,
            )
            if callable(accelerator_setter):
                accelerator_setter(
                    lambda: universe_provider.eligible_mover_symbols(
                        catalyst_discovery_runtime.symbols_nonblocking()
                    )
                )
                catalyst_discovery_runtime.set_refresh_callback(
                    scanner_coordinator.refresh_accelerator_channels
                )

        profile_shadow = PremarketRvolShadow(
            telemetry_sink=lambda payload: _SCANNER_LOGGER.info(
                "event=rvol_shadow symbol=%s legacy=%s normalized=%s status=%s samples=%s legacy_pass=%s shadow_pass=%s",
                payload.get("rvol_shadow.symbol"),
                payload.get("rvol_shadow.legacy_value"),
                payload.get("rvol_shadow.normalized_value"),
                payload.get("rvol_shadow.profile_status"),
                payload.get("rvol_shadow.sample_count"),
                payload.get("rvol_shadow.legacy_pass"),
                payload.get("rvol_shadow.shadow_pass"),
            ),
        )
        profile_numerator = CurrentPremarketVolumeAccumulator(maximum_symbols=256)
        profile_worker = PremarketProfileWorker(
            ChartPremarketHistorySource(ChartMarketDataService(
                data_client,
                bar_count=120,
            ), clock=clock, telemetry_sink=lambda payload: _SCANNER_LOGGER.info(
                "event=%s symbol=%s requested=%s succeeded=%s failed=%s chunks=%s bars=%s sessions=%s extended_hours=%s ready=%s status=%s capability_provider=%s capability_reason=%s probes=%s capability_latched=%s requests_suppressed=%s profiles_unavailable=%s",
                payload.get("event"),
                payload.get("symbol"),
                payload.get("profile_history.requested"),
                payload.get("profile_history.succeeded"),
                payload.get("profile_history.failed"),
                payload.get("profile_history.chunk_count"),
                payload.get("profile_history.bar_count"),
                payload.get("profile_history.session_count"),
                payload.get("profile_history.extended_hours_detected"),
                payload.get("profile_history.profile_ready"),
                payload.get("profile_history.status"),
                payload.get("profile_history_capability.provider"),
                payload.get("profile_history_capability.reason"),
                payload.get("capability_probe_attempts"),
                payload.get("capability_unavailable_latched"),
                payload.get("requests_suppressed_due_to_capability"),
                payload.get("profiles_unavailable"),
            )),
            profile_shadow,
            profile_numerator,
            capacity=32,
            clock=clock,
        )
        profile_pipeline = PremarketVolumeProfilePipeline(
            profile_worker, profile_shadow, profile_numerator,
        )

        def profile_priorities() -> PremarketProfilePrioritySnapshot:
            lanes = scanner_infrastructure.engine.subscription_priority_lanes
            retained_values = () if not callable(retained) else tuple(retained())
            discovered_accelerators = (
                ()
                if catalyst_discovery_runtime is None
                else tuple(catalyst_discovery_runtime.symbols_nonblocking())
            )
            return PremarketProfilePrioritySnapshot(
                retained=retained_values,
                legacy_primary=lanes.legacy_primary,
                accelerator=tuple(dict.fromkeys((
                    *lanes.accelerator, *discovered_accelerators,
                ))),
            )

        premarket_profile_runtime = PremarketProfileRuntime(
            profile_pipeline, profile_priorities, clock=clock,
        )
        profile_binder = getattr(
            market_event_observer, "bind_premarket_volume_profile", None,
        )
        if callable(profile_binder):
            profile_binder(profile_pipeline)

    # Capability probing must not mutate the scanner's live subscription
    # session. Use an independent stream for startup capability checks.
    market_data_probe_stream = runtime_market_data_factory(
        configuration
    )
    market_data_probe = MarketDataCapabilityProbe(
        market_data_configuration_value,
        data_client,
        market_data_probe_stream,
        clock=clock,
    )
    startup_validator = RuntimeStartupValidator(
        broker_runtime.execution,
        trading_configuration(configuration),
        market_data_probe,
        paper_observation_only=(
            configuration.environment is TradingEnvironment.PAPER
            and webull_broker_factory is _build_desktop_webull_broker
        ),
    )

    return DesktopBrokerRuntimeDriver(
        configuration=configuration,
        broker_runtime=broker_runtime,
        event_sink=event_sink,
        account_snapshot_sink=account_snapshot_sink,
        account_poller=account_poller,
        market_event_observer=market_event_observer,
        scanner_coordinator=scanner_coordinator,
        dynamic_momentum_discovery_runtime=dynamic_momentum_runtime,
        background_research_runtime=premarket_profile_runtime,
        market_data_probe=market_data_probe,
        startup_validator=startup_validator,
        clock=clock,
        source=source,
    )


__all__ = [
    "DesktopBrokerRuntimeDriver",
    "create_configured_desktop_broker_driver",
]
