"""Causal pre-submission displayed-depth diagnostics for closed local PAPER.

This is a quantity comparison, not an execution model. No synthetic fills,
returns, order changes, or authority. A quote observed before order creation
does not establish that the strategy consumed it or that depth will persist.
"""
from datetime import timedelta
from decimal import Decimal as D, ROUND_FLOOR
from collections import Counter

from tools.atlas_pr163_scalper_fill_audit import _stamp

MAX_SOURCE_AGE = timedelta(seconds=2)
ZERO = D(0)


def init_entry_depth(order):
    return dict(
        scope="PRE_CREATION_DISPLAYED_DEPTH_SHADOW_ONLY",
        max_source_age_seconds=MAX_SOURCE_AGE.total_seconds(),
        order_created_at=order["created_at"],
        status="NO_CAUSALLY_RECEIVED_FRESH_QUOTE",
        latest_quote=None,
        conflicting_source_timestamp=False,
        missing_or_invalid_receipt_events=0,
        receipt_not_before_creation_events=0,
    )


def _size(value):
    try:
        number = D(str(value))
        if number.is_finite() and number >= ZERO:
            return str(number)
    except (ValueError, TypeError, ArithmeticError):
        pass
    return None


def observe_entry_depth(order, at, quote, received_timestamp):
    """Only strictly earlier provider and receipt timestamps can qualify.

    Use the newest causal source timestamp. Do not fall back to older depth
    when that quote lacks size. Conflicting same-source-time book snapshots
    have no provable order and cannot establish a cap.
    """
    cutoff = _stamp(order["created_at"])
    if not cutoff - MAX_SOURCE_AGE <= at < cutoff:
        return
    evidence = order["entry_depth_review"]
    try:
        received = _stamp(received_timestamp)
        if received < at:
            raise ValueError("receipt precedes source")
    except (TypeError, ValueError, ArithmeticError):
        evidence["missing_or_invalid_receipt_events"] += 1
        return
    if received >= cutoff:
        evidence["receipt_not_before_creation_events"] += 1
        return
    candidate = dict(source_timestamp=at.isoformat(), received_timestamp=received.isoformat(),
                     age_at_creation_ms=round((cutoff-at).total_seconds()*1000, 3),
                     bid=str(D(str(quote["bid"]))), ask=str(D(str(quote["ask"]))),
                     bid_size=_size(quote.get("bid_size")), ask_size=_size(quote.get("ask_size")))
    previous = evidence["latest_quote"]
    if previous is None or at > _stamp(previous["source_timestamp"]):
        evidence["latest_quote"] = candidate
        evidence["conflicting_source_timestamp"] = False
    elif at == _stamp(previous["source_timestamp"]):
        def book(item):
            return tuple(None if item[k] is None else D(item[k])
                         for k in ("bid", "ask", "bid_size", "ask_size"))
        if book(candidate) != book(previous):
            evidence["conflicting_source_timestamp"] = True
        elif received < _stamp(previous["received_timestamp"]):
            evidence["latest_quote"] = candidate


def finish_entry_depth(order):
    evidence = order["entry_depth_review"]
    quote = evidence["latest_quote"]
    # The persisted request may have been updated after creation. It is
    # deliberately labeled recorded quantity, not original decision quantity.
    evidence["recorded_request_quantity"] = order["quantity"]
    evidence["recorded_filled_quantity"] = order["filled_quantity"]
    if quote is None:
        return
    if evidence["conflicting_source_timestamp"]:
        evidence["status"] = "AMBIGUOUS_LATEST_SOURCE_TIMESTAMP"
        return
    if quote["bid_size"] is None or quote["ask_size"] is None:
        evidence["status"] = "LATEST_QUOTE_SIZE_UNAVAILABLE"
        return
    try:
        requested = D(order["quantity"])
        if not requested.is_finite() or requested <= ZERO:
            raise ValueError("invalid recorded quantity")
    except (TypeError, ValueError, ArithmeticError):
        evidence["status"] = "INVALID_RECORDED_REQUEST_QUANTITY"
        return
    displayed = min(D(quote["bid_size"]), D(quote["ask_size"]))
    evidence.update(
        status="OBSERVED_DISPLAYED_DEPTH",
        recorded_quantity_exceeds_displayed_bid=requested > D(quote["bid_size"]),
        recorded_quantity_exceeds_displayed_ask=requested > D(quote["ask_size"]),
        shadow_quantity_at_full_displayed_book=str(min(requested, displayed.to_integral_value(rounding=ROUND_FLOOR))),
        shadow_quantity_at_half_displayed_book=str(min(requested, (displayed / 2).to_integral_value(rounding=ROUND_FLOOR))),
    )


def summarize_entry_depth(rows):
    statuses = Counter()
    exceeds_bid = exceeds_ask = 0
    for row in rows:
        for order in row["entry_risk_evidence"]:
            evidence = order["entry_depth_review"]
            statuses[evidence["status"]] += 1
            exceeds_bid += int(evidence.get("recorded_quantity_exceeds_displayed_bid", False))
            exceeds_ask += int(evidence.get("recorded_quantity_exceeds_displayed_ask", False))
    return dict(scope="FILLED_BUY_ORDERS_SHADOW_ONLY", statuses=dict(statuses),
                orders_exceeding_observed_bid_size=exceeds_bid,
                orders_exceeding_observed_ask_size=exceeds_ask,
                operating_quantity_changed=False,
                note="Two-second source-age window; strict source and receipt cutoff. "
                     "Full and half displayed book quantities are sensitivity checks, not recommended limits, "
                     "available execution capacity or estimated profit. Recorded requests can include replacements.")
