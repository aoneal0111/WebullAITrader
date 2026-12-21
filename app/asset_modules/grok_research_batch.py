"""Explicit offline Atlas end-of-session research batch (never a desktop hook).

Invoke manually or from an *independent* scheduler only after immutable
session evidence has been exported. No trading database, broker connection,
operational capture, entry/exit engine, or Atlas shutdown callbacks are used.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from .grok_isolated_research import run_isolated_grok_research

MAX_REPORT_BYTES = 65536
MAX_RESULT_BYTES = 32768
EXPECTED_SCHEMA = "ATLAS_POST_TRADE_RESEARCH_V1"


def _read_frozen_report(path: Path) -> dict[str, object]:
    """Read a regular bounded JSON report, validate its deterministic digest."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("REGULAR_FROZEN_REPORT_REQUIRED")
    if path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError("REPORT_SIZE_BOUND_EXCEEDED")
    raw = path.read_bytes()
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("REPORT_SIZE_BOUND_EXCEEDED")
    report = json.loads(raw)
    if not isinstance(report, dict):
        raise ValueError("RESEARCH_REPORT_OBJECT_REQUIRED")
    digest = report.get("report_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(
        c not in "0123456789abcdef" for c in digest
    ):
        raise ValueError("REPORT_DIGEST_REQUIRED")
    original = dict(report)
    original.pop("report_sha256")
    canonical = json.dumps(
        original, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    if sha256(canonical).hexdigest() != digest:
        raise ValueError("REPORT_DIGEST_MISMATCH")
    if (report.get("schema") != EXPECTED_SCHEMA
            or report.get("research_only") is not True
            or report.get("promotion_authorized") is not False
            or report.get("grok_trading_authority") is not False
            or report.get("trading_commands_generated") != 0
            or report.get("journal_verified") is not True
            or report.get("missed_opportunity_inventory_complete") is not True
            or report.get("evidence_complete") is not True):
        raise ValueError("VERIFIED_RESEARCH_EVIDENCE_REQUIRED")
    return report


def _artifact(report: dict[str, object], *, enabled: bool) -> dict[str, object]:
    outcome = run_isolated_grok_research(report, enabled=enabled)
    return {
        "schema": "ATLAS_OPTIONAL_GROK_RESEARCH_RESULT_V1",
        "session_date": report["session_date"],
        "report_sha256": report["report_sha256"],
        "grok_status": outcome.status,
        "grok_reason": outcome.reason,
        "grok_analysis": outcome.research,
        "native_report_unchanged": True,
        "trading_affected": False,
        "orders_authorized": 0,
        "strategy_changes_authorized": 0,
        "promotion_authorized": False,
    }


def run_batch(input_report: Path, output_path: Path, *, grok_enabled: bool) -> dict[str, object]:
    """Never modify input; create one output file exclusively, no overwrites.

    The output is research evidence, not a trading configuration. A failure
    to reach Grok is an UNAVAILABLE result, not an exception to Atlas.
    """
    if not isinstance(input_report, Path) or not isinstance(output_path, Path):
        raise TypeError("explicit frozen report and independent output paths required")
    if type(grok_enabled) is not bool:
        raise TypeError("explicit optional Grok selection required")
    if output_path.is_symlink() or output_path.exists():
        raise ValueError("NEW_RESEARCH_OUTPUT_REQUIRED")
    if input_report.resolve() == output_path.resolve():
        raise ValueError("RESEARCH_INPUT_MUST_REMAIN_IMMUTABLE")
    report = _read_frozen_report(input_report)
    artifact = _artifact(report, enabled=grok_enabled)
    encoded = json.dumps(artifact, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_RESULT_BYTES:
        raise ValueError("RESEARCH_RESULT_SIZE_BOUND_EXCEEDED")
    with output_path.open("xb") as stream:
        stream.write(encoded)
        stream.write(b"\n")
    return artifact


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline, non-executing Atlas session research batch"
    )
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--grok", choices=("off", "on"), default="off")
    args = parser.parse_args(argv)
    try:
        result = run_batch(args.report, args.output, grok_enabled=args.grok == "on")
    except Exception:
        # Never print arbitrary paths, filesystem content, API credentials,
        # exception messages, or provider responses.
        print("OFFLINE_RESEARCH_BATCH_REFUSED", file=sys.stderr)
        return 2
    print("OFFLINE_RESEARCH_BATCH_" + result["grok_status"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
