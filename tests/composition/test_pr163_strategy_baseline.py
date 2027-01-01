"""Offline chronological evidence checks, independent of trading runtime."""
from datetime import UTC, datetime, timedelta
import unittest

from tools.atlas_pr163_strategy_baseline import build_baseline

T0=datetime(2026,12,28,14,30,tzinfo=UTC)


def session(name, offset, family, pnl, *, identity=None, owner="WARRIOR_MOMENTUM",
            inventory_status="VERIFIED_CLOSED_INVENTORY", catalog=()):
    start=T0+timedelta(minutes=offset)
    return name,dict(execution_authorized=False,policy_changes_applied=False,
        strategy_baseline=dict(families=[
            dict(owner=owner, family=family, listed_in_recorded_config=True)
            for owner,family in catalog]),
        trades=[dict(status="CLOSED",lifecycle_id=identity or name,strategy=owner,
            strategy_family=family,first_buy=start.isoformat(),
            last_sell=(start+timedelta(minutes=1)).isoformat(),
            holding_seconds=60,volume_weighted_entry="10",bought_quantity="10",net_pnl=pnl,
            inventory_replay=dict(status=inventory_status))])


class TestStrategyBaseline(unittest.TestCase):
    def test_chronological_baseline_separates_holdout_and_untested_families(self):
        result=build_baseline([session("later",90,"A","-2"),session("early",0,"A","1")],
            configured_warrior_families=["A","B"])
        self.assertEqual(result["development_sessions"], ["early"])
        self.assertEqual(result["holdout_sessions"], ["later"])
        a,b=result["strategies"]
        self.assertEqual(a["development"]["mean_net_return_bps"], "100.00")
        self.assertEqual(a["holdout"]["mean_net_return_bps"], "-200.00")
        self.assertEqual(b["development"]["closed_lifecycles"], 0)
        self.assertIsNone(b["development"]["total_recorded_net"])
        self.assertIs(result["execution_authorized"], False)
        self.assertIs(result["policy_changes_applied"], False)

    def test_single_session_with_missing_cost_is_not_out_of_sample_validation(self):
        result=build_baseline([session("one",0,"A",None)],configured_warrior_families=["A"])
        self.assertEqual(result["holdout_sessions"], [])
        self.assertEqual(result["strategies"][0]["development"]["unknown_net_count"], 1)
        self.assertIsNone(result["strategies"][0]["development"]["mean_net_return_bps"])

    def test_duplicate_and_overlapping_sessions_rejected(self):
        with self.assertRaisesRegex(ValueError, "DUPLICATE_LIFECYCLE"):
            build_baseline([session("one",0,"A","1",identity="same"),
                session("two",90,"A","1",identity="same")],configured_warrior_families=["A"])
        with self.assertRaisesRegex(ValueError, "OVERLAPPING"):
            build_baseline([session("one",0,"A","1"),session("two",0,"A","1")],
                configured_warrior_families=["A"])

    def test_catalog_includes_untraded_families_for_every_recorded_owner(self):
        older=session("early",0,"A","1",catalog=[
            ("WARRIOR_MOMENTUM","A"),("QUICK_SCALPER","A")])
        newer=session("later",90,"A","2",catalog=[
            ("WARRIOR_MOMENTUM","A"),("QUICK_SCALPER","B")])
        result=build_baseline([older,newer])
        self.assertEqual(result["configured_families_by_owner"],
                         {"QUICK_SCALPER":2,"WARRIOR_MOMENTUM":1})
        rows={(row["strategy"],row["family"]):row for row in result["strategies"]}
        self.assertEqual(len(rows),3)
        for family in ("A","B"):
            row=rows["QUICK_SCALPER",family]
            self.assertTrue(row["listed_in_recorded_config"])
            self.assertEqual(row["development"]["closed_lifecycles"],0)
            self.assertIsNone(row["holdout"]["total_recorded_net"])

    def test_unverified_closed_inventory_does_not_enter_metrics_or_move_holdout(self):
        first=session("early",0,"A","1")
        later=session("later",90,"A","1000",inventory_status="AMBIGUOUS_MIXED_SIDE_FILL_TIMESTAMP")
        result=build_baseline([first,later],configured_warrior_families=["A"])
        self.assertEqual(result["development_sessions"],["early"])
        self.assertEqual(result["holdout_sessions"],["later"])
        self.assertEqual(result["unverified_closed_lifecycles_excluded"],1)
        self.assertEqual(result["incomplete_lifecycles_excluded"],1)
        self.assertEqual(result["strategies"][0]["development"]["total_recorded_net"],"1")
        self.assertEqual(result["strategies"][0]["holdout"]["closed_lifecycles"],0)
        self.assertIsNone(result["strategies"][0]["holdout"]["total_recorded_net"])

    def test_missing_inventory_is_excluded_and_duplicate_boundary_is_still_refused(self):
        earlier=session("early",0,"A","1000",identity="same")
        del earlier[1]["trades"][0]["inventory_replay"]
        result=build_baseline([earlier],configured_warrior_families=["A"])
        self.assertEqual(result["unverified_closed_lifecycles_excluded"],1)
        self.assertIsNone(result["strategies"][0]["development"]["total_recorded_net"])
        with self.assertRaisesRegex(ValueError, "DUPLICATE_LIFECYCLE"):
            build_baseline([earlier,session("later",90,"A","2",identity="same")])
        with self.assertRaisesRegex(ValueError, "OVERLAPPING"):
            build_baseline([earlier,session("later",0,"A","2")])
