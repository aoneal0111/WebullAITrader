"""Offline learning-evidence regressions; no runtime, broker or Docker."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tools.atlas_pr163_loss_evidence import summarize
from tools.atlas_pr163_crypto_ledger_review import _ledger


def equity(symbol, net, *, verified=True, stop_count=1, slippage="0", elapsed="0", above=False):
    return dict(symbol=symbol,lifecycle_id=symbol,strategy="WARRIOR_MOMENTUM",strategy_family="TEST",
        status="CLOSED",inventory_replay=dict(status="VERIFIED_CLOSED_INVENTORY" if verified else "AMBIGUOUS"),
        net_pnl=net,recorded_commissions="0",timing_review=dict(observed_holding_bid_above_entry=above),
        stop_liquidation=dict(stop_fill_count=stop_count,recorded_stop_slippage_usd=slippage,
            first_stop_fill_to_last_stop_fill_ms=elapsed,recorded_net_quantity_after_first_stop_timestamp="613"),
        entry_risk_evidence=[dict(order_id="one",quantity="713",filled_quantity="713",
            structural_stop_price="3.37",recorded_risk_dollars="49.91"),
            dict(order_id="replacement",quantity="713",recorded_risk_dollars="49.91")])


class TestTradeLearningEvidence(unittest.TestCase):
    def test_loss_evidence_separates_recorded_slippage_from_entry_observations(self):
        r=summarize([equity("NVA","-311.40",stop_count=9,slippage="261.49",elapsed="260695"),
                     equity("GEMI","-50.10"),equity("WIN","21.39",above=True),
                     equity("UNVERIFIED","-999",verified=False),equity("UNKNOWN",None)])
        self.assertEqual(r["outcomes"],dict(wins=1,losses=2,flat=0,unverified_or_open=1,verified_without_net=1))
        self.assertEqual(r["recorded_net_losses_usd"],"361.50")
        self.assertEqual(r["positive_recorded_stop_slippage_on_losses_usd"],"261.49")
        nva,gemi=r["losing_lifecycles"]
        self.assertIn("ADVERSE_STOP_SLIPPAGE_RECORDED",nva["evidence_flags"])
        self.assertIn("STOP_FILLS_SPAN_MULTIPLE_TIMESTAMPS",nva["evidence_flags"])
        self.assertIn("ZERO_STOP_SLIPPAGE_RECORDED",gemi["evidence_flags"])
        self.assertIn("NO_OBSERVED_HOLDING_BID_ABOVE_ENTRY",gemi["evidence_flags"])
        self.assertEqual(len(nva["recorded_entry_requests"]),2)
        self.assertIs(r["execution_authorized"],False)

    def test_missing_stop_or_quote_evidence_is_not_reported_as_zero(self):
        r=summarize([equity("UNKNOWN","-2",stop_count=0,slippage="0",above=None)])
        row=r["losing_lifecycles"][0]
        self.assertIsNone(row["recorded_stop_slippage_usd"])
        self.assertIsNone(row["observed_holding_bid_above_entry"])
        self.assertIn("STOP_SLIPPAGE_UNAVAILABLE",row["evidence_flags"])
        self.assertIn("HOLDING_QUOTE_EVIDENCE_UNAVAILABLE",row["evidence_flags"])

    def test_crypto_native_fields_and_coverage_preserve_missing_values(self):
        with TemporaryDirectory() as temp:
            path=Path(temp)/"paper.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE trades(id INTEGER,pair TEXT,is_open INTEGER,close_profit_abs REAL,"
                           "close_date TEXT,exit_reason TEXT,open_date TEXT,open_rate REAL,close_rate REAL,"
                           "amount REAL,stake_amount REAL,initial_stop_loss REAL,stop_loss REAL,"
                           "fee_open REAL,fee_close REAL,close_profit REAL,enter_tag TEXT)")
                db.executemany("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",[
                    (1,"TEST/USD",0,-3,"2026-12-29T03:00:00+00:00","stop_loss",
                     "2026-12-29T01:00:00+00:00",10,9,3,30,9.5,9.5,.001,.001,-.1,"recorded_tag"),
                    (2,"OLD/USD",0,1,"2026-12-29T04:00:00+00:00","roi",
                     "2026-12-29T02:00:00",None,None,0,None,None,0,None,None,None,None),
                    (3,"OPEN/USD",1,99,None,None,None,10,None,1,None,None,None,None,None,None,None)])
            before=path.read_bytes()
            result=_ledger(path)
            self.assertEqual(result["closed_summary"]["net_usd"],"-2.0")
            self.assertEqual(result["open_positions"],1)
            first,second=result["closed_trades"]
            self.assertEqual(first["learning_evidence"]["initial_stop_loss"],"9.5")
            self.assertEqual(first["learning_evidence"]["recorded_clock_holding_seconds"],7200)
            self.assertEqual(first["learning_evidence"]["enter_tag"],"recorded_tag")
            self.assertIsNone(second["learning_evidence"]["amount"])
            self.assertIsNone(second["learning_evidence"]["recorded_clock_holding_seconds"])
            coverage=result["learning_evidence_coverage"]["recorded_values_by_field"]
            self.assertEqual(coverage["open_rate"],1)
            self.assertEqual(coverage["recorded_clock_holding_seconds"],1)
            self.assertEqual(path.read_bytes(),before)

    def test_legacy_crypto_ledger_preserves_actual_pnl_without_inventing_entry(self):
        with TemporaryDirectory() as temp:
            path=Path(temp)/"legacy.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE trades(id INTEGER,pair TEXT,is_open INTEGER,close_profit_abs REAL,close_date TEXT,exit_reason TEXT)")
                db.execute("INSERT INTO trades VALUES(1,'TEST/USD',0,5,'legacy-date','roi')")
            result=_ledger(path)
            self.assertEqual(result["closed_summary"]["net_usd"],"5.0")
            self.assertEqual(result["learning_evidence_coverage"]["schema_fields"],[])
            self.assertTrue(all(v is None for v in result["closed_trades"][0]["learning_evidence"].values()))
