"""Offline chronological coverage of exported PAPER evidence, not strategy selection.

No runtime imports, provider requests, trades, parameter changes, or simulated
counterfactual fills. Explicit cutoffs separate stored outcomes only; these
already-observed outcomes are not an independent holdout or a forward replay.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path

MAX_REPORT = 16 * 1024 * 1024
MAX_TRADES = 10000
ZERO = Decimal(0)


def _load(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT + 1)
    if len(raw) > MAX_REPORT:
        raise ValueError("REPORT_BOUND")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("REPORT_OBJECT_REQUIRED")
    return data


def _require_report(report, scope):
    if (not isinstance(report, dict) or report.get("scope") != scope or report.get("execution_authorized") is not False
            or report.get("policy_changes_applied") is not False):
        raise ValueError("OBSERVATION_ONLY_REPORT_REQUIRED")


def _number(value):
    if isinstance(value, bool):
        raise ValueError("INVALID_NUMBER")
    number = Decimal(str(value))
    if not number.is_finite() or abs(number.adjusted()) > 24:
        raise ValueError("INVALID_NUMBER")
    return number


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 80 or ("T" not in value and " " not in value):
        raise ValueError("RECORDED_DATETIME_REQUIRED")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _period(start, end, cutoff):
    if not ((start.tzinfo is None) == (end.tzinfo is None) == (cutoff.tzinfo is None)):
        raise ValueError("INCOMPATIBLE_CLOCKS")
    if end < start:
        raise ValueError("REVERSED_LIFECYCLE")
    # A close at the cutoff is not proven visible strictly before it.
    return ("BEFORE_CUTOFF" if end < cutoff else
            "AT_OR_AFTER_CUTOFF" if start >= cutoff else "CROSSES_CUTOFF")


def _stats(values):
    return dict(closed=len(values), wins=sum(p > ZERO for p in values),
                losses=sum(p < ZERO for p in values), flat=sum(p == ZERO for p in values),
                net_usd=str(sum(values, ZERO)),
                gross_win_usd=str(sum((p for p in values if p > ZERO), ZERO)),
                gross_loss_usd=str(-sum((p for p in values if p < ZERO), ZERO)))


def _period_stats(rows):
    groups = defaultdict(list)
    for period, net in rows:
        groups[period].append(net)
    return {period: _stats(groups[period]) for period in
            ("BEFORE_CUTOFF", "AT_OR_AFTER_CUTOFF", "CROSSES_CUTOFF", "CLOCK_UNVERIFIED")}


def equity_review(reports, cutoff):
    seen = {}
    excluded = Counter()
    for report in reports:
        _require_report(report, "CONTROLLED_NATIVE_STRATEGY_REVIEW_V1")
        trades = report["trades"]
        if not isinstance(trades, list) or len(trades) > MAX_TRADES:
            raise ValueError("TRADE_BOUND")
        for trade in trades:
            if not isinstance(trade, dict):
                raise ValueError("TRADE_OBJECT_REQUIRED")
            if (trade.get("status") != "CLOSED"
                    or (trade.get("inventory_replay") or {}).get("status") != "VERIFIED_CLOSED_INVENTORY"):
                excluded["UNVERIFIED_CLOSED_INVENTORY"] += 1
                continue
            lid = trade["lifecycle_id"]
            if not isinstance(lid, str) or not lid or lid.startswith("UNATTRIBUTED:"):
                raise ValueError("LIFECYCLE_IDENTITY_REQUIRED")
            qty = _number(trade["bought_quantity"])
            if qty <= ZERO or qty != _number(trade["sold_quantity"]):
                raise ValueError("INCONSISTENT_CLOSED_INVENTORY")
            start, end = _timestamp(trade["first_buy"]), _timestamp(trade["last_sell"])
            if start.tzinfo is None or end.tzinfo is None:
                raise ValueError("EQUITY_UTC_CLOCK_REQUIRED")
            period = _period(start, end, cutoff)
            net = _number(trade["net_pnl"])
            identity = (trade["symbol"], trade["strategy"], trade["strategy_family"], start, end,
                        qty, net, trade.get("exit_reference_replay_status", "UNREPORTED"))
            if lid in seen:
                if seen[lid][0] != identity:
                    raise ValueError("CONFLICTING_LIFECYCLE_REPORTS")
                excluded["DUPLICATE_REPORT_LIFECYCLE"] += 1
                continue
            seen[lid] = (identity, period)
            if len(seen) > MAX_TRADES:
                raise ValueError("TRADE_BOUND")
    by_family = defaultdict(list)
    periods = []
    reference_statuses = Counter()
    for identity, period in seen.values():
        _, owner, family, _, _, _, net, replay = identity
        periods.append((period, net))
        by_family[(owner, family)].append((period, net))
        reference_statuses[replay] += 1
    return dict(closed_summary=_stats([n for _, n in periods]), periods=_period_stats(periods),
                excluded_observations=dict(excluded), recorded_exit_reference_statuses=dict(reference_statuses),
                families=[dict(owner=owner, family=family, periods=_period_stats(rows))
                          for (owner, family), rows in sorted(by_family.items())],
                replay_status="RECORDED_REFERENCE_REVIEW_ONLY_RAW_CAUSAL_JOURNALS_REQUIRED")


def crypto_review(report, cutoff):
    _require_report(report, "OFFLINE_LOCAL_CRYPTO_LEDGER_REVIEW_V1")
    wallets = report["wallets"]
    if not isinstance(wallets, list) or len(wallets) > 32:
        raise ValueError("WALLET_BOUND")
    results, labels = [], set()
    for wallet in wallets:
        if not isinstance(wallet, dict):
            raise ValueError("WALLET_OBJECT_REQUIRED")
        label = wallet["label"]
        if not isinstance(label, str) or not label or label in labels:
            raise ValueError("WALLET_IDENTITY_AMBIGUOUS")
        labels.add(label)
        if wallet["ledger_status"] != "MATCHES_MONITOR_AGGREGATE":
            results.append(dict(label=label, status="LEDGER_UNVERIFIED"))
            continue
        ledger = wallet["ledger"]
        trades = ledger["closed_trades"]
        if not isinstance(trades, list) or len(trades) > MAX_TRADES:
            raise ValueError("TRADE_BOUND")
        rows, ids = [], set()
        for trade in trades:
            if not isinstance(trade, dict):
                raise ValueError("TRADE_OBJECT_REQUIRED")
            tid = trade["id"]
            if type(tid) is not int or tid in ids:
                raise ValueError("TRADE_IDENTITY_AMBIGUOUS")
            ids.add(tid)
            net = _number(trade["net_usd"])
            evidence = trade.get("learning_evidence") or {}
            try:
                period = _period(_timestamp(evidence.get("open_date")),
                                 _timestamp(trade.get("close_date")), cutoff)
            except (ValueError, TypeError):
                period = "CLOCK_UNVERIFIED"
            rows.append((period, net))
        summary = _stats([n for _, n in rows])
        saved = ledger["closed_summary"]
        if any(_number(saved[key]) != _number(value) for key, value in summary.items()):
            raise ValueError("CLOSED_LEDGER_AGGREGATE_MISMATCH")
        results.append(dict(label=label, status="RECORDED_LEDGER_MATCH",
                            closed_summary=summary, periods=_period_stats(rows),
                            open_positions=ledger["open_positions"],
                            replay_status="RAW_CAUSAL_CANDLE_QUOTE_AND_SIGNAL_HISTORY_REQUIRED"))
    return results


def review(equity_reports, crypto_report, *, equity_cutoff, crypto_cutoff):
    if not isinstance(equity_reports, (list, tuple)) or not 1 <= len(equity_reports) <= 32:
        raise ValueError("EQUITY_REPORT_BOUND")
    equity_at, crypto_at = _timestamp(equity_cutoff), _timestamp(crypto_cutoff)
    if equity_at.tzinfo is None:
        raise ValueError("EQUITY_CUTOFF_TIMEZONE_REQUIRED")
    return dict(scope="OFFLINE_REPLAY_EVIDENCE_COVERAGE_V1",
                equity_cutoff=equity_at.isoformat(), crypto_cutoff=crypto_at.isoformat(),
                equity=equity_review(equity_reports, equity_at),
                crypto_wallets=crypto_review(crypto_report, crypto_at),
                counterfactual_replay_performed=False, independent_holdout_validated=False,
                execution_authorized=False, policy_changes_applied=False,
                note="Stored closed outcomes only. Cross-cutoff and unverified-clock lifecycles are "
                     "reported separately, not included in either period. No strategy or parameters "
                     "are chosen. Stored rates and reference marks do not establish executable fills.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--equity", type=Path, action="append", required=True)
    parser.add_argument("--crypto", type=Path, required=True)
    parser.add_argument("--equity-cutoff", required=True)
    parser.add_argument("--crypto-cutoff", required=True)
    args = parser.parse_args()
    try:
        result = review([_load(p) for p in args.equity], _load(args.crypto),
                        equity_cutoff=args.equity_cutoff, crypto_cutoff=args.crypto_cutoff)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        print("REPLAY_EVIDENCE_UNVERIFIED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
