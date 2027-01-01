"""PR163 read-only broker evidence comparison; never a recovery or trading lease.

Both SDK paths use the caller's same sandbox client and account selection.
The legacy path checks the account list and positions; the isolated v3 path
inspects open-order pages. Neither path establishes broker-time consistency,
order status freshness, or STOP ownership. Only category-only reports escape.
"""
from __future__ import annotations

from collections.abc import Mapping

from .native_paper_readonly_probe import (
    SANDBOX, inspect_repeated_native_readonly,
)
from .native_sdk_v3_get_only import inspect_native_sdk_v3_open_orders


def compare_paper_readonly_reports(
    *, legacy: Mapping[str, object], v3: Mapping[str, object],
) -> dict[str, object]:
    """Consume only category-only diagnostics, and never promote authority."""
    issues: list[str] = []
    if legacy.get("repeat_observations") != 2 or legacy.get("repeat_count_consistency") is not True:
        issues.append("LEGACY_ACCOUNT_OBSERVATIONS_UNVERIFIED")
    if legacy.get("issues") not in (
        ["REPEATED_COUNTS_CONSISTENT_NOT_AUTHORITATIVE"],
        ["REPEATED_NONEMPTY_INVENTORY_REQUIRES_STOP_RECONCILIATION"],
    ):
        issues.append("LEGACY_ACCOUNT_READ_NOT_ESTABLISHED")

    legacy_positions = legacy.get("position_count")
    legacy_orders = legacy.get("open_order_count")
    if (type(legacy_positions) is not int or legacy_positions < 0
        or type(legacy_orders) is not int or legacy_orders < 0):
        issues.append("LEGACY_COUNTS_UNVERIFIED")

    v3_issue = v3.get("issues")
    v3_count = v3.get("order_count")
    if v3.get("cursor_chain_complete") is True:
        if (v3_issue != ("OFFLINE_V3_SOURCE_ATTESTATION_UNVERIFIED",)
            or type(v3_count) is not int or v3_count < 0):
            issues.append("V3_ORDER_OBSERVATION_UNVERIFIED")
        elif type(legacy_orders) is int and legacy_orders != v3_count:
            issues.append("LEGACY_V3_OPEN_ORDER_COUNT_MISMATCH")
        else:
            issues.append("LEGACY_V3_COUNTS_MATCH_NOT_AUTHORITATIVE")
    elif (v3_issue == ("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",)
          and v3.get("terminal_page_candidate") is True
          and v3.get("data_list_category") == "EMPTY"):
        issues.append("V3_EMPTY_TERMINAL_CANDIDATE_NOT_AUTHORITATIVE")
        # A missing cursor cannot establish a complete order inventory. Do
        # not compare untrusted partial totals to legacy totals as equality.
        if type(legacy_orders) is int and legacy_orders > 0:
            issues.append("LEGACY_NONEMPTY_ORDERS_WITH_V3_EMPTY_CANDIDATE")
    else:
        issues.append("V3_ORDER_OBSERVATION_UNVERIFIED")

    if type(legacy_positions) is int and legacy_positions > 0:
        issues.append("POSITION_STOP_COVERAGE_REQUIRES_BROKER_RECONCILIATION")
    if type(legacy_orders) is int and legacy_orders > 0:
        issues.append("OPEN_ORDERS_REQUIRE_STATUS_AND_OWNERSHIP_RECONCILIATION")

    return {
        "mode": "PR163_CROSS_SOURCE_READ_ONLY_COMPARISON",
        "issues": tuple(dict.fromkeys(issues)),
        "legacy_position_count": legacy_positions if type(legacy_positions) is int else None,
        "legacy_open_order_count": legacy_orders if type(legacy_orders) is int else None,
        "v3_open_order_count": v3_count if v3.get("cursor_chain_complete") is True and type(v3_count) is int else None,
        "account_inventory_authoritative": False,
        "stop_coverage_verified": False,
        "order_status_freshness_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
    }


def inspect_cross_source_sandbox_readonly(
    *, endpoint: str, environment: str, account_id: str, client: object,
) -> dict[str, object]:
    """Explicit invocation only; maximum two account observations and one v3 read."""
    if (endpoint != SANDBOX or environment != "PAPER"
        or type(account_id) is not str or not account_id.strip()):
        return compare_paper_readonly_reports(legacy={}, v3={})
    legacy = inspect_repeated_native_readonly(
        endpoint=endpoint, environment=environment, account_id=account_id,
        client=client,
    )
    # Do not make another broker request if account binding or snapshots failed.
    if (legacy.get("repeat_observations") != 2
        or legacy.get("repeat_count_consistency") is not True):
        return compare_paper_readonly_reports(legacy=legacy, v3={})
    v3 = inspect_native_sdk_v3_open_orders(
        endpoint=endpoint, environment=environment, account_id=account_id,
        trade_client=client,
    )
    return compare_paper_readonly_reports(legacy=legacy, v3=v3)
