"""Opt-in bounded OS-process boundary for completed-session Grok analysis.

Not imported by desktop or trading controllers. The native Atlas research
report is already complete before this worker can run. Its failures cannot
change Atlas orders, strategy settings or deterministic report output.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Mapping

from .grok_optional_research import GrokResearchOutcome

MAX_INPUT = 65536
MAX_OUTPUT = 16384
DEFAULT_TIMEOUT_SECONDS = 25


def run_isolated_grok_research(
    report: Mapping[str, object],
    *,
    enabled: bool,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> GrokResearchOutcome:
    """Launch a separate post-session analyst, never on an Atlas runtime thread.

    Deliberately pass through only model-specific credentials and OS process
    essentials; all Webull/broker keys, trading toggles, Python injection
    variables and operational paths are absent from the child environment.
    """
    if type(enabled) is not bool or not 1 <= timeout_seconds <= 30:
        raise ValueError("bounded explicit optional research settings required")
    if (not isinstance(report, Mapping)
            or report.get("research_only") is not True
            or report.get("promotion_authorized") is not False):
        raise ValueError("research-only input required")
    if not enabled:
        return GrokResearchOutcome("DISABLED", False, False, 0, 0)
    if report.get("evidence_complete") is not True:
        return GrokResearchOutcome(
            "UNAVAILABLE", False, False, 0, 0, reason="EVIDENCE_INCOMPLETE",
        )
    key = os.environ.get("XAI_API_KEY", "").strip()
    model = os.environ.get("ATLAS_GROK_MODEL", "").strip()
    if not key or not model:
        return GrokResearchOutcome(
            "UNAVAILABLE", False, False, 0, 0, reason="MODEL_NOT_VERIFIED",
        )
    payload = json.dumps(dict(report), sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("utf-8")
    if len(payload) > MAX_INPUT:
        return GrokResearchOutcome(
            "UNAVAILABLE", False, False, 0, 0, reason="RESEARCH_INPUT_BOUND",
        )
    # Explicit allowlist prevents the analyst inheriting trading credentials,
    # operator configuration flags, or arbitrary PYTHONPATH/PYTHONSTARTUP.
    child_env = {"XAI_API_KEY": key, "ATLAS_GROK_MODEL": model,
                 "PYTHONIOENCODING": "utf-8"}
    for name in ("PATH", "SYSTEMROOT", "WINDIR", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        if name in os.environ:
            child_env[name] = os.environ[name]
    try:
        result = subprocess.run(
            [sys.executable, "-m", "app.asset_modules.grok_offline_worker"],
            input=payload, capture_output=True, check=False,
            timeout=timeout_seconds, env=child_env,
            cwd=str(Path(__file__).resolve().parents[2]),
        )
        if result.returncode != 0 or len(result.stdout) > MAX_OUTPUT:
            raise ValueError("WORKER_FAILED")
        body = json.loads(result.stdout)
        if not isinstance(body, dict) or body.get("status") != "ANALYZED":
            raise ValueError("WORKER_UNAVAILABLE")
        from .grok_optional_research import optional_grok_research
        outcome = optional_grok_research(
            report, enabled=True, provider_verified=True,
            analyze=lambda _: body.get("research"),
        )
        if outcome.status != "ANALYZED":
            raise ValueError("WORKER_INVALID_OUTPUT")
        return outcome
    except Exception:
        # Timeouts, worker crashes, malformed provider output and OS errors
        # are always research-only. No raw stdout/stderr/exception is logged.
        return GrokResearchOutcome(
            "UNAVAILABLE", False, False, 0, 0, reason="ISOLATED_RESEARCH_FAILED",
        )
