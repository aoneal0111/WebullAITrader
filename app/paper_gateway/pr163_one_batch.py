"""One-command PR163 evidence batch. No recovery, startup, or broker mutations.

The broker GET is opt-in and restricted to the Webull PAPER sandbox.
All output is redacted category/count evidence and permanently nonauthorizing.
"""
from __future__ import annotations

import argparse
import json
import os
from decimal import Decimal
from pathlib import Path

from app.paper_gateway.pr163_evidence_domains import inspect_paper_evidence_domain_readonly
from app.paper_gateway.pr163_simulator_recovery_preflight import inspect_simulator_recovery_preflight
from app.paper_gateway.pr163_historical_ledger_readonly import (
    inspect_historical_paper_ledger_readonly,
)
from app.paper_gateway.pr163_stop_store_readonly import (
    inspect_warrior_paper_store_readonly,
)
from app.live_execution.pr163_journal_readonly import inspect_execution_journal_readonly
from app.paper_gateway.pr163_recovery_readiness import assess_pr163_recovery_readiness
from app.webull.native_paper_readonly_probe import SANDBOX
from app.webull.pr163_cross_source_readonly import inspect_cross_source_sandbox_readonly


def _broker_report(*, connect_readonly: bool, environ: dict[str, str],
                   client_factory=None) -> dict[str, object]:
    if not connect_readonly:
        return {"mode": "BROKER_NOT_REQUESTED", "issues": ("BROKER_GET_NOT_REQUESTED",)}
    def setting(primary: str, legacy: str) -> str:
        return environ.get(primary, "").strip() or environ.get(legacy, "").strip()

    scoped = [environ.get(k, "").strip() for k in (
        "WEBULL_TRADING_ACCOUNT_ID", "WEBULL_TRADING_APP_KEY",
        "WEBULL_TRADING_APP_SECRET",
    )]
    if any(scoped) and not all(scoped):
        return {"mode": "BROKER_SCOPE_BLOCKED", "issues": ("PARTIAL_SCOPED_IDENTITY",)}
    account = setting("WEBULL_TRADING_ACCOUNT_ID", "WEBULL_ACCOUNT_ID")
    key = setting("WEBULL_TRADING_APP_KEY", "WEBULL_API_KEY")
    secret = setting("WEBULL_TRADING_APP_SECRET", "WEBULL_API_SECRET")
    endpoint = setting("WEBULL_TRADING_API_BASE_URL", "WEBULL_API_BASE_URL")
    environment = setting("WEBULL_TRADING_ENVIRONMENT", "TRADING_ENVIRONMENT")
    live = environ.get("LIVE_TRADING_ENABLED", "").strip().lower()
    if (endpoint != SANDBOX or environment != "PAPER"
        or live not in ("", "false", "0")):
        return {"mode": "BROKER_SCOPE_BLOCKED", "issues": ("PAPER_SANDBOX_SCOPE_UNVERIFIED",)}
    if not all((account, key, secret)):
        return {"mode": "BROKER_SCOPE_BLOCKED", "issues": ("BROKER_IDENTITY_INCOMPLETE",)}
    try:
        if client_factory is None:
            from app.webull.http_client import create_official_trade_client
            client_factory = create_official_trade_client
        client = client_factory(
            app_key=key, app_secret=secret, endpoint=endpoint,
            timeout_seconds=Decimal("10"),
        )
        return inspect_cross_source_sandbox_readonly(
            endpoint=endpoint, environment=environment,
            account_id=account, client=client,
        )
    except Exception:
        return {"mode": "BROKER_GET_FAILED", "issues": ("BROKER_READ_ONLY_QUERY_FAILED",)}


def collect_pr163_batch(*, paper_db: str | Path, journal_db: str | Path,
                        connect_readonly: bool = False, environ=None,
                        client_factory=None) -> dict[str, object]:
    """Explicit bounded local queries and optional sandbox GET; no other I/O."""
    if environ is None:
        environ = dict(os.environ)
    domain = inspect_paper_evidence_domain_readonly(database_path=paper_db)
    simulator_preflight = inspect_simulator_recovery_preflight(database_path=paper_db)
    ledger = inspect_historical_paper_ledger_readonly(database_path=paper_db)
    stop = inspect_warrior_paper_store_readonly(database_path=paper_db)
    journal = inspect_execution_journal_readonly(database_path=journal_db)
    broker = _broker_report(
        connect_readonly=connect_readonly, environ=environ,
        client_factory=client_factory,
    )
    readiness = assess_pr163_recovery_readiness(
        ledger=ledger, stop_store=stop, journal=journal, broker=broker,
        evidence_domain=domain,
    )
    return {
        "mode": "PR163_ONE_BATCH_NONAUTHORIZING_REPORT",
        "evidence_domain": domain,
        "simulator_recovery_preflight": simulator_preflight,
        "local_ledger": ledger,
        "stop_store": stop,
        "journal": journal,
        "broker": broker,
        "readiness": readiness,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "live_trading_enabled": False,
        "merge_authorized": False,
        "order_mutations_authorized": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="PR163 one-batch read-only reconciliation")
    parser.add_argument("--paper-db", required=True)
    parser.add_argument("--journal-db", required=True)
    parser.add_argument("--connect-readonly", action="store_true")
    args = parser.parse_args(argv)
    report = collect_pr163_batch(
        paper_db=args.paper_db, journal_db=args.journal_db,
        connect_readonly=args.connect_readonly,
    )
    print(json.dumps(report, sort_keys=True, indent=2))
    # Exit zero means batch executed successfully, NOT trading authorization.
    # 2 indicates missing or inconclusive evidence, expected while blocked.
    if (report["local_ledger"].get("active_order_count") is None
        or report["journal"].get("pending_mutation_count") is None
        or (args.connect_readonly and
            report["broker"].get("mode") != "PR163_CROSS_SOURCE_READ_ONLY_COMPARISON")):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
