from datetime import UTC, datetime, timedelta
import pytest

from tools.atlas_pr163_strategy_baseline import build_baseline

T0=datetime(2026,12,28,14,30,tzinfo=UTC)


def session(name, offset, family, pnl, *, identity=None):
    start=T0+timedelta(minutes=offset)
    return name,dict(execution_authorized=False,policy_changes_applied=False,trades=[
        dict(status="CLOSED",lifecycle_id=identity or name,strategy="WARRIOR_MOMENTUM",
            strategy_family=family,first_buy=start.isoformat(),
            last_sell=(start+timedelta(minutes=1)).isoformat(),
            holding_seconds=60,volume_weighted_entry="10",bought_quantity="10",net_pnl=pnl)])


def test_chronological_baseline_separates_holdout_and_untested_families():
    result=build_baseline([session("later",90,"A","-2"),session("early",0,"A","1")],
        configured_warrior_families=["A","B"])
    assert result["development_sessions"]==["early"] and result["holdout_sessions"]==["later"]
    a,b=result["strategies"]
    assert a["development"]["mean_net_return_bps"]=="100.00"
    assert a["holdout"]["mean_net_return_bps"]=="-200.00"
    assert b["development"]["closed_lifecycles"]==0
    assert b["development"]["total_recorded_net"] is None
    assert result["execution_authorized"] is False and result["policy_changes_applied"] is False


def test_single_session_with_missing_cost_is_not_out_of_sample_validation():
    result=build_baseline([session("one",0,"A",None)],configured_warrior_families=["A"])
    assert result["holdout_sessions"]==[]
    assert result["strategies"][0]["development"]["unknown_net_count"]==1
    assert result["strategies"][0]["development"]["mean_net_return_bps"] is None


def test_duplicate_and_overlapping_sessions_rejected():
    with pytest.raises(ValueError,match="DUPLICATE_LIFECYCLE"):
        build_baseline([session("one",0,"A","1",identity="same"),
            session("two",90,"A","1",identity="same")],configured_warrior_families=["A"])
    with pytest.raises(ValueError,match="OVERLAPPING"):
        build_baseline([session("one",0,"A","1"),session("two",0,"A","1")],
            configured_warrior_families=["A"])
