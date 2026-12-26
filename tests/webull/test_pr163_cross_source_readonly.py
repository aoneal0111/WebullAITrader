"""Cross-source PAPER observations stay non-authoritative (offline fixtures)."""
from app.webull.pr163_cross_source_readonly import (
    compare_paper_readonly_reports, inspect_cross_source_sandbox_readonly,
)


def legacy(positions=0, orders=0):
    return {
        "issues": (["REPEATED_NONEMPTY_INVENTORY_REQUIRES_STOP_RECONCILIATION"]
                   if positions or orders
                   else ["REPEATED_COUNTS_CONSISTENT_NOT_AUTHORITATIVE"]),
        "repeat_observations": 2,
        "repeat_count_consistency": True,
        "position_count": positions,
        "open_order_count": orders,
    }


def complete_v3(count):
    return {
        "issues": ("OFFLINE_V3_SOURCE_ATTESTATION_UNVERIFIED",),
        "cursor_chain_complete": True,
        "order_count": count,
    }


def terminal_candidate():
    return {
        "issues": ("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",),
        "cursor_chain_complete": False,
        "terminal_page_candidate": True,
        "data_list_category": "EMPTY",
        "order_count": 0,
    }


def check(result):
    assert result["operational_start_authorized"] is False
    assert result["paper_entries_authorized"] is False
    assert result["order_mutations_authorized"] is False
    assert result["account_inventory_authoritative"] is False
    assert result["stop_coverage_verified"] is False
    assert result["order_status_freshness_verified"] is False
    return result


def test_matching_empty_counts_never_grant_readiness():
    report = check(compare_paper_readonly_reports(legacy=legacy(), v3=complete_v3(0)))
    assert report["issues"] == ("LEGACY_V3_COUNTS_MATCH_NOT_AUTHORITATIVE",)


def test_v3_cursorless_empty_matches_not_assumed_complete():
    report = check(compare_paper_readonly_reports(
        legacy=legacy(), v3=terminal_candidate()))
    assert report["issues"] == ("V3_EMPTY_TERMINAL_CANDIDATE_NOT_AUTHORITATIVE",)
    assert report["v3_open_order_count"] is None


def test_legacy_order_inventory_disagrees_with_empty_candidate():
    report = check(compare_paper_readonly_reports(
        legacy=legacy(orders=3), v3=terminal_candidate()))
    assert "LEGACY_NONEMPTY_ORDERS_WITH_V3_EMPTY_CANDIDATE" in report["issues"]
    assert "OPEN_ORDERS_REQUIRE_STATUS_AND_OWNERSHIP_RECONCILIATION" in report["issues"]


def test_count_mismatch_detected_only_for_explicitly_completed_chain():
    report = check(compare_paper_readonly_reports(
        legacy=legacy(orders=3), v3=complete_v3(2)))
    assert "LEGACY_V3_OPEN_ORDER_COUNT_MISMATCH" in report["issues"]


def test_position_requires_stop_coverage_regardless_of_order_counts():
    report = check(compare_paper_readonly_reports(
        legacy=legacy(positions=1), v3=complete_v3(0)))
    assert "POSITION_STOP_COVERAGE_REQUIRES_BROKER_RECONCILIATION" in report["issues"]


def test_broken_legacy_repeated_read_is_not_compared_as_authoritative():
    report = check(compare_paper_readonly_reports(
        legacy={**legacy(), "repeat_count_consistency": False}, v3=complete_v3(0)))
    assert "LEGACY_ACCOUNT_OBSERVATIONS_UNVERIFIED" in report["issues"]


def test_invalid_sandbox_scope_does_not_call_client():
    class NoCalls:
        def __getattr__(self, name):
            raise AssertionError("No network method may be accessed")
    report = check(inspect_cross_source_sandbox_readonly(
        endpoint="https://api.webull.com",
        environment="PAPER",
        account_id="synthetic-paper", client=NoCalls(),
    ))
    assert "LEGACY_ACCOUNT_OBSERVATIONS_UNVERIFIED" in report["issues"]


def test_failed_account_binding_skips_v3_get():
    class AccountV2:
        def get_account_list(self):
            return [{"account_id": "other-account"}]
        def get_account_position(self, account_id):
            raise AssertionError("position should not be queried")
    class OrderV3:
        def get_order_open(self, account_id, page_size=None, last_client_order_id=None):
            raise AssertionError("open order should not be queried")
    class Client:
        account_v2 = AccountV2()
        order_v3 = OrderV3()
    report = check(inspect_cross_source_sandbox_readonly(
        endpoint="https://api.sandbox.webull.com",
        environment="PAPER", account_id="synthetic-paper", client=Client(),
    ))
    assert "LEGACY_ACCOUNT_READ_NOT_ESTABLISHED" in report["issues"]


def test_no_operational_transport_import_of_cross_source_probe():
    from pathlib import Path
    source = Path("app/webull/pr163_cross_source_readonly.py").read_text(encoding="utf-8")
    operational = Path("app/webull/transport.py").read_text(encoding="utf-8")
    assert "pr163_cross_source_readonly" not in operational
    for forbidden in (".post(", "place_order(", "cancel_order(", "dispatch_submit("):
        assert forbidden not in source
