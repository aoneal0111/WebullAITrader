"""Read-only PR163 PAPER ledger exposure summary.

Never constructs trading services, modifies a database, reconstructs STOP claims,
or converts ledger balances into broker-authoritative position evidence.
No symbols, account IDs, order IDs, lifecycles, or payloads escape the report.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

TERMINAL = frozenset({"FILLED", "CANCELLED", "REJECTED", "EXPIRED"})
STATUSES = TERMINAL | {"NEW", "ACCEPTED", "PARTIALLY_FILLED"}


def _result(issue: str, **details: object) -> dict[str, object]:
    return {
        "mode": "PR163_HISTORICAL_PAPER_LEDGER_QUERY_ONLY",
        "issues": (issue,),
        "active_order_count": None,
        "active_nonterminal_count": None,
        "active_positive_balance_count": None,
        "active_negative_balance_count": None,
        "historical_nonterminal_count": None,
        "historical_positive_balance_count": None,
        "historical_negative_balance_count": None,
        "historical_open_sell_stop_count": None,
        "historical_open_sell_limit_count": None,
        "historical_open_other_count": None,
        "historical_open_with_positive_lifecycle_balance_count": None,
        "invalid_order_count": None,
        "legacy_campaign_fallback_count": None,
        "broker_inventory_authoritative": False,
        "historical_obligations_reconciled": False,
        "stop_claim_history_reconstructed": False,
        "original_store_modified": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        **details,
    }


def inspect_historical_paper_ledger_readonly(
    *, database_path: str | Path, maximum_orders: int = 100000,
) -> dict[str, object]:
    """Analyze recorded fills without conflating campaigns or exposing identity.

    A nonzero net fill is *not* a broker position. A terminal order can leave
    holdings behind. This observer never tries to infer broker STOP status.
    """
    if (not isinstance(database_path, (str, Path))
        or type(maximum_orders) is not int or not 1 <= maximum_orders <= 1000000):
        return _result("PAPER_LEDGER_SCOPE_INVALID")
    path = Path(database_path)
    if not path.is_file() or path.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        return _result("PAPER_LEDGER_FILE_MISSING")
    try:
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as db:
            db.execute("PRAGMA query_only=ON")
            metadata_columns = {r[1] for r in db.execute("PRAGMA table_info(metadata)")}
            orders_columns = {r[1] for r in db.execute("PRAGMA table_info(orders)")}
            if not ({"key", "value"} <= metadata_columns
                    and {"order_id", "payload"} <= orders_columns):
                return _result("PAPER_LEDGER_SCHEMA_UNVERIFIED")
            metadata = dict(db.execute(
                "SELECT key,value FROM metadata WHERE key IN "
                "('schema_version','environment','active_campaign_id')"
            ))
            if (metadata.get("schema_version") != "1"
                or metadata.get("environment") != "PAPER"
                or not metadata.get("active_campaign_id")):
                return _result("PAPER_LEDGER_METADATA_UNVERIFIED")
            active = metadata["active_campaign_id"]
            total = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            if total > maximum_orders:
                return _result("PAPER_LEDGER_ORDER_BOUND_EXCEEDED")
            balances: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal("0"))
            lifecycle_balances: dict[tuple[str, str, str | None], Decimal] = defaultdict(lambda: Decimal("0"))
            pending: list[tuple[str, str, str | None, str, str]] = []
            active_orders = 0
            active_nonterminal = 0
            historical_nonterminal = 0
            historical_stop = historical_limit = historical_other = 0
            legacy_fallback = 0
            invalid = 0
            for (payload,) in db.execute("SELECT payload FROM orders"):
                try:
                    row = json.loads(payload)
                    request = row["request"]
                    campaign = row.get("paper_campaign_id") or "legacy-paper-campaign"
                    if not row.get("paper_campaign_id"):
                        legacy_fallback += 1
                    symbol = request["symbol"]
                    lifecycle = request.get("strategy_lifecycle_id")
                    side = request["side"]
                    kind = request["order_type"]
                    status = row["status"]
                    quantity = Decimal(request["quantity"])
                    filled = Decimal(row["filled_quantity"])
                    if (not isinstance(campaign, str) or not campaign
                        or not isinstance(symbol, str) or not symbol
                        or lifecycle is not None and not isinstance(lifecycle, str)
                        or side not in ("BUY", "SELL")
                        or not isinstance(kind, str) or not kind
                        or status not in STATUSES
                        or not quantity.is_finite() or not filled.is_finite()
                        or quantity <= 0 or filled < 0 or filled > quantity):
                        raise ValueError("invalid order")
                    sign = filled if side == "BUY" else -filled
                    balances[(campaign, symbol)] += sign
                    lifecycle_balances[(campaign, symbol, lifecycle)] += sign
                    if campaign == active:
                        active_orders += 1
                        if status not in TERMINAL:
                            active_nonterminal += 1
                    elif status not in TERMINAL:
                        historical_nonterminal += 1
                        if side == "SELL" and kind in ("STOP", "STOP_LIMIT"):
                            historical_stop += 1
                        elif side == "SELL" and kind == "LIMIT":
                            historical_limit += 1
                        else:
                            historical_other += 1
                        pending.append((campaign, symbol, lifecycle, side, kind))
                except (TypeError, ValueError, KeyError, InvalidOperation, ArithmeticError):
                    invalid += 1
            active_values = [v for (c, _), v in balances.items() if c == active]
            historical_values = [v for (c, _), v in balances.items() if c != active]
            return _result(
                "PAPER_LEDGER_INVALID_ORDERS_REQUIRE_REVIEW" if invalid
                else "HISTORICAL_SIMULATOR_ACCOUNTING_REQUIRES_LOCAL_DISPOSITION"
                if historical_nonterminal or any(v != 0 for v in historical_values)
                else "LOCAL_SIMULATOR_LEDGER_FLAT_NOT_RECOVERY_AUTHORIZATION",
                active_order_count=active_orders,
                active_nonterminal_count=active_nonterminal,
                active_positive_balance_count=sum(v > 0 for v in active_values),
                active_negative_balance_count=sum(v < 0 for v in active_values),
                historical_nonterminal_count=historical_nonterminal,
                historical_positive_balance_count=sum(v > 0 for v in historical_values),
                historical_negative_balance_count=sum(v < 0 for v in historical_values),
                historical_open_sell_stop_count=historical_stop,
                historical_open_sell_limit_count=historical_limit,
                historical_open_other_count=historical_other,
                historical_open_with_positive_lifecycle_balance_count=sum(
                    lifecycle_balances[(c, s, lc)] > 0 for c, s, lc, _, _ in pending),
                invalid_order_count=invalid,
                legacy_campaign_fallback_count=legacy_fallback,
            )
    except (sqlite3.Error, OSError, ValueError):
        return _result("PAPER_LEDGER_READ_ONLY_QUERY_FAILED")
