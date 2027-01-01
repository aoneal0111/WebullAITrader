"""Worker contract is read-only, bounded and cannot leak extra report fields."""
import json
from datetime import date

import pytest

from app.asset_modules import grok_offline_worker as worker


def report(**updates):
    value = {
        "schema": "ATLAS_POST_TRADE_RESEARCH_V1",
        "research_only": True,
        "promotion_authorized": False,
        "evidence_complete": True,
        "grok_trading_authority": False,
        "trading_commands_generated": 0,
        "session_date": "2026-12-17",
        "actual": {"realized_pnl": "5.00"},
        "trades": [{"trade_id": "test-1", "entry_timing": "LATER_THAN_OBSERVED_SIGNAL"}],
        "hidden_broker_secret": "must-not-be-sent",
    }
    value.update(updates)
    return value


def test_invalid_trade_authority_report_refused_before_request():
    with pytest.raises(ValueError, match="VERIFIED_OFFLINE"):
        worker._research_report(json.dumps(report(grok_trading_authority=True)).encode())
    with pytest.raises(ValueError, match="VERIFIED_OFFLINE"):
        worker._research_report(json.dumps(report(evidence_complete=False)).encode())
    with pytest.raises(ValueError, match="INPUT_TOO_LARGE"):
        worker._research_report(b"x" * (worker.MAX_INPUT + 1))


def test_provider_context_allowlists_only_research_data(monkeypatch):
    captured = []
    class FakeClient:
        maximum_requests = None
        role_cooldown_seconds = None
        def request(self, role, instruction, context, schema):
            captured.append((role, instruction, context, schema))
            return {"narrative": "Evidence only", "hypotheses": []}
    import app.asset_modules.grok as grok
    monkeypatch.setattr(grok, "configured_client",
                        lambda *_a, **_kw: FakeClient())
    value = worker.analyze_report(report())
    assert value["narrative"] == "Evidence only"
    role, instruction, context, schema = captured[0]
    assert role == "LEARNING"
    assert context["mode"] == "PAPER"
    assert context["purpose"] == "POST_TRADE_RESEARCH_ONLY"
    assert "hidden_broker_secret" not in json.dumps(context)
    assert set(context["research"]) == {"session_date", "actual", "trades"}
    assert "read-only" in instruction
    assert schema["additionalProperties"] is False
