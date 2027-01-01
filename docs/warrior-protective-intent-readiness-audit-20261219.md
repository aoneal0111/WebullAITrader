# Warrior protective STOP intent: readiness audit (2026-12-19)

Status: **BLOCKED / SOURCE REVIEW ONLY**. This file does not authorize operational PAPER startup, PR merge, or real-account order mutation.

## Verified baseline

- Branch: `fix/warrior-startup-recovery-cancellation-20261216`, reviewed at `52c6e646`.
- Operator-reported Windows isolated regression result: **147 passed in 13.19 seconds**. Not CI; no account-connected evidence.
- Preflight reported `safe_to_merge_pr=false`, `safe_to_start_operational_atlas=false`, `real_paper_gateway_exercised=false`, `broker_connected=false`, `account_inventory_verified=false`.
- No production capture/WAL or broker account should be opened for this work.

## Source-level findings

1. `DurablePaperExecutionStore.claim_protective_stop_intent` inserts a one-way claim keyed by campaign/lifecycle/symbol/STOP under `BEGIN IMMEDIATE`. It deliberately cannot settle an ACK or authorize a retry. A claim survives a restart.
2. `AutonomousPaperExecutionBridge.reconcile_protection` claims only when `durable_store is not None`. It then calls `_place_exit` for a missing recovered STOP. A missing store is currently a bypass of **this specific claim** rather than proof of durable authorization.
3. `_place_exit` calls `trading_service.place_order` for STOP requests and classifies unsuccessful placement generically as `GATEWAY_REJECTED`; an exception is raised. Neither outcome proves an order was absent at the gateway. Separate call paths invoke `_place_exit`, so recovery-only claim coverage must not be presented as global STOP placement idempotency.
4. Reconciliation handles already-working matching STOPs and mismatched STOP amendments, but the intent claim has no authoritative settlement mechanism or terminal lifecycle record. A claimed intent may block needed protection indefinitely; a missing order-book row alone cannot prove a missing remote order.
5. Desktop composition startup can invoke `quarantine_working_buys` and `reconcile_protection` before a GUI user initiates an entry. Entries-disabled startup is **not automatically read-only**.

## Required implementation gates (no implicit override)

- Inventory **all** STOP creation/mutation paths (entry protection, recovery, partial fills, trailing stop, amendments, correlated targets, restart). Record whether the caller writes a claim, invokes the gateway, or relies on another source of idempotency.
- Define durable intent states such as `CLAIMED`, `ACKNOWLEDGED`, `UNCERTAIN`, `REJECTED_CONFIRMED`, and `RESOLVED` with an immutable transaction/evidence trail. A failed response is **not** a confirmed rejection. Never silently delete a claim.
- Tie broker-side idempotency to a stable client order identity and verify that broker and canonical durable order book agree before resolution. Treat inaccessible, contradictory, partial, or stale inventory as `UNCERTAIN`.
- Permit retry only on **authoritative explicit rejection/non-submission evidence** and only after atomic settlement of the prior claim. A simply absent order or timed-out gateway response must never authorize retry.
- Ensure no duplicate STOP can be submitted across concurrent invocations, restart, exceptions, or a crash between gateway acceptance and local acknowledgment.
- Preserve active protection during correlated target staging/amendments; never cancel-first when the replacement is uncertain.
- If a position remains open and protection is uncertain, expose persistent operator-visible **management incomplete / unprotected risk** status. Prevent new entries into the affected lifecycle; do not call this condition ready.
- A durable store unavailable during recovered STOP submission must fail closed in the eventual production design. Introduce this change alongside updated explicit regression fixtures; do not silently break in-memory-only tests.

## Minimum offline evidence matrix

| Scenario | Required proof |
| --- | --- |
| First missing STOP, durable claim succeeds | Exactly one attempted placement; claim durable before dispatch |
| Gateway accepted, reply lost | No second placement even after restart |
| Gateway explicit rejection | Confirmed durable evidence, controlled retry rules only |
| Gateway timeout or exception | Remains uncertain; zero subsequent dispatch |
| Store closed, corrupt, busy, or identity mismatch | Zero dispatch |
| Concurrent reconciliation workers | Exactly one claim winner and at most one placement |
| Existing matching STOP | No mutation; protection evidence verified |
| Existing mismatched STOP | Preserve working STOP if atomic amendment unavailable |
| Campaign/lifecycle change | Old claim cannot authorize a new lifecycle; no cross-campaign leakage |
| Missing authoritative snapshot | Fail closed; no order mutation |
| Partial fill, target staging, shutdown/restart | Verified stop quantity and no protection gap |
| Startup with entries disabled | Reject-only adapter observes zero placement/cancellation attempts |

## Next validation sequence

1. Implement and review evidence-based settlement (including migrations and downgrade/failure behavior), with synthetic temporary-SQLite tests.
2. Run affected tests, then broad startup/shutdown, PAPER order placement/cancellation, gateway replay and reconciliation suites.
3. Launch fully isolated desktop composition with reject-only fake gateway and isolated copy of captures. Assert zero order mutations and bounded STOP completion.
4. Obtain separately reviewed read-only inventory validation (no order submission or cancellation) before considering any account-connected startup.
5. Rerun readiness preflight. Keep PR draft and operational Atlas stopped until all gates genuinely pass.

**Do not** use the operational ~26.8 GB capture DB as a test input; do not remove its WAL/SHM. PAPER only, LIVE disabled, Grok OFF.
