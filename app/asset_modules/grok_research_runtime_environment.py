"""Environment reads for explicit migration preflight, outside composition."""
import os


def legacy_execution_trial_requested() -> bool:
    return bool(os.environ.get("ATLAS_GROK_EXECUTION_TRIAL", "").strip())


def equity_experiment_path() -> str:
    from app.equity_overhaul.paper_experiment import ENV
    return os.environ.get(ENV, "").strip()
