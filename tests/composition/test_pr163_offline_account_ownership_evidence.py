"""PR163 offline ownership evidence classifier: synthetic only, no broker."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.composition.paper_account_ownership_evidence import (
    compare_offline_paper_ownership,
)

NOW = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)


def _compare(**changes):
    values = dict(
        local_positions={"PMI": Decimal("25")},
        account_positions={"PMI": Decimal("25")},
        local_stops={"PMI": (("stop-a", Decimal("25")),)},
        account_stops={"PMI": (("stop-a", Decimal("25")),)},
        account_snapshot_at=NOW - timedelta(seconds=2),
        captured_at=NOW,
        provenance="ACCOUNT_READ_ONLY_EXPORT",
    )
    values.update(changes)
    return compare_offline_paper_ownership(**values)


def test_exact_synthetic_evidence_cannot_authorize_startup():
    report = _compare()
    assert report["evidence_consistent"] is True
    assert report["issues"] == ()
    assert report["authoritative_account_inventory_verified"] is False
    assert report["broker_side_protective_order_ownership_verified"] is False
    assert report["order_mutations_authorized"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False


@pytest.mark.parametrize("changes,expected", [
    ({"provenance": "LOCAL_SYNTHETIC"}, "ACCOUNT_PROVENANCE_UNVERIFIED"),
    ({"account_snapshot_at": None}, "ACCOUNT_SNAPSHOT_TIMESTAMP_MISSING"),
    ({"account_snapshot_at": NOW - timedelta(minutes=2)}, "ACCOUNT_SNAPSHOT_NOT_FRESH"),
    ({"account_snapshot_at": NOW + timedelta(seconds=2)}, "ACCOUNT_SNAPSHOT_NOT_FRESH"),
    ({"account_positions": {}}, "ACCOUNT_LOCAL_SYMBOL_SCOPE_MISMATCH"),
    ({"local_positions": {}}, "ACCOUNT_LOCAL_SYMBOL_SCOPE_MISMATCH"),
    ({"account_stops": {}}, "ACCOUNT_LOCAL_SYMBOL_SCOPE_MISMATCH"),
    ({"local_stops": {}}, "ACCOUNT_LOCAL_SYMBOL_SCOPE_MISMATCH"),
    ({"account_positions": {"PMI": Decimal("24")}}, "POSITION_QUANTITY_UNVERIFIED:PMI"),
    ({"account_stops": {"PMI": ()}}, "STOP_OWNERSHIP_UNVERIFIED:PMI"),
    ({"account_stops": {"PMI": (("different", Decimal("25")),)}}, "STOP_OWNERSHIP_UNVERIFIED:PMI"),
    ({"local_stops": {"PMI": (("stop-a", Decimal("20")),)},
      "account_stops": {"PMI": (("stop-a", Decimal("20")),)}}, "PROTECTIVE_STOP_COVERAGE_UNVERIFIED:PMI"),
    ({"local_stops": {"PMI": (("stop-a", Decimal("25")), ("stop-b", Decimal("25")))},
      "account_stops": {"PMI": (("stop-a", Decimal("25")), ("stop-b", Decimal("25")))}},
     "PROTECTIVE_STOP_COVERAGE_UNVERIFIED:PMI"),
    ({"local_positions": {"PMI": Decimal("0")},
      "account_positions": {"PMI": Decimal("0")}}, "FLAT_POSITION_HAS_WORKING_STOP:PMI"),
])
def test_offline_discrepancies_are_explicitly_blocked(changes, expected):
    report = _compare(**changes)
    assert report["evidence_consistent"] is False
    assert expected in report["issues"]
    assert report["operational_start_authorized"] is False


def test_empty_local_and_account_excerpts_do_not_authorize():
    report = _compare(
        local_positions={}, account_positions={},
        local_stops={}, account_stops={},
    )
    assert report["evidence_consistent"] is True
    assert report["operational_start_authorized"] is False


def test_invalid_quantity_fails_closed():
    report = _compare(account_positions={"PMI": "NaN"})
    assert "POSITION_QUANTITY_UNVERIFIED:PMI" in report["issues"]
    assert report["order_mutations_authorized"] is False
