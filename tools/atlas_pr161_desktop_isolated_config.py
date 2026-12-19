"""Build and validate a fail-closed desktop *configuration* for offline tests.

This module does not launch GUI, import dotenv, open databases, connect to
a broker, or create a working runtime. Isolated configuration alone is NOT
authority for a full GUI launch: composition includes network-capable
initializers not controlled solely by these environment flags.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


SQLITE_PATH_KEYS = (
    "AUTHORIZATION_DATABASE_PATH",
    "EXECUTION_DATABASE_PATH",
    "MARKET_EVENT_DATABASE_PATH",
    "EMERGENCY_STOP_DATABASE_PATH",
    "WARRIOR_FORWARD_CAPTURE_PATH",
    "TRADE_INTELLIGENCE_PATH",
    "ATLAS_HISTORICAL_ENTRY_EXPERIMENT_PATH",
    "ATLAS_LEARNING_OUTCOME_JOURNAL_PATH",
)
TEXT_PATH_KEYS = (
    "ENTRY_OPPORTUNITY_VALUE_PATH",
    "ADAPTIVE_ENTRY_RESEARCH_PATH",
    "SCANNER_UNIVERSE_OBSERVABILITY_PATH",
    "DYNAMIC_MOMENTUM_DISCOVERY_PATH",
    "ATLAS_MEMORY_OBSERVABILITY_PATH",
    "CRYPTO_DISCOVERY_PATH",
)
DISABLED_FLAGS = (
    "LIVE_TRADING_ENABLED",
    "WARRIOR_FORWARD_PAPER_ENABLED",
    "QUICK_SCALPER_ENABLED",
    "ATLAS_PAPER_CONTROLLER_ENABLED",
    "ATLAS_GROK_PAPER_ENTRIES_ENABLED",
    "ATLAS_HISTORICAL_ENTRY_EXPERIMENT_ENABLED",
    "ATLAS_DAILY_RESEARCH_ENABLED",
    "TRADE_INTELLIGENCE_ENABLED",
    "ATLAS_PAPER_CATALYST_NEWS_ENABLED",
    "CRYPTO_DISCOVERY_ENABLED",
    "CRYPTO_INTELLIGENCE_RESEARCH_ENABLED",
    "ATLAS_CRYPTO_COMPLETED_BAR_CAPTURE_ENABLED",
)


def isolated_config(root: Path) -> dict[str, str]:
    root = root.resolve(strict=True)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("ISOLATION_ROOT_REQUIRED")
    env: dict[str, str] = {
        "WEBULL_TRADING_ENVIRONMENT": "PAPER",
        "TRADING_ENVIRONMENT": "PAPER",
        "GROK_MODE": "OFF",
        "BROKER_PROVIDER": "webull",
        "MARKET_DATA_STREAMING_ENABLED": "false",
    }
    env.update({key: "false" for key in DISABLED_FLAGS})
    for key in SQLITE_PATH_KEYS:
        env[key] = str(root / "db" / (key.lower() + ".sqlite3"))
    for key in TEXT_PATH_KEYS:
        env[key] = str(root / "logs" / (key.lower() + ".jsonl"))
    # Prevent .env credential carryover in a test-child configuration.
    # Do not synthesize a Webull API key or any broker account identifier.
    return env


def validate_isolation(env: dict[str, str], root: Path) -> dict:
    root = root.resolve(strict=True)
    failures = []
    for key in DISABLED_FLAGS:
        if env.get(key) != "false":
            failures.append("UNSAFE_FLAG_" + key)
    if env.get("WEBULL_TRADING_ENVIRONMENT") != "PAPER":
        failures.append("NOT_PAPER")
    if env.get("MARKET_DATA_STREAMING_ENABLED") != "false":
        failures.append("STREAMING_NOT_DISABLED")
    if env.get("GROK_MODE") != "OFF":
        failures.append("GROK_NOT_OFF")
    for key in SQLITE_PATH_KEYS + TEXT_PATH_KEYS:
        value = env.get(key)
        if not value:
            failures.append("PATH_MISSING_" + key)
            continue
        candidate = Path(value).resolve(strict=False)
        if root not in candidate.parents:
            failures.append("PATH_NOT_ISOLATED_" + key)
        if candidate.exists() and candidate.is_symlink():
            failures.append("SYMLINK_PATH_" + key)
    for key in env:
        if ("SECRET" in key or "TOKEN" in key or "API_KEY" in key
                or key.endswith("ACCOUNT_ID")):
            failures.append("CREDENTIAL_PRESENT")
            break
    return {
        "config_valid": not failures,
        "failures": sorted(set(failures)),
        "config_keys": len(env),
        "database_paths_redirected": len(SQLITE_PATH_KEYS),
        "other_paths_redirected": len(TEXT_PATH_KEYS),
        "all_entries_disabled": all(env.get(key) == "false" for key in DISABLED_FLAGS),
        "broker_credentials_present": False if "CREDENTIAL_PRESENT" not in failures else True,
        "atlas_started": False,
        "database_opened": False,
        "safe_to_launch_full_gui": False,
        "remaining_gate": "MOCK_NETWORK_AND_ALL_SERVICE_INITIALIZERS",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--isolated-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = validate_isolation(
            isolated_config(args.isolated_root), args.isolated_root,
        )
    except (ValueError, OSError):
        result = {
            "config_valid": False, "failures": ["ISOLATION_ROOT_INVALID"],
            "atlas_started": False, "safe_to_launch_full_gui": False,
        }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["config_valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
