"""Legacy SDK 2.0.14 read-only order pagination is bounded and non-authorizing."""
from app.webull.native_paper_readonly_probe import inspect_native_readonly, SANDBOX


class Accounts:
    def get_account_list(self):
        return [{"account_id": "synthetic-paper"}]
    def get_account_position(self, account_id):
        assert account_id == "synthetic-paper"
        return [{"symbol": "ABC", "quantity": "10"}]


class LegacyOrders:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []
    def get_order_open(self, account_id, page_size=None, last_client_order_id=None):
        assert account_id == "synthetic-paper"
        self.calls.append((page_size, last_client_order_id))
        return next(self.pages)


class Client:
    def __init__(self, pages):
        self.account_v2 = Accounts()
        self.order_v3 = LegacyOrders(pages)


def _check(pages, **kwargs):
    client = Client(pages)
    report = inspect_native_readonly(
        environment="PAPER", endpoint=SANDBOX,
        account_id="synthetic-paper", client=client, **kwargs,
    )
    assert report["startup_authorized"] is False
    assert report["order_mutations_authorized"] is False
    assert report["position_coverage_verified"] is False
    assert report["order_inventory_authoritative"] is False
    return report, client.order_v3.calls


def test_short_single_legacy_page_is_diagnostic_only():
    report, calls = _check([[{"client_order_id": "A"}]])
    assert calls == [(100, None)]
    assert report["issues"] == ["LEGACY_PAGINATION_OBSERVED_NOT_AUTHORITATIVE"]
    assert (report["position_count"], report["open_order_count"], report["page_count"]) == (1, 1, 1)


def test_full_legacy_page_requests_followup_with_last_id():
    first = [{"client_order_id": f"order-{i}"} for i in range(100)]
    report, calls = _check([first, [{"client_order_id": "order-100"}]])
    assert calls == [(100, None), (100, "order-99")]
    assert report["open_order_count"] == 101
    assert report["page_count"] == 2
    assert report["issues"] == ["LEGACY_PAGINATION_OBSERVED_NOT_AUTHORITATIVE"]


def test_repeated_legacy_identity_is_rejected():
    report, _ = _check([
        [{"client_order_id": "same"}, {"client_order_id": "same"}],
    ])
    assert report["issues"] == ["ORDER_IDENTITY_MISSING_OR_DUPLICATE"]


def test_legacy_page_requires_list_or_data_list():
    report, _ = _check([{"wrong": []}])
    assert report["issues"] == ["LEGACY_ORDER_PAGE_SHAPE_UNVERIFIED"]


def test_legacy_page_overflow_is_rejected():
    report, _ = _check([[{"client_order_id": str(i)} for i in range(101)]])
    assert report["issues"] == ["LEGACY_ORDER_PAGE_SHAPE_UNVERIFIED"]


def test_legacy_maximum_pages_stops_without_unbounded_reads():
    first = [{"client_order_id": f"order-{i}"} for i in range(100)]
    report, calls = _check([first], maximum_pages=1)
    assert calls == [(100, None)]
    assert report["issues"] == ["ORDER_PAGE_BOUND_EXCEEDED"]


def test_unrecognized_pagination_api_is_not_queried():
    class Unknown:
        def get_order_open(self, account_id):
            raise AssertionError("must not be called")
    client = Client([])
    client.order_v3 = Unknown()
    report = inspect_native_readonly(
        environment="PAPER", endpoint=SANDBOX,
        account_id="synthetic-paper", client=client,
    )
    assert report["issues"] == ["ORDER_PAGINATION_SDK_UPGRADE_REQUIRED"]
