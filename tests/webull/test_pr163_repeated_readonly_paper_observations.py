"""Two-pass PAPER inventory observation cannot grant trading authority."""
from app.webull.native_paper_readonly_probe import (
    SANDBOX, inspect_repeated_native_readonly,
)


class Accounts:
    def __init__(self, quantities):
        self.quantities = iter(quantities)
        self.accounts_calls = 0
        self.positions_calls = 0

    def get_account_list(self):
        self.accounts_calls += 1
        return [{"account_id": "synthetic-paper"}]

    def get_account_position(self, account_id):
        assert account_id == "synthetic-paper"
        self.positions_calls += 1
        return [{"symbol": "ABC", "quantity": "1"}] * next(self.quantities)


class Orders:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    def get_order_open(self, account_id, page_size=None, last_client_order_id=None):
        assert account_id == "synthetic-paper"
        self.calls.append((page_size, last_client_order_id))
        return next(self.pages)


class Client:
    def __init__(self, positions, pages):
        self.account_v2 = Accounts(positions)
        self.order_v3 = Orders(pages)


def audit(client):
    result = inspect_repeated_native_readonly(
        environment="PAPER", endpoint=SANDBOX,
        account_id="synthetic-paper", client=client,
    )
    assert result["startup_authorized"] is False
    assert result["order_mutations_authorized"] is False
    assert result["position_coverage_verified"] is False
    assert result["order_inventory_authoritative"] is False
    assert result["repeat_snapshot_authoritative"] is False
    return result


def test_repeated_matching_counts_are_still_not_authoritative():
    client = Client([0, 0], [[], []])
    report = audit(client)
    assert report["issues"] == ["REPEATED_COUNTS_CONSISTENT_NOT_AUTHORITATIVE"]
    assert report["repeat_observations"] == 2
    assert report["repeat_count_consistency"] is True
    assert client.account_v2.accounts_calls == 2
    assert client.account_v2.positions_calls == 2
    assert client.order_v3.calls == [(100, None), (100, None)]


def test_repeated_position_count_change_is_visible_and_blocks_authority():
    client = Client([0, 1], [[], []])
    report = audit(client)
    assert report["issues"] == ["REPEATED_ACCOUNT_OBSERVATIONS_INCONSISTENT"]
    assert report["repeat_count_consistency"] is False
    assert report["position_count"] == 1


def test_repeated_order_count_change_is_visible_and_blocks_authority():
    client = Client([0, 0], [
        [], [{"client_order_id": "synthetic-order"}],
    ])
    report = audit(client)
    assert report["issues"] == ["REPEATED_ACCOUNT_OBSERVATIONS_INCONSISTENT"]
    assert report["repeat_count_consistency"] is False


def test_first_invalid_account_response_skips_second_observation():
    client = Client([0, 0], [{"unexpected": "response"}])
    report = audit(client)
    assert report["repeat_observations"] == 1
    assert report["repeat_count_consistency"] is False
    assert report["issues"] == ["LEGACY_ORDER_PAGE_SHAPE_UNVERIFIED"]
    assert client.account_v2.accounts_calls == 1


def test_repeat_flag_without_connection_is_inert(capsys):
    import json
    from app.webull.native_paper_readonly_probe import main
    assert main(["--repeat-readonly"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["issues"] == ["REPEAT_REQUIRES_EXPLICIT_READ_ONLY_OPT_IN"]
    assert report["startup_authorized"] is False


def test_duplicate_position_symbol_cannot_be_accepted_as_two_positions():
    client = Client([0, 0], [[], []])
    client.account_v2.get_account_position = lambda account_id: [
        {"symbol": "ABC", "quantity": "1"},
        {"symbol": "ABC", "quantity": "2"},
    ]
    report = audit(client)
    assert report["repeat_observations"] == 1
    assert report["issues"] == ["DUPLICATE_POSITION_SYMBOL"]
    assert client.order_v3.calls == []


def test_non_numeric_position_quantity_blocks_order_inventory_query():
    client = Client([0, 0], [[], []])
    client.account_v2.get_account_position = lambda account_id: [
        {"symbol": "ABC", "quantity": "NaN"},
    ]
    report = audit(client)
    assert report["issues"] == ["POSITIONS_RECORDS_UNVERIFIED"]
    assert client.order_v3.calls == []


def test_same_order_count_with_different_order_identity_is_inconsistent():
    client = Client([0, 0], [
        [{"client_order_id": "first"}],
        [{"client_order_id": "different"}],
    ])
    report = audit(client)
    assert report["issues"] == ["REPEATED_ACCOUNT_OBSERVATIONS_INCONSISTENT"]
    assert report["repeat_count_consistency"] is False
    assert report["open_order_count"] == 1
    assert "first" not in repr(report)
    assert "different" not in repr(report)


def test_same_position_count_with_changed_quantity_is_inconsistent():
    client = Client([1, 1], [[], []])
    quantities = iter(("4", "6"))
    client.account_v2.get_account_position = lambda account_id: [
        {"symbol": "ABC", "quantity": next(quantities)},
    ]
    report = audit(client)
    assert report["issues"] == ["REPEATED_ACCOUNT_OBSERVATIONS_INCONSISTENT"]
    assert report["repeat_count_consistency"] is False
    assert report["position_count"] == 1


def test_same_order_identity_with_changed_stop_geometry_is_inconsistent():
    client = Client([0, 0], [
        [{"client_order_id": "same", "stop_price": "3.5"}],
        [{"client_order_id": "same", "stop_price": "3.6"}],
    ])
    report = audit(client)
    assert report["issues"] == ["REPEATED_ACCOUNT_OBSERVATIONS_INCONSISTENT"]
    assert report["repeat_count_consistency"] is False


def test_stable_nonempty_positions_require_protective_stop_reconciliation():
    client = Client([1, 1], [[], []])
    report = audit(client)
    assert report["issues"] == [
        "REPEATED_NONEMPTY_INVENTORY_REQUIRES_STOP_RECONCILIATION"
    ]
    assert report["repeat_count_consistency"] is True
    assert report["position_count"] == 1


def test_stable_nonempty_orders_require_broker_ownership_reconciliation():
    client = Client([0, 0], [
        [{"client_order_id": "unreconciled-order"}],
        [{"client_order_id": "unreconciled-order"}],
    ])
    report = audit(client)
    assert report["issues"] == [
        "REPEATED_NONEMPTY_INVENTORY_REQUIRES_STOP_RECONCILIATION"
    ]
    assert report["repeat_count_consistency"] is True
    assert report["open_order_count"] == 1
    assert "unreconciled-order" not in repr(report)


def test_explicit_wrong_account_position_blocks_order_get():
    client = Client([0, 0], [[], []])
    client.account_v2.get_account_position = lambda account_id: [
        {"symbol": "ABC", "quantity": "1", "account_id": "other-paper"},
    ]
    report = audit(client)
    assert report["issues"] == ["POSITION_ACCOUNT_BINDING_MISMATCH"]
    assert report["repeat_observations"] == 1
    assert client.order_v3.calls == []


def test_explicit_wrong_account_order_blocks_second_read():
    client = Client([0, 0], [[{
        "client_order_id": "foreign-order", "account_id": "other-paper",
    }]])
    report = audit(client)
    assert report["issues"] == ["ORDER_ACCOUNT_BINDING_MISMATCH"]
    assert report["repeat_observations"] == 1
    assert client.account_v2.accounts_calls == 1
    assert "other-paper" not in repr(report)


def test_matching_explicit_order_account_still_non_authoritative():
    client = Client([0, 0], [
        [{"client_order_id": "same", "account_id": "synthetic-paper"}],
        [{"client_order_id": "same", "account_id": "synthetic-paper"}],
    ])
    report = audit(client)
    assert report["issues"] == [
        "REPEATED_NONEMPTY_INVENTORY_REQUIRES_STOP_RECONCILIATION"
    ]
    assert report["order_inventory_authoritative"] is False
