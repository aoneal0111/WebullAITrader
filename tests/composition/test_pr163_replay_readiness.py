"""Synthetic reporting/replay fixtures; no gateway, worker or provider access."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import unittest

from tools.atlas_pr163_replay_readiness import review
from tools.atlas_pr163_position_exit_replay import (
    consider_position_snapshot, observe_replay_quote, finish_replay,
)

AT = datetime(2026, 12, 29, tzinfo=UTC)


def stamp(ms):
    return (AT + timedelta(milliseconds=ms)).isoformat()


def equity(*trades):
    return dict(scope="CONTROLLED_NATIVE_STRATEGY_REVIEW_V1", execution_authorized=False,
                policy_changes_applied=False, trades=list(trades))


def trade(lid, start, end, pnl="1"):
    return dict(lifecycle_id=lid, symbol="TEST", strategy="WARRIOR_MOMENTUM",
                strategy_family="TEST_FAMILY", status="CLOSED",
                inventory_replay={"status":"VERIFIED_CLOSED_INVENTORY"},
                bought_quantity="1", sold_quantity="1", net_pnl=pnl,
                first_buy=stamp(start), last_sell=stamp(end),
                exit_reference_replay_status="NO_QUALIFYING_PROPOSAL")


def crypto():
    return dict(scope="OFFLINE_LOCAL_CRYPTO_LEDGER_REVIEW_V1", execution_authorized=False,
                policy_changes_applied=False, wallets=[dict(label="wallet", ledger_status="MATCHES_MONITOR_AGGREGATE",
                ledger=dict(closed_summary=dict(closed=2, wins=1, losses=1, flat=0,
                     net_usd="-1", gross_win_usd="1", gross_loss_usd="2"), open_positions=1,
                     closed_trades=[dict(id=1, net_usd="1", close_date="2026-12-01 23:00:00",
                         learning_evidence={"open_date":"2026-11-30 22:00:00"}),
                         dict(id=2, net_usd="-2", close_date="2026-12-01 23:00:00",
                              learning_evidence={})]))])


def batch(equity_reports, ledger=None):
    return review(equity_reports, crypto() if ledger is None else ledger,
                  equity_cutoff=AT.isoformat(), crypto_cutoff="2026-12-01T00:00:00")


class TestReplayEvidence(unittest.TestCase):
    def test_cutoff_deduplication_and_open_exclusion(self):
        a = trade("a", -200, -100)
        b = trade("b", -100, 0, "-2")
        c = trade("c", 0, 100, "3")
        invalid = trade("open", 0, 200)
        invalid["status"] = "OPEN"
        result = batch([equity(a,b,c,invalid), equity(a)])
        e = result["equity"]
        self.assertEqual(e["closed_summary"]["net_usd"], "2")
        self.assertEqual(e["periods"]["BEFORE_CUTOFF"]["closed"], 1)
        self.assertEqual(e["periods"]["CROSSES_CUTOFF"]["closed"], 1)
        self.assertEqual(e["periods"]["AT_OR_AFTER_CUTOFF"]["closed"], 1)
        self.assertEqual(e["excluded_observations"],
                         {"UNVERIFIED_CLOSED_INVENTORY":1,"DUPLICATE_REPORT_LIFECYCLE":1})
        self.assertFalse(result["independent_holdout_validated"])
        self.assertFalse(result["counterfactual_replay_performed"])
        self.assertFalse(result["execution_authorized"])

    def test_conflicting_report_rejected(self):
        with self.assertRaisesRegex(ValueError, "CONFLICTING_LIFECYCLE_REPORTS"):
            batch([equity(trade("a",-200,-100)),equity(trade("a",-200,-100,"2"))])

    def test_invalid_inventory_and_execution_scope_rejected(self):
        row = trade("a", -200, -100)
        row["sold_quantity"] = "0.5"
        with self.assertRaisesRegex(ValueError, "INCONSISTENT_CLOSED_INVENTORY"):
            batch([equity(row)])
        with self.assertRaisesRegex(ValueError, "OBSERVATION_ONLY_REPORT_REQUIRED"):
            batch([{**equity(), "execution_authorized":True}])

    def test_crypto_cross_cutoff_and_missing_clock_are_not_holdout(self):
        wallet = batch([equity()])["crypto_wallets"][0]
        self.assertEqual(wallet["closed_summary"]["net_usd"], "-1")
        self.assertEqual(wallet["periods"]["CROSSES_CUTOFF"]["closed"], 1)
        self.assertEqual(wallet["periods"]["CLOCK_UNVERIFIED"]["closed"], 1)
        self.assertEqual(wallet["periods"]["AT_OR_AFTER_CUTOFF"]["closed"], 0)
        self.assertEqual(wallet["open_positions"], 1)

    def test_ledger_inconsistency_and_duplicate_id_rejected(self):
        native = crypto()
        native["wallets"][0]["ledger"]["closed_summary"]["net_usd"] = "0"
        with self.assertRaisesRegex(ValueError, "CLOSED_LEDGER_AGGREGATE_MISMATCH"):
            batch([equity()], native)
        native = crypto()
        native["wallets"][0]["ledger"]["closed_trades"][1]["id"] = 1
        with self.assertRaisesRegex(ValueError, "TRADE_IDENTITY_AMBIGUOUS"):
            batch([equity()], native)

    def test_incompatible_clock_excluded(self):
        native = crypto()
        native["wallets"][0]["ledger"]["closed_trades"][0]["learning_evidence"]["open_date"] += "+00:00"
        result = batch([equity()], native)
        self.assertEqual(result["crypto_wallets"][0]["periods"]["CLOCK_UNVERIFIED"]["closed"], 2)


class TestReferenceReplayFixtures(unittest.TestCase):
    def test_existing_reference_replay_freezes_earliest_and_rejects_ambiguity(self):
        row = dict(lifecycle_id="QUICK_SCALPER|TEST|x", symbol="TEST",status="CLOSED",
            entry_fill_count=1,exit_fill_count=1,bought_quantity="10",sold_quantity="10",
            volume_weighted_entry="10",volume_weighted_exit="10",
            first_buy=stamp(10),last_sell=stamp(150),evidence={})
        def snapshot(ms, family, stop):
            return dict(policy="POSITION_STRATEGY_OBSERVATION_V1",authority="OBSERVATION_ONLY",
                lifecycle_id=row["lifecycle_id"],symbol="TEST",cutoff=stamp(ms),
                confirmed_quantity=10,average_entry="10",existing_stop="9.90",
                bid="10.20",ask="10.21",quote_fresh=True,
                finding="TIGHTER_STRUCTURE_OBSERVED",original_invalidation_observed=False,
                current_structures=[dict(strategy=family,episode="test",state="DETECTED",
                    structural_stop=stop,trigger="10.10",bid_confirmed=True,
                    tighter_structure_observed=True)],detector_coverage=[])
        consider_position_snapshot(row, snapshot(80,"LATER","10.08"))
        consider_position_snapshot(row, snapshot(20,"EARLIER","10.05"))
        for ms, bid in [(100,"9.99"),(20,"9.95"),(15,"9.90"),(60,"10.04"),
                        (150,"9.90"),(160,"9.80"),(45,"10.15")]:
            observe_replay_quote(row, AT+timedelta(milliseconds=ms),D(bid),D(bid)+D(".01"))
        finish_replay(row)
        replay=row["evidence"]["exit_reference_replay"]
        self.assertEqual(replay["proposal"]["reference"], "10.05")
        self.assertEqual(replay["first_crossing"]["source_timestamp"],stamp(60))
        self.assertEqual(replay["scope"],"SOURCE_TIME_PRICE_MARKS_ONLY_NOT_EXECUTABLE_FILLS")
        observe_replay_quote(row,AT+timedelta(milliseconds=60),D("10.03"),D("10.04"))
        finish_replay(row)
        self.assertEqual(row["exit_reference_replay_status"],"AMBIGUOUS_FIRST_CROSSING")


if __name__ == "__main__":
    unittest.main()
