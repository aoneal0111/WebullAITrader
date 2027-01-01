# Grok as Atlas's post-trade research analyst

Status: DESIGN + OFFLINE ANALYZER PROTOTYPE. This branch does **not** change desktop runtime wiring or operational account settings.

## Responsibility boundary

Atlas native Warrior and Quick Scalper alone decide entry, position size, protective STOP, profit targets, emergency exits, and whether to trade. Grok must not be a pre-order approval gate, signal originator, order-router, account-risk override, STOP manager, or source of LIVE authorization. Historical Grok-directed execution remains only as legacy evidence until explicitly removed and migration tests pass.

Grok may read **bounded, sanitized, immutable** session evidence after trades; it generates hypotheses, confidence grades, and review narratives, not executable commands. The analyst process must have no broker credentials, portfolio mutation capability, or access to secrets.

## Minimum event record per trade and missed opportunity

- Stable trade/campaign/lifecycle ID, symbol, native strategy, setup, exact order and fill timestamps, intended vs filled quantity, bid/ask/depth and quote age, spread, slippage, entry authorization/decision lineage, and cancellation/replacement reasons.
- Native scanner candidate snapshots (including non-traded opportunities) with time first qualified, setup geometry, VWAP/volume/RVOL/catalyst observations, whether an entry was executable, and the reason it was not taken.
- Event-time and **observed-at** timestamps for every quote, news story, halt state, SEC event, and catalyst; provenance and availability must be verifiable. News first seen after a fill must not explain the original entry.
- Actual stop/target order ID, subsequent amendments, partial fills, realized P&L, maximum favorable/adverse quote excursion, potential profit given back, exit reason, execution acknowledgment uncertainty, data gaps, and disabled or degraded subsystems.
- Evidence quality (observed, inferred, stale, missing), strategy and configuration hashes, sample window, and explicit timezone.

## Timing and profitability reviews

1. Entry: classify earliest qualifying **as-of** setup, elapsed time to actual BUY, quote/depth eligibility, spread-adjusted alternative ask, and blockers such as stale data or risk gate. Never use future bars to mark a past signal eligible.
2. Position: compare maximum observed quote move, drawdown, partial profit retention, duration, unrealized-to-realized giveback, and whether the stop was confirmed for the authoritative share count.
3. Exit: compare SELL fill with executable-side bids observed while the position was open, plus post-exit moves in an **explicit hindsight-only** section. Separate premature exits from correctly disciplined stops.
4. Attribution: group by strategy, session, symbol liquidity, catalyst category, entry delay, and exit rule across many trades. Single-trade counterfactual improvements must not be treated as proven profits.
5. Misses: apply the same as-of signals to qualified, rejected, canceled, late and never-entered opportunities, including those that would have lost.

## Daily pipeline (future integration)

- At session close, freeze the completed PAPER ledger, scanner decision lineage, quote stream and source timestamps in an immutable evidence manifest; hash source artifacts and retain evidence. Never query the operational SQLite/WAL/SHM files as test inputs.
- Deterministic offline analyzer first produces review features and auditability status. It must remain useful when Grok is OFF, unavailable, rate-limited or out of budget.
- A **separate, explicitly enabled** bounded Grok batch job reads only sanitized summaries, cites evidence IDs, rejects unsupported claims, and proposes one narrow change per hypothesis.
- Queue proposals for replay on untouched out-of-sample data: win rate, expectancy, MFE/MAE capture, entry delay, slippage, holding time, drawdown and stop coverage. Include losses, rejected setups, costs and competing selection biases.
- Stage winning proposals to SHADOW, then controlled PAPER A/B with fixed rollout and rollback criteria. Never automatically edit source, thresholds, risk rules or LIVE behavior based on model text. Each promotion requires passing regression/STOP safety gates and explicit operator approval.

## Prototype API

`app.asset_modules.grok_trade_research.review_completed_trade` accepts explicit completed-fill data and chronologically sorted quote/signal/catalyst evidence. Its return values are **research-only**. Alternative entry prices are quoted asks; exit prices are quoted bids with sufficient visible size, not hypothetical fills. No LLM, external API, broker or database dependency. Tests cover stale and thin quotes, future catalyst leakage, absent evidence, and chronology.

## Guardrails / known limitations

- Historical best price is subject to hindsight/selection bias. Improvement figures are illustrations, not realized P&L or promises.
- Bid/ask quote size does not guarantee queue priority, venue routing, partial fills or actual fillability; use actual spread, latency and historical executable replay before promotion.
- Current prototype covers one long round-trip and does not yet aggregate partials, multiple fills, reopened campaigns, short sales, or crypto-specific microstructure.
- Evidence ingestion, schedule, model prompt execution, GUI research dashboard, automatic report generation, proposal storage, walk-forward evaluator and guarded promotion are **not yet implemented**.
- PR #161 startup/cancellation and durable protective STOP gates remain independent blockers. Operational Atlas startup stays NOT AUTHORIZED; LIVE remains disabled.

## Missed opportunity module — December 21, 2026

`app.asset_modules.grok_missed_opportunity_research` adds deterministic, research-only attribution for **non-entered** native Atlas opportunities, using externally provided as-of signals, decision reasons, timestamps and bounded quote evidence. It does not open scanner, broker, journal or news databases.

- A candidate is qualified *as of the decision* only when the signal, quote observation and visible ask-side size existed before that decision.
- The later high bid is an explicitly labeled **hindsight** observation, not a hypothetical fill or strategy win.
- Unqualified, thin-depth, stale, late-observed and post-decision catalyst evidence cannot justify an earlier entry.
- Session counts include all missed setups, including losing moves; the analyzer does not cherry-pick positive outcomes.
- Results remain research-only. No model call, order route, strategy setting or self-modifying workflow is added.

**Remaining integration gates:** prove journal coverage and terminal trade attribution, implement bounded sanitized read-only report export, ensure Grok has no trading authority in desktop production wiring, and test shadow/walk-forward improvements before any PAPER promotion. The new module has no runtime import path and CI is needed before claiming validation.

## Deterministic research-session report — December 21, 2026

`app.asset_modules.grok_session_research_report.build_session_research_report` assembles reviewed completed trades and missed opportunities into a canonical, content-hashed research report. It contains actual realized P&L, entry-delay classifications, retrospective price illustrations, missed setup counts and evidence manifest reference. It exposes no trading instructions or provider calls.

Evidence completeness is **fail-closed**: both the source journal verification and a separately proven complete scanner opportunity inventory must be explicitly true. Reviewing one missed setup does not establish full-market coverage. This interface performs no file I/O and does not itself verify the manifest or schedule an end-of-day run.

The existing live Grok-native-review and director execution paths are **not** disabled in this prototype branch. Future activation must explicitly cut their desktop execution bindings, preserve native Atlas entry/exit authority, test that Grok cannot submit/cancel orders, and separately validate PR #161 startup and protective STOP safeguards.

## Desktop responsibility boundary — implementation checkpoint (December 21, 2026)

The desktop composition now binds **native Warrior and Quick Scalper only**. It does not construct or attach a Grok order-approval suite, a Grok director, or a Grok native-review producer. `app.composition.grok_research_boundary.require_native_trading_with_research_only_grok` rejects old `grok_paper_entries_enabled` mode and `GROK_WARRIOR_V5` / `GROK_WARRIOR_ACCOUNT_V6` experiment profiles rather than converting those profiles silently to native risk settings. These historical modules remain in the repository solely for source history and isolated legacy tests; the new desktop has no order-control import or invocation of them.

**Migration requirement:** remove the legacy Grok trading mode/profile from an **isolated** PAPER configuration and validate the native strategy/STOP recovery before starting any account-connected Atlas. Do not repurpose an existing experiment path or mutate its database. Never assume a native configuration is safe solely because Grok execution is unbound. PR #161's operational startup and order-reconciliation barriers remain in force.

Grok research activation itself is not yet a live desktop feature: journal materialization, a separate sanitized provider batch, nightly scheduling and review-only report delivery remain outstanding. Neither Grok text nor counterfactual quotes may update native strategies automatically.

## Research availability must not affect Atlas — December 21, 2026

Grok is strictly **optional**. Atlas's native trading, STOP protection, execution cancellation, startup and shutdown must not wait for an API key, model authentication, provider verification, network health, billing, rate limits, model responses or research analysis. Research availability is not an entry, exit, risk or runtime-readiness gate.

- Desktop source no longer constructs the Grok native-review suite/director. The daily capture constructor no longer constructs or verifies a Grok execution lease.
- `app.asset_modules.grok_optional_research.optional_grok_research` is a **post-session-only** pure research enrichment boundary. DISABLED or UNAVAILABLE returns without invoking an unverified analyst. A throwing model callback produces an unavailable research outcome rather than a trading exception. Arbitrary provider output cannot generate orders, alter risk settings or authorize strategy promotion.
- The deterministic journal/report pipeline remains independently useful if Grok is unavailable.
- Actual network timeouts must be enforced by the eventual **separate offline batch process**. The synchronous helper is not to be called on any trading thread. No scheduled provider job or automated batch runner has been wired yet.
- A **legacy Grok-trading configuration** (`grok_paper_entries_enabled`, old model-director experiment profiles or `ATLAS_GROK_EXECUTION_TRIAL`) is intentionally refused as an incompatible/safety-sensitive configuration; this is **not** ordinary missing Grok verification. Migrate these settings explicitly to native-only PAPER before operator-authorized startup.
- Missing STOP protection, live trading flags, invalid broker state or failed PAPER safety gates must still block unsafe trading; *only* Grok research failures are non-blocking.

## Offline session coordination — December 21, 2026

`grok_research_session.assemble_post_session_research` now guarantees the deterministic native Atlas post-session report is assembled **before** any optional Grok enrichment is considered. Missing provider verification, a disabled analyst, provider exceptions and malformed answers leave the same base report and hash. When the journal or scanner opportunity inventory is incomplete, even a verified Grok callback is skipped. Tests explicitly compare output across disabled, unverified, throwing and successful model paths.

This is pure offline composition, **not** a daemon, scheduler, or trading-thread callback. The integration layer must run Grok as a separate externally time-bounded post-session worker, leaving Atlas's trading process independent. A model request that hangs cannot be allowed to block Atlas shutdown; no such worker has been activated yet.

## Independent bounded Grok subprocess — December 21, 2026

`app.asset_modules.grok_isolated_research.run_isolated_grok_research` is an **explicit, opt-in, offline-only** launcher for `python -m app.asset_modules.grok_offline_worker`. It does not run in the normal Atlas desktop. The caller must first freeze and verify the session report independently.

- The subprocess receives only Grok-specific credential/model variables and a minimal OS environment, never Webull/broker variables, trading flags, Python injection variables or the main process's full environment.
- The launcher enforces a 1–30 second wall timeout (25 seconds by default), bounded JSON input/output, and always produces research-only `UNAVAILABLE` if the worker fails, times out, cannot verify credentials, or returns invalid content. No fallback to native execution occurs.
- The child uses the existing Grok API client in the `LEARNING` role with a strict structured research schema and sends **only allowlisted retrospective report fields**. Any extra top-level fields are excluded from the model context.
- The model can propose at most 12 text hypotheses and a bounded narrative; any order instructions, strategy changes, risk overrides or permission fields are discarded.
- The adapter is not attached to Atlas startup, shutdown, trading threads or EOD automation. A separate operator-invoked post-session process may call it after frozen evidence is available. No actual network calls or account/order access were made in development.
- No operational startup is authorized, and PR #161's STOP safety remains blocked until independently proven.

## Frozen report batch — December 21, 2026

`python -m app.asset_modules.grok_research_batch --report <frozen-report.json> --output <new-research-result.json> --grok off|on` is an **explicit offline-only** research batch entry point. It must be run from an operator-selected export directory after source-journal and missed-opportunity-inventory verification, never from Atlas's desktop startup/shutdown or an operational database.

- Validates the deterministic report SHA-256, research-only/non-executing schema and explicit evidence completeness before allowing model analysis. The report is read-only, bounded to 64 KiB, and symlink inputs are refused.
- Refuses overwriting any existing output, including its own input. Results are written separately and declare zero orders, strategy changes or trading authority.
- With Grok OFF or unavailable, a deterministic report still exists and an `UNAVAILABLE` or `DISABLED` research artifact can be recorded. No provider verification is an Atlas trading prerequisite.
- An external future scheduler can invoke this command after freezing daily evidence; it must never attach to Atlas's runtime process, GUI, order gateway or STOP/exit shutdown.
- This step **does not** yet provide an automatic scheduler or evidence-materialization job. It has no access to historical/operational SQLite files and no permission to mutate live or PAPER orders.
