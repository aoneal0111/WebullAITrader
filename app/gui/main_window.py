from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
import logging
from time import monotonic

from PySide6.QtCore import QByteArray, QSettings, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QGuiApplication, QResizeEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QMenu,
    QStackedWidget,
    QStatusBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.gui.design.theme import application_stylesheet
from app.gui.pages.dashboard import DashboardPage
from app.gui.pages.crypto_research import CryptoResearchPage
from app.gui.pages.orders import OrdersPage
from app.gui.pages.placeholder import PlaceholderPage
from app.gui.pages.asset_workspace import AssetWorkspace
from app.gui.pages.replay import ReplayPage
from app.gui.presenters import (
    DashboardPresenter,
    ChartPresenter,
    DecisionsPresenter,
    HealthPresenter,
    OrdersPresenter,
    PortfolioPresenter,
    PositionsPresenter,
    PresentationCoordinator,
    ReplayPresenter,
    RuntimeControlsPresenter,
    RuntimeErrorPresenter,
    RuntimeStatusPresenter,
    TimelinePresenter,
    WatchlistPresenter,
)
from app.gui.replay_state_bridge import QtReplayStateBridge
from app.gui.shell.sidebar import Sidebar
from app.gui.state_bridge import QtStateBridge
from app.gui.view_adapters import RenderAdapter
from app.gui.widgets.activity_panel import ActivityPanel
from app.gui.widgets.decisions_panel import DecisionsPanel
from app.gui.widgets.global_status_bar import GlobalStatusBar
from app.gui.widgets.positions_panel import PositionsPanel
from app.gui.widgets.watchlist_panel import WatchlistPanel
from app.operations_core import (
    ApplicationState,
    ApplicationStateStore,
    OperationsBus,
)
from app.performance_diagnostics import ShutdownOrigin, ShutdownReason
from app.replay_workspace import ReplayWorkspace
from app.services import OrderCommandFactory, RuntimeService, TradingService
from app.services.chart_market_data import ChartMarketDataService
from app.gui.formatters.warrior_paper import format_warrior_paper
from app.assets import AssetType
from app.gui.widgets.asset_navigation import AssetNavigation
from app.asset_modules.engine_catalog import EngineId
from app.gui.pages.strategy_orders import StrategyOrdersPage


class MainWindow(QMainWindow):
    _PRIMARY_LAYOUT_VERSION = 5
    _SCANNER_HEADER_LAYOUT_VERSION = 2

    def __init__(
        self,
        bus: OperationsBus,
        state_store: ApplicationStateStore,
        runtime_service: RuntimeService,
        trading_service: TradingService | None = None,
        order_command_factory: OrderCommandFactory | None = None,
        replay_workspace: ReplayWorkspace | None = None,
        chart_market_data_service: ChartMarketDataService | None = None,
        chart_default_symbol: str | None = None,
        warrior_forward_sidecar=None,
        settings: QSettings | None = None,
        asset_modules=None,
        equity_paper_experiment=None,
        crypto_monitor_reader=None,
        crypto_worker_controls: bool = True,
    ) -> None:
        super().__init__()
        _construction_started = monotonic()
        self._asset_modules = asset_modules
        self._equity_paper_experiment = equity_paper_experiment
        self._crypto_monitor_reader = crypto_monitor_reader
        self._crypto_worker_controls = crypto_worker_controls
        self._selected_asset = AssetType.EQUITY
        self._bus = bus
        self._state_store = state_store
        self._runtime_service = runtime_service
        self._trading_service = trading_service
        self._order_command_factory = order_command_factory
        self._replay_workspace = replay_workspace
        self._replay_state_bridge: QtReplayStateBridge | None = None
        self._chart_market_data_service = chart_market_data_service
        self._chart_default_symbol = chart_default_symbol
        self._chart_presenter: ChartPresenter | None = None
        self._warrior_forward_sidecar = warrior_forward_sidecar
        self._settings = settings or QSettings("Atlas", "WebullAITrader")
        self._sidebar_user_compact = False
        self._close_requested = False
        self._close_wait_logged: set[str] = set()
        self._pending_render_state: ApplicationState | None = None
        self._pending_render_route: int | None = None
        self._render_scheduled = False
        self._state_bridge = QtStateBridge(state_store, self)
        self._state_bridge.state_changed.connect(self._schedule_state_render)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("Atlas \u2014 WebullAITrader")
        # The dashboard owns vertical overflow, so laptop-height windows do not
        # need to be artificially enlarged beyond the available screen.
        self.setMinimumSize(1024, 640)
        self.resize(1440, 900)
        self._build()
        _gui_construction_phase(_construction_started, "build_completed")
        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(250)
        self._layout_save_timer.timeout.connect(self._save_layout)
        for splitter in (
            self.dashboard.market_workspace.middle_splitter,
            self.dashboard.market_workspace.right_splitter,
            self.dashboard.market_workspace.workspace_splitter,
            self.dashboard.market_workspace.lower_splitter,
        ):
            splitter.splitterMoved.connect(self._schedule_layout_save)
        for table in (
            self.watchlist._table,
            self.dashboard.market_workspace.watchlist._table,
        ):
            table.horizontalHeader().sectionResized.connect(
                self._schedule_layout_save
            )
        self._restore_layout()
        _gui_construction_phase(_construction_started, "layout_restored")
        self._build_presentation()
        _gui_construction_phase(_construction_started, "presentation_created")
        self.setStyleSheet(application_stylesheet())
        _gui_construction_phase(_construction_started, "stylesheet_applied")
        self._render_state(state_store.snapshot())
        _gui_construction_phase(_construction_started, "initial_state_rendered")
        self._warrior_refresh_timer = QTimer(self)
        self._warrior_refresh_timer.setInterval(1000)
        self._warrior_refresh_timer.timeout.connect(self._refresh_warrior_paper)
        self._warrior_refresh_timer.start()
        self._refresh_warrior_paper()
        _gui_construction_phase(_construction_started, "initial_warrior_rendered")
        if replay_workspace is not None:
            self._wire_replay_workspace(replay_workspace)
            self._render_replay_state(replay_workspace.state)
        self.sidebar.buttons["Dashboard"].setFocus()
        _gui_construction_phase(_construction_started, "construction_completed")

    def resizeEvent(self, event: QResizeEvent) -> None:
        # Recover workspace width on common laptop displays while retaining
        # every navigation destination through labeled tooltips/accessibility.
        if hasattr(self, "sidebar"):
            self.sidebar.set_compact(
                event.size().width() <= 1366 or self._sidebar_user_compact
            )
        if hasattr(self, "dashboard"):
            self.dashboard.set_viewport_width(event.size().width())
        super().resizeEvent(event)
        self._schedule_layout_save()

    def _schedule_layout_save(self, *_args) -> None:
        timer = getattr(self, "_layout_save_timer", None)
        if timer is not None and not getattr(self, "_restoring_layout", False):
            timer.start()

    def _refresh_warrior_paper(self) -> None:
        # Refresh admission even during idle market sessions with no state changes.
        self.dashboard.refresh_entry_notice()
        sidecar = self._warrior_forward_sidecar
        if sidecar is None:
            return
        view = format_warrior_paper(sidecar.snapshot())
        self.dashboard.market_workspace.render_warrior(view)
        self.dashboard.workstation_footer.set_value("Warrior", view.health)
        self.dashboard.workstation_footer.set_tooltip(
            "Warrior",
            f"Strategy: {view.health}\n"
            f"Observability: {view.observability_health}\n"
            f"New-entry authority: {'ENABLED' if view.entry_authorized else 'DISABLED'}\n"
            f"Last observation: {view.last_observation}\n"
            f"Last full evaluation: {view.last_full_evaluation}\n"
            f"Last transition: {view.last_health_reason}",
        )
        sidecar.mark_gui_refresh()

    def _warrior_management_context(self, symbol: str):
        sidecar = self._warrior_forward_sidecar
        if sidecar is None:
            return None
        source = getattr(sidecar, "management_context", None)
        return source(symbol) if callable(source) else None

    def _build(self) -> None:
        _build_started = monotonic()
        root = QWidget()
        root.setObjectName("appRoot")
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.sidebar = Sidebar()
        outer.addWidget(self.sidebar)
        _gui_construction_phase(_build_started, "build_sidebar_created")

        content = QWidget()
        content.setObjectName("contentArea")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.asset_navigation = AssetNavigation(self._asset_modules, crypto_worker_controls=self._crypto_worker_controls)
        content_layout.addWidget(self.asset_navigation)
        _gui_construction_phase(_build_started, "build_asset_navigation_created")
        self.asset_surface = QStackedWidget()
        self._asset_pages = {}
        self._market_pages = {}
        self.pages = QStackedWidget()
        from app.equity_overhaul.paper_experiment import PaperExperiment
        # The controller wraps QualifiedEquityTradingService and does not
        # expose its policy attribute. Use the actual composed experiment,
        # not an inference from a service wrapper or a flag.
        admission_policy = self._equity_paper_experiment
        if admission_policy is None:
            admission_policy = getattr(self._trading_service, "policy", None)
        self.dashboard = DashboardPage(
            admission_notice_provider=admission_policy.notice if isinstance(admission_policy,PaperExperiment) else None,
            warrior_observability=(
                None if self._warrior_forward_sidecar is None
                else getattr(self._warrior_forward_sidecar, "_observability", None)
            )
        )
        self.dashboard.workstation_footer.set_value(
            "Version", _application_version()
        )
        self.pages.addWidget(self.dashboard)  # 0
        _gui_construction_phase(_build_started, "build_dashboard_created")
        self.positions = PositionsPanel()
        self.pages.addWidget(self.positions)  # 1
        self.orders = OrdersPage(
            trading_service=self._trading_service,
            order_command_factory=self._order_command_factory,
        )
        self.pages.addWidget(self.orders)  # 2
        self.pages.addWidget(
            PlaceholderPage(
                "Strategies",
                "Strategy selection and promotion experiments.",
            )
        )  # 3
        self.pages.addWidget(
            PlaceholderPage(
                "Risk & Settings",
                "Risk limits, safety gates, and operator preferences.",
            )
        )  # 4
        self.activity = ActivityPanel()
        self.pages.addWidget(self.activity)  # 5
        self.decisions = DecisionsPanel()
        self.pages.addWidget(self.decisions)  # 6
        self.watchlist = WatchlistPanel()
        self.scanner_research_tabs = QTabWidget()
        self.scanner_research_tabs.setObjectName("scannerResearchTabs")
        self.scanner_research_tabs.addTab(self.watchlist, "Equity Scanner")
        self.crypto_research = CryptoResearchPage()
        self.pages.addWidget(self.scanner_research_tabs)  # 7
        self.replay = ReplayPage()
        self.pages.addWidget(self.replay)  # 8
        self.operations = self.dashboard.operator_workspace
        self.pages.addWidget(self.operations)  # 9
        _gui_construction_phase(_build_started, "build_secondary_pages_created")
        self.asset_surface.addWidget(self.pages)
        content_layout.addWidget(self.asset_surface, 1)
        self.account_totals = QStackedWidget()
        self.account_totals.setObjectName('persistentAccountRisk')
        self.account_totals.setMaximumHeight(116)
        equity_totals = self.dashboard.market_workspace.portfolio_section
        self.dashboard.market_workspace.layout().removeWidget(equity_totals)
        self.account_totals.addWidget(equity_totals)
        content_layout.addWidget(self.account_totals)
        self.asset_navigation.asset_selected.connect(self._select_asset)
        self.pages.currentChanged.connect(self._on_page_changed)
        self.dashboard.market_workspace.crypto_scanner_section.hide()
        self.dashboard.market_workspace.crypto_research._timer.stop()
        outer.addWidget(content, 1)
        self.sidebar.page_requested.connect(self.pages.setCurrentIndex)
        self.pages.currentChanged.connect(self.sidebar.set_current_page)
        self.sidebar.compact_toggled.connect(self._set_sidebar_compact)
        self.setCentralWidget(root)

        header = self.dashboard.runtime_header
        controls = self.dashboard.market_workspace.runtime_controls
        self.start_button = controls.start_button
        self.stop_button = controls.stop_button
        self.pause_button = header.pause_button
        self.emergency_button = controls.emergency_stop_button
        if self._asset_modules is None:
            self.start_button.clicked.connect(self._runtime_service.start)
        else:
            self.start_button.clicked.connect(lambda: self.asset_navigation.run_action(AssetType.EQUITY, True))
        # Runtime Stop must remain available with exposure or another market's
        # lifecycle task in flight. Module deactivation is a different action.
        self.stop_button.clicked.connect(self._stop_runtime)
        self.pause_button.clicked.connect(self._toggle_replay)
        header.reset_layout_requested.connect(self.reset_layout)
        header.settings_requested.connect(lambda: self.pages.setCurrentIndex(4))
        header.menu_requested.connect(self._show_menu)
        # Persistent navigation supersedes the former dashboard-only controls.
        header.settings_button.hide()
        header.menu_button.hide()
        controls.emergency_stop_requested.connect(self._emergency_stop)

        status = QStatusBar()
        self.global_status = GlobalStatusBar(version=_application_version())
        self.market_status = QStackedWidget()
        self.market_status.addWidget(self.global_status)
        status.addWidget(self.market_status, 1)
        self.status_label = QLabel()
        self.status_label.setVisible(False)
        status.addWidget(self.status_label)
        self.setStatusBar(status)
        _gui_construction_phase(_build_started, "build_controls_wired")

    def _show_menu(self) -> None:
        menu = QMenu(self)
        for label, index in zip(self.sidebar.ITEMS, self.sidebar.ROUTES):
            action = menu.addAction(label)
            action.triggered.connect(lambda _checked=False, page=index: self.pages.setCurrentIndex(page))
        menu.exec(self.dashboard.runtime_header.menu_button.mapToGlobal(self.dashboard.runtime_header.menu_button.rect().bottomLeft()))

    def _build_presentation(self) -> None:
        self._timeline_presenter = TimelinePresenter(
            self.activity, self.dashboard.operations_activity_panel,
        )
        self._decisions_presenter = DecisionsPresenter(
            self.decisions,
            self.dashboard.decisions_panel,
        )
        self._watchlist_presenter = WatchlistPresenter(
            self.watchlist,
            self.dashboard.market_workspace,
            RenderAdapter(self.dashboard.runtime_header.render_watchlist),
        )
        # Chart services remain implemented for dedicated consumers, but the
        # primary autonomous workstation no longer requests or renders charts.
        self._replay_presenter = ReplayPresenter(
            self.replay,
            self.dashboard.replay_status_panel,
            RenderAdapter(self.dashboard.runtime_header.render_replay),
        )
        self._presentation = PresentationCoordinator(
            (
                DashboardPresenter(
                    self.dashboard,
                    RenderAdapter(self.global_status.render_dashboard),
                    management_context_source=self._warrior_management_context,
                ),
                OrdersPresenter(self.orders),
                PositionsPresenter(self.positions, self._warrior_management_context),
                self._timeline_presenter,
                self._decisions_presenter,
                PortfolioPresenter(
                    self.dashboard.portfolio_panel,
                    RenderAdapter(self.dashboard.runtime_header.render_portfolio),
                ),
                PortfolioPresenter(self.dashboard.operator_workspace.portfolio_intelligence),
                HealthPresenter(
                    self.dashboard.operator_health_panel,
                    self.sidebar,
                    self.dashboard.infrastructure,
                    RenderAdapter(
                        self.dashboard.runtime_header.render_health
                    ),
                    RenderAdapter(self.global_status.render_health),
                ),
                self._watchlist_presenter,
                *(
                    (self._chart_presenter,)
                    if self._chart_presenter is not None
                    else ()
                ),
                self._replay_presenter,
                RuntimeControlsPresenter(
                    self.start_button,
                    self.stop_button,
                    self.dashboard.market_workspace.runtime_controls,
                ),
                RuntimeStatusPresenter(self.status_label),
                RuntimeErrorPresenter(self),
            ),
            # Expensive projections are rendered only for their visible route.
            # Health/control/status presenters remain live on every route.
            active_routes=(
                {0},       # Dashboard
                {2},       # Orders
                {1},       # Positions
                {0, 5},    # Timeline + dashboard activity panel
                {0, 6},    # Decisions + dashboard decisions panel
                None,      # Persistent account/risk on every route
                {9},       # Detailed portfolio only in Operator Workspace
                None,      # Health/global status
                {0, 7},    # Watchlist + scanner
                {0, 8},    # Replay + dashboard replay panel
                None,      # Runtime controls
                None,      # Runtime status
                None,      # Runtime errors
            ),
        )
        for activity in (self.activity, self.dashboard.operations_activity_panel):
            activity.filters_changed.connect(
                self._timeline_presenter.set_filters
            )
        for decisions in (
            self.decisions,
            self.dashboard.decisions_panel,
        ):
            decisions.decision_selected.connect(
                self._decisions_presenter.select_decision
            )
        self.watchlist.sort_requested.connect(
            self._watchlist_presenter.sort_by
        )

    def _set_sidebar_compact(self, compact: bool) -> None:
        # The laptop breakpoint is mandatory; the preference applies on wider
        # workstations where either rail style is usable.
        self._sidebar_user_compact = bool(compact)
        self.sidebar.set_compact(
            self.width() <= 1366 or self._sidebar_user_compact
        )

    def _restore_layout(self) -> None:
        self._restoring_layout = True
        settings = self._settings
        geometry = settings.value("layout/window_geometry")
        restored_geometry = (
            isinstance(geometry, QByteArray)
            and not geometry.isEmpty()
            and self.restoreGeometry(geometry)
        )
        if restored_geometry:
            restored_geometry = any(
                screen.availableGeometry().intersects(self.frameGeometry())
                for screen in QGuiApplication.screens()
            )
        if not restored_geometry:
            self.resize(1440, 900)

        self._sidebar_user_compact = _setting_bool(
            settings.value("layout/sidebar_compact", False)
        )
        self.sidebar.set_compact(
            self.width() <= 1366 or self._sidebar_user_compact
        )
        self.dashboard.set_viewport_width(self.width(), force=True)

        workspace = self.dashboard.market_workspace
        for key, version_key, table in (
            ("layout/scanner_header", "layout/scanner_header_version", self.watchlist._table),
            ("layout/dashboard_scanner_header", "layout/dashboard_scanner_header_version", workspace.watchlist._table),
        ):
            header_state = settings.value(key)
            version = settings.value(version_key, 0, type=int)
            if (
                version == self._SCANNER_HEADER_LAYOUT_VERSION
                and isinstance(header_state, QByteArray)
                and not header_state.isEmpty()
            ):
                self._restore_scanner_header(table, header_state)
        saved_mode = settings.value("layout/responsive_mode", "")
        if saved_mode == workspace.layout_mode:
            splitter_states = [
                ("layout/right_rail_splitter", workspace.right_splitter),
            ]
            if (
                settings.value("layout/primary_layout_version", 0, type=int)
                == self._PRIMARY_LAYOUT_VERSION
            ):
                splitter_states.insert(
                    0,
                    ("layout/chart_scanner_splitter", workspace.middle_splitter),
                )
            for key, splitter in splitter_states:
                state = settings.value(key)
                if isinstance(state, QByteArray) and not state.isEmpty():
                    splitter.restoreState(state)
        # Splitter state is applied before the native window has its final
        # geometry. Validate again on the next event-loop turn so an old or
        # collapsed production state cannot leave Trade Intelligence at 0 px.
        QTimer.singleShot(0, workspace.ensure_middle_composition)
        self._restoring_layout = False

    def _restore_scanner_header(self, table, state: QByteArray) -> None:
        header = table.horizontalHeader()
        if not header.restoreState(state):
            return
        # A valid serialized state can still be structurally stale (for
        # example, all columns saved at their old narrow widths). Reject only
        # states that visibly fail to use the current viewport; user sizing
        # remains persistent for sane states.
        viewport_width = table.viewport().width()
        if viewport_width > 200 and header.length() < round(viewport_width * 0.80):
            resetter = getattr(table.parentWidget(), "reset_header_layout", None)
            if callable(resetter):
                resetter()

    def _save_layout(self) -> None:
        workspace = self.dashboard.market_workspace
        settings = self._settings
        settings.setValue("layout/window_geometry", self.saveGeometry())
        settings.setValue("layout/responsive_mode", workspace.layout_mode or "")
        settings.setValue(
            "layout/primary_layout_version", self._PRIMARY_LAYOUT_VERSION
        )
        settings.setValue("layout/chart_scanner_splitter", workspace.splitter.saveState())
        settings.setValue("layout/right_rail_splitter", workspace.right_splitter.saveState())
        settings.setValue("layout/sidebar_compact", self._sidebar_user_compact)
        settings.setValue(
            "layout/scanner_header",
            self.watchlist._table.horizontalHeader().saveState(),
        )
        settings.setValue(
            "layout/scanner_header_version", self._SCANNER_HEADER_LAYOUT_VERSION,
        )
        settings.setValue(
            "layout/dashboard_scanner_header",
            workspace.watchlist._table.horizontalHeader().saveState(),
        )
        settings.setValue(
            "layout/dashboard_scanner_header_version",
            self._SCANNER_HEADER_LAYOUT_VERSION,
        )
        settings.sync()

    def reset_layout(self) -> None:
        self._settings.remove("layout")
        self._sidebar_user_compact = False
        self.resize(1440, 900)
        self.sidebar.set_compact(False)
        self.dashboard.market_workspace.reset_layout(self.width())
        self._schedule_layout_save()

    def _toggle_replay(self) -> None:
        workspace = self._replay_workspace
        if workspace is None:
            return
        if workspace.replay_state.active:
            workspace.pause()
        else:
            workspace.play()

    def _stop_runtime(self) -> None:
        requested = self._runtime_service.stop(
            "Operator requested shutdown.",
            origin=ShutdownOrigin.OPERATOR_STOP,
            shutdown_reason=ShutdownReason.OPERATOR_REQUESTED,
            initiating_component="gui.stop_button",
            operator_initiated=True,
        )
        if requested:
            self.stop_button.setText("STOPPING…")
            self.stop_button.setEnabled(False)
            self.start_button.setEnabled(False)
            self.statusBar().showMessage(
                "Stop requested. Waiting for runtime shutdown; positions are not closed by Stop.",
            )
        else:
            self.statusBar().showMessage("Runtime is already stopped.", 5000)

    def _emergency_stop(self) -> None:
        self._runtime_service.stop(
            origin=ShutdownOrigin.OPERATOR_STOP,
            shutdown_reason=ShutdownReason.OPERATOR_REQUESTED,
            initiating_component="gui.emergency_stop",
            operator_initiated=True,
        )
        self.statusBar().showMessage(
            "Emergency stop requested. Runtime shutdown in progress.",
            5000,
        )

    def _schedule_state_render(
        self,
        state: ApplicationState,
        *,
        route: int | None = None,
    ) -> None:
        # Coalesce high-frequency state updates so Qt renders only the newest
        # immutable snapshot. Heavy presenters must never run inline with the
        # state-bridge signal or a navigation click.
        self._pending_render_state = state
        if route is not None:
            self._pending_render_route = route
        elif self._pending_render_route is None:
            self._pending_render_route = self.pages.currentIndex()

        if self._render_scheduled:
            return

        self._render_scheduled = True
        QTimer.singleShot(0, self._flush_state_render)

    def _flush_state_render(self) -> None:
        self._render_scheduled = False

        state = self._pending_render_state
        route = self._pending_render_route
        self._pending_render_state = None
        self._pending_render_route = None

        if state is None:
            return

        # If navigation changed again before this callback ran, render only
        # the currently visible route rather than doing stale hidden work.
        active_route = (
            self.pages.currentIndex()
            if route is None or route != self.pages.currentIndex()
            else route
        )
        self._render_state(state, active_route=active_route)

        # A state update may have arrived while the render was in progress.
        # Schedule one more turn for the newest state rather than recursively
        # rendering inline and starving the Qt event loop.
        if self._pending_render_state is not None and not self._render_scheduled:
            self._render_scheduled = True
            QTimer.singleShot(0, self._flush_state_render)

    def _render_state(
        self,
        state: ApplicationState,
        *,
        active_route: int | None = None,
    ) -> None:
        if (
            state.runtime.phase.value == "STOPPED"
            and self.statusBar().currentMessage().startswith("Stop requested.")
        ):
            self.statusBar().showMessage(
                "Runtime stopped. Stop did not close positions.", 5000
            )
        if self._asset_modules is None:
            self.crypto_research.set_runtime_phase(state.runtime.phase)
        self._presentation.render(
            state,
            active_route=(
                self.pages.currentIndex()
                if active_route is None
                else active_route
            ),
        )
        if isinstance(self._selected_asset, EngineId):
            self.asset_surface.currentWidget().render_state(state)
        self._render_market_sidebar()

    def _on_page_changed(self, index: int) -> None:
        self._select_asset(self._selected_asset)

        # The QStackedWidget has already changed pages at this point. Defer the
        # expensive presenter work so Qt can repaint the selected page first.
        self._schedule_state_render(
            self._state_store.snapshot(),
            route=index,
        )

    def _select_asset(self, asset) -> None:
        self._selected_asset = asset
        self.global_status.setVisible(asset is AssetType.EQUITY or isinstance(asset, EngineId))
        if asset is AssetType.EQUITY or isinstance(asset, EngineId):
            self.account_totals.setCurrentWidget(self.dashboard.market_workspace.portfolio_section)
            self.market_status.setCurrentWidget(self.global_status)
            if asset is AssetType.EQUITY:
                self.asset_surface.setCurrentWidget(self.pages)
                self._schedule_state_render(self._state_store.snapshot(), route=self.pages.currentIndex())
                return
            key=(asset,-1)
            if key not in self._asset_pages:
                page=StrategyOrdersPage(asset)
                self._asset_pages[key]=page;self.asset_surface.addWidget(page)
            self.asset_surface.setCurrentWidget(self._asset_pages[key])
            self._asset_pages[key].render_state(self._state_store.snapshot())
            return
        if asset not in self._market_pages:
            reader = (getattr(self._asset_modules,'futures_ledger_reader',None) if asset is AssetType.FUTURES
                      else getattr(self._asset_modules,'options_ledger_reader',None) if asset is AssetType.OPTIONS
                      else self._crypto_monitor_reader if asset is AssetType.CRYPTO else None)
            page=AssetWorkspace(asset,reader=reader,version=_application_version(),
                                crypto_worker_controls=self._crypto_worker_controls)
            self._market_pages[asset]=page
            page.view_changed.connect(self._render_market_sidebar)
            self.asset_surface.addWidget(page)
            self.account_totals.addWidget(page.footer)
            self.market_status.addWidget(page.status_bar)
        page=self._market_pages[asset]
        page.set_route(self.pages.currentIndex())
        self.asset_surface.setCurrentWidget(page)
        self.account_totals.setCurrentWidget(page.footer)
        self.market_status.setCurrentWidget(page.status_bar)
        self._render_market_sidebar()

    def _render_market_sidebar(self,*_):
        page=self._market_pages.get(self._selected_asset)
        if page is None:return
        view=page.view
        self.sidebar.connection.set_status(self._selected_asset.value.title()+' '+view.state,
            'good' if view.state=='RUNNING' else 'neutral')
        self.sidebar.connection_detail.setText('Broker: '+view.broker+' · Feed: '+view.feed)

    def _render_replay_state(self, state: ApplicationState) -> None:
        self._replay_presenter.render(state)

    def _wire_replay_workspace(self, workspace: ReplayWorkspace) -> None:
        self.replay.play_requested.connect(workspace.play)
        self.replay.pause_requested.connect(workspace.pause)
        self.replay.step_requested.connect(workspace.step)
        self.replay.restart_requested.connect(workspace.restart)
        self.replay.timestamp_requested.connect(workspace.jump_to_timestamp)
        self.replay.event_index_requested.connect(
            workspace.jump_to_event_index
        )
        self._replay_state_bridge = QtReplayStateBridge(workspace, self)
        self._replay_state_bridge.state_changed.connect(
            self._render_replay_state
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        close_wait_logged = getattr(self, "_close_wait_logged", None)
        if close_wait_logged is not None and "received" not in close_wait_logged:
            close_wait_logged.add("received")
            _log_gui_close_phase("received")
        if self.asset_navigation.task is not None:
            close_wait_logged = getattr(self, "_close_wait_logged", None)
            if close_wait_logged is not None and "asset_task" not in close_wait_logged:
                close_wait_logged.add("asset_task")
                _log_gui_close_phase("waiting_for_asset_task")
            event.ignore()
            QTimer.singleShot(50, self.close)
            return
        # Joining the runtime here blocks the Qt event loop exactly when a busy
        # market-data worker most needs a responsive shutdown path. Request a
        # cooperative stop and poll status through the event loop instead.
        if self._runtime_service.is_active:
            close_wait_logged = getattr(self, "_close_wait_logged", None)
            if close_wait_logged is not None and "runtime" not in close_wait_logged:
                close_wait_logged.add("runtime")
                _log_gui_close_phase("waiting_for_runtime")
            if not self._close_requested:
                self._close_requested = True
                self._runtime_service.stop(
                    "Application shutdown requested.",
                    origin=ShutdownOrigin.GUI_CLOSE,
                    shutdown_reason=ShutdownReason.GUI_WINDOW_CLOSED,
                    initiating_component="gui.main_window.close_event",
                    operator_initiated=True,
                )
            event.ignore()
            QTimer.singleShot(50, self.close)
            return
        for page in self._market_pages.values():
            page.shutdown();page.close()
        self._warrior_refresh_timer.stop()
        if self._chart_presenter is not None:
            self._chart_presenter.close()
        if self._replay_state_bridge is not None:
            self._replay_state_bridge.close()
        self._save_layout()
        self._state_bridge.close()
        _log_gui_close_phase("accepted")
        event.accept()


def _gui_construction_phase(started: float, phase: str) -> None:
    """Record bounded, payload-free elapsed GUI construction timing."""
    try:
        logging.getLogger("atlas.startup").info(
            "ATLAS_GUI_CONSTRUCTION_PHASE phase=%s elapsed_ms=%d",
            phase, max(0, round((monotonic() - started) * 1000)),
        )
    except Exception:
        pass


def _log_gui_close_phase(phase: str) -> None:
    """Never let diagnostics interfere with the GUI close path."""
    try:
        logging.getLogger("atlas.startup").info("ATLAS_GUI_CLOSE phase=%s", phase)
    except Exception:
        pass


def _application_version() -> str:
    try:
        return version("webull-ai-trader")
    except PackageNotFoundError:
        return "0.1.0"


def _setting_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}
