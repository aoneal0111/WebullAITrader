"""PR163 active campaign reads must not use a second SQLite identity snapshot."""
from datetime import datetime, timezone

from app.paper_gateway.durable_store import DurablePaperExecutionStore


def test_order_and_event_snapshots_use_one_campaign_connection(tmp_path, monkeypatch):
    path = tmp_path / "disposable-only.sqlite3"
    store = DurablePaperExecutionStore(path, account_id="paper-account")
    try:
        store.start_new_paper_campaign(
            operation_key="test-setup",
            campaign_id="test-active",
            started_at=datetime.now(timezone.utc),
        )
        assert store.orders() == ()
        assert store.events() == ()

        def forbidden_cross_connection_lookup(self):
            raise AssertionError("A separate campaign lookup can race rollover")

        # Both reads must resolve their campaign identity from their own
        # SQLite snapshot, rather than reopening it through the property.
        monkeypatch.setattr(
            DurablePaperExecutionStore,
            "active_campaign_id",
            property(forbidden_cross_connection_lookup),
        )
        assert store.orders() == ()
        assert store.events() == ()
    finally:
        store.close()


def test_read_only_campaign_snapshot_never_mutates_store(tmp_path, monkeypatch):
    path = tmp_path / "disposable-readonly.sqlite3"
    writable = DurablePaperExecutionStore(path, account_id="paper-account")
    writable.start_new_paper_campaign(
        operation_key="prepare",
        campaign_id="isolated-active",
        started_at=datetime.now(timezone.utc),
    )
    writable.close()
    before = path.read_bytes()
    inspection = DurablePaperExecutionStore(
        path, account_id="paper-account", read_only=True,
    )
    try:
        monkeypatch.setattr(
            DurablePaperExecutionStore, "active_campaign_id",
            property(lambda _: (_ for _ in ()).throw(
                AssertionError("unexpected second connection")
            )),
        )
        assert inspection.orders() == ()
        assert inspection.events() == ()
    finally:
        inspection.close()
    assert path.read_bytes() == before
