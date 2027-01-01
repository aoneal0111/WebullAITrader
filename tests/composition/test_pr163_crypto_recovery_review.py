"""Stopped-wallet storage reconciliation, never starts a worker."""
import unittest
from copy import deepcopy

from tools.atlas_pr163_crypto_recovery_review import review


def snapshot():
    def order(oid, trade, side, filled, when, **other):
        return dict(order_id=oid,ft_trade_id=trade,ft_order_side=side,symbol="TEST/USD",
            status="closed", amount=filled, filled=filled, remaining="0",order_filled_date=when,**other)
    return dict(scope="READ_ONLY_CRYPTO_MONITOR_V1", independent_wallets=True,
        orders_sent=0,provider_requests=0,checked_at="2026-12-29T12:00:00+00:00",engines=[
        dict(id="wallet",label="wallet",live_trading_enabled=False,ledger_present=True,
            container_running=False,process_liveness_verified=True,open_positions=1,closed_trades=1,
            closed_lifecycle_net_usd="1", native_trade_rows=2,working_orders=0,terminal_orders=3,
            native_order_rows=3,recent_orders_complete=True,orders=[],
            holdings=[dict(id=2,pair="TEST/USD",amount="2")],
            closed=[dict(id=1,pair="TEST/USD",amount="1",close_date="2026-12-29 00:01:00",
                         close_profit_abs="1")],
            recent_orders=[
                order("one",1,"buy","1","2026-12-29 00:00:00"),
                order("two",1,"sell","1","2026-12-29 00:01:00"),
                order("three",2,"buy","2","2026-12-29 00:02:00")])])


def wallet(s):
    return s["engines"][0]


def result(s):
    return review(s)["wallets"][0]


class TestCryptoRecoveryReview(unittest.TestCase):
    def test_exact_inventory_and_no_recovery_authority(self):
        s=snapshot();before=deepcopy(s)
        r=review(s); w=r["wallets"][0]
        self.assertEqual(w["status"],"STORED_INVENTORY_RECONCILED")
        self.assertEqual(w["open_positions"],[dict(pair="TEST/USD",recorded_quantity="2",
            reconciled_fill_quantity="2",active_exit_management_verified=False)])
        self.assertFalse(r["execution_authorized"])
        self.assertFalse(r["worker_changes_authorized"])
        self.assertFalse(r["recovery_authorized"])
        self.assertFalse(w["recovery_authorized"])
        self.assertEqual(s,before)

    def test_missing_count_never_certifies_complete_history(self):
        s=snapshot();w=wallet(s)
        for k in ("terminal_orders","recent_orders_complete","native_trade_rows","native_order_rows"):
            w.pop(k)
        r=result(s)
        self.assertEqual(r["status"],"VISIBLE_HISTORY_MATCH_TOTAL_ORDER_COVERAGE_UNVERIFIED")
        self.assertTrue(r["visible_rows_reconciled"])
        self.assertFalse(r["stored_inventory_reconciled"])

    def test_truncated_or_unclassified_rows_block_storage_proof(self):
        s=snapshot();w=wallet(s);w["terminal_orders"]=4
        self.assertEqual(result(s)["status"],"TERMINAL_ORDER_HISTORY_INCOMPLETE")
        s=snapshot();wallet(s)["native_order_rows"]=4
        self.assertEqual(result(s)["status"],"UNCLASSIFIED_OR_INCOMPLETE_NATIVE_ROWS")

    def test_worker_state_and_working_orders_block_storage_proof(self):
        s=snapshot();wallet(s)["container_running"]=True
        self.assertEqual(result(s)["status"],"STOPPED_WORKER_NOT_CONFIRMED")
        s=snapshot();w=wallet(s);w["working_orders"]=1;w["orders"]=[{}]
        self.assertEqual(result(s)["status"],"WORKING_ORDERS_REQUIRE_SEPARATE_RECONCILIATION")

    def test_duplicate_or_orphan_or_symbol_conflict_never_matches(self):
        for key,value,expected in [
            ("order_id","one","ORDER_IDENTITY_CONFLICT"),
            ("ft_trade_id",99,"ORDER_TRADE_IDENTITY_MISSING"),
            ("symbol","OTHER/USD","ORDER_TRADE_SYMBOL_OR_SIDE_CONFLICT")]:
            with self.subTest(key=key):
                s=snapshot();wallet(s)["recent_orders"][2][key]=value
                self.assertEqual(result(s)["status"],expected)
                self.assertFalse(result(s)["stored_inventory_reconciled"])

    def test_quantity_and_chronology_conflicts(self):
        s=snapshot();wallet(s)["holdings"][0]["amount"]="3"
        self.assertEqual(result(s)["status"],"RECORDED_INVENTORY_MISMATCH")
        s=snapshot();wallet(s)["recent_orders"][2]["remaining"]="1"
        self.assertEqual(result(s)["status"],"ORDER_QUANTITY_MISMATCH")
        s=snapshot();wallet(s)["recent_orders"][1]["order_filled_date"]="2026-12-28 00:00:00"
        self.assertEqual(result(s)["status"],"NEGATIVE_RECORDED_INVENTORY")
        s=snapshot();wallet(s)["recent_orders"][1]["order_filled_date"]="2026-12-29 00:00:00"
        self.assertEqual(result(s)["status"],"AMBIGUOUS_MIXED_SIDE_FILL_TIME")

    def test_cancel_without_fill_does_not_create_inventory(self):
        s=snapshot();w=wallet(s)
        w["recent_orders"].append(dict(order_id="c",ft_trade_id=2,ft_order_side="sell",
            symbol="TEST/USD",status="canceled",amount="2",filled="0",remaining="2",order_filled_date=None))
        w["terminal_orders"]=4;w["native_order_rows"]=4
        self.assertEqual(result(s)["status"],"STORED_INVENTORY_RECONCILED")


if __name__=="__main__":
    unittest.main()
