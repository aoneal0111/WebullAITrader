"""The Grok research subprocess cannot block Atlas or inherit broker secrets."""
import json
from types import SimpleNamespace

import pytest

from app.asset_modules.grok_isolated_research import run_isolated_grok_research


REPORT = {
    "schema": "ATLAS_POST_TRADE_RESEARCH_V1",
    "research_only": True,
    "promotion_authorized": False,
    "grok_trading_authority": False,
    "trading_commands_generated": 0,
    "evidence_complete": True,
    "report_sha256": "a" * 64,
    "actual": {"completed_trades": 1, "realized_pnl": "5.00"},
}


def test_disabled_does_not_spawn_worker(monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("spawned"))
    value = run_isolated_grok_research(REPORT, enabled=False)
    assert value.status == "DISABLED"
    assert value.orders_authorized == 0
    assert not value.trading_affected


def test_missing_credentials_never_starts_worker(monkeypatch):
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("ATLAS_GROK_MODEL", raising=False)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("spawned"))
    value = run_isolated_grok_research(REPORT, enabled=True)
    assert value.reason == "MODEL_NOT_VERIFIED"
    assert not value.model_verified
    assert value.orders_authorized == 0


def test_worker_receives_only_minimal_env_and_never_returns_orders(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setenv("ATLAS_GROK_MODEL", "grok-test")
    monkeypatch.setenv("WEBULL_API_SECRET", "must-not-leak")
    monkeypatch.setenv("WEBULL_TRADING_ENVIRONMENT", "LIVE")
    monkeypatch.setenv("PYTHONPATH", "/untrusted")
    captured = []
    def worker(argv, **kw):
        captured.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "status": "ANALYZED",
            "research": {
                "narrative": "Review VWAP and exit timing",
                "hypotheses": ["Compare VWAP reclaim in historical replay"],
                "order": {"side": "BUY", "quantity": 100},
                "auto_promote": True,
            },
        }).encode())
    monkeypatch.setattr("subprocess.run", worker)
    value = run_isolated_grok_research(REPORT, enabled=True)
    assert value.status == "ANALYZED"
    assert set(value.research) == {"narrative", "hypotheses"}
    assert value.orders_authorized == value.strategy_changes_authorized == 0
    assert not value.trading_affected
    assert len(captured) == 1
    argv, kw = captured[0]
    assert argv[-1] == "app.asset_modules.grok_offline_worker"
    assert kw["timeout"] == 25
    assert "WEBULL_API_SECRET" not in kw["env"]
    assert "WEBULL_TRADING_ENVIRONMENT" not in kw["env"]
    assert "PYTHONPATH" not in kw["env"]
    assert kw["env"]["XAI_API_KEY"] == "test-key"


@pytest.mark.parametrize("response", [
    TimeoutError("worker hangs"),
    OSError("launch refused"),
])
def test_launch_and_timeout_fail_closed_for_research_only(monkeypatch, response):
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setenv("ATLAS_GROK_MODEL", "grok-test")
    def fail(*_args, **_kwargs):
        raise response
    monkeypatch.setattr("subprocess.run", fail)
    value = run_isolated_grok_research(REPORT, enabled=True)
    assert value.status == "UNAVAILABLE"
    assert value.reason == "ISOLATED_RESEARCH_FAILED"
    assert not value.trading_affected
    assert value.orders_authorized == value.strategy_changes_authorized == 0


def test_worker_bad_status_is_contained(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setenv("ATLAS_GROK_MODEL", "grok-test")
    monkeypatch.setattr("subprocess.run", lambda *a, **k:
                        SimpleNamespace(returncode=0, stdout=b'{"status":"UNAVAILABLE"}'))
    value = run_isolated_grok_research(REPORT, enabled=True)
    assert value.reason == "ISOLATED_RESEARCH_FAILED"


def test_incomplete_evidence_never_reaches_model(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setenv("ATLAS_GROK_MODEL", "grok-test")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("spawned"))
    value = run_isolated_grok_research(
        {**REPORT, "evidence_complete": False}, enabled=True)
    assert value.reason == "EVIDENCE_INCOMPLETE"


def test_bad_timeout_or_execution_report_not_accepted():
    with pytest.raises(ValueError, match="bounded"):
        run_isolated_grok_research(REPORT, enabled=True, timeout_seconds=0)
    with pytest.raises(ValueError, match="research-only"):
        run_isolated_grok_research(
            {**REPORT, "promotion_authorized": True}, enabled=True)
