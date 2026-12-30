"""Read-only crypto PAPER container mount diagnostics; never starts a worker."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess

from tools.atlas_pr163_crypto_ledger_review import _json, _local_file, _probe
from tools.atlas_pr163_crypto_review import _load, _wallets

# Only these fields are requested from Docker, never environment or arguments.
TEMPLATE = ('{"name":{{json .Name}},"state":{{json .State.Status}},'
            '"running":{{json .State.Running}},"exit_code":{{json .State.ExitCode}},'
            '"oom":{{json .State.OOMKilled}},"user":{{json .Config.User}},'
            '"root_read_only":{{json .HostConfig.ReadonlyRootfs}},'
            '"mounts":{{json .Mounts}}}')


def inspect_containers(names):
    names = {name for name in names if isinstance(name, str) and
             re.fullmatch(r"atlas-[a-z0-9-]{1,120}", name)}
    docker = shutil.which("docker")
    if not docker or not names:
        return {}
    try:
        result = subprocess.run([docker, "inspect", "--type", "container",
                                 "--format", TEMPLATE, *sorted(names)],
                                capture_output=True, text=True, timeout=10, check=False)
        if len(result.stdout) > 256 * 1024:
            return {}
        rows = {}
        invalid = set()
        for line in result.stdout.splitlines():
            row = json.loads(line)
            name = row.get("name", "").lstrip("/")
            if name in names:
                if name in rows:
                    invalid.add(name)
                rows[name] = row
        return {k: v for k, v in rows.items() if k not in invalid}
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return {}


def _source_relation(source, work):
    if not isinstance(source, str) or not source:
        return "UNVERIFIED"
    # Docker Desktop may express a Windows bind mount using a VM path.
    # Only a recognized exact path is a positive match; no inference from suffixes.
    if work.drive:
        match = re.fullmatch(r"/(?:run/desktop/mnt/host|host_mnt|mnt)/([a-zA-Z])/(.*)", source)
        if match:
            source = match[1] + ":/" + match[2]
        candidate = PureWindowsPath(source)
        return ("EXACT_WALLET_PATH" if candidate == PureWindowsPath(str(work)) else
                "OTHER_PATH_OR_UNVERIFIED")
    return "EXACT_WALLET_PATH" if source == str(work) else "OTHER_PATH_OR_UNVERIFIED"


def _mount_context(row, work):
    if (type(row.get("running")) is not bool or type(row.get("root_read_only")) is not bool
            or not isinstance(row.get("mounts"), list) or len(row["mounts"]) > 64):
        return dict(status="INSPECTION_UNVERIFIED")
    mounts = []
    for mount in row["mounts"]:
        if not isinstance(mount, dict):
            return dict(status="INSPECTION_UNVERIFIED")
        destination = mount.get("Destination")
        mode = mount.get("RW")
        kind = mount.get("Type")
        if (not isinstance(destination, str) or not destination.startswith("/")
                or len(destination) > 512 or type(mode) is not bool
                or kind not in {"bind", "volume", "tmpfs", "npipe", "cluster", "image"}):
            return dict(status="INSPECTION_UNVERIFIED")
        mounts.append(dict(type=kind, destination=destination, writable_configured=mode,
                           source_relation=_source_relation(mount.get("Source"), work)
                           if kind == "bind" else "NOT_BIND_MOUNT"))
    user = row.get("user")
    if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{0,128}", user):
        user = None
    state = row.get("state")
    if state not in {"created", "running", "exited", "paused", "restarting", "removing", "dead"}:
        state = "UNKNOWN"
    return dict(status="STATIC_CONTAINER_CONFIGURATION_RECORDED",
                state=state, running=row["running"], configured_user=user,
                root_read_only=row["root_read_only"],
                exit_code=row.get("exit_code") if type(row.get("exit_code")) is int else None,
                oom_killed=row.get("oom") if type(row.get("oom")) is bool else None,
                mounts=mounts,
                exact_wallet_mounts=sum(m["source_relation"] == "EXACT_WALLET_PATH" for m in mounts),
                wallet_mounts_configured_read_only=sum(m["source_relation"] == "EXACT_WALLET_PATH"
                    and m["writable_configured"] is False for m in mounts))


def review(snapshot, base, *, inspect=inspect_containers):
    from app.strategy_lab.crypto_monitor import container_identity
    base = Path(base).resolve(strict=True)
    wallets = _wallets(snapshot)
    if len(wallets) > 32:
        raise ValueError("WALLET_BOUND")
    prepared = []
    rows = []
    for identity, engine in wallets.items():
        result = dict(label=engine.get("label"), capture_error=engine.get("capture_error"),
                      status="PAPER_WALLET_UNVERIFIED")
        rows.append(result)
        try:
            path = Path(engine["work"])
            work = path.resolve(strict=True)
            if (not path.is_absolute() or path != work or work == base
                    or not work.is_relative_to(base) or not work.is_dir()
                    or str(path) != identity or engine.get("live_trading_enabled") is not False):
                continue
            config = _json(work, "resolved-config.json" if
                           _local_file(work, "resolved-config.json").is_file() else "config.json")
            profile = _json(work, "profile.json" if
                            _local_file(work, "profile.json").is_file() else "paper-manifest.json")
            state = _json(work, "engine-status.json")
            if (config.get("dry_run") is not True or profile.get("live_trading_enabled") is not False
                    or state.get("live_trading_enabled", False) is not False):
                continue
            name = container_identity(work, profile)
            if (not name or name != engine.get("container")
                    or not re.fullmatch(r"atlas-[a-z0-9-]{1,120}", name)):
                continue
            result["current_capture_error"] = (
                "NATIVE_PermissionError" if state.get("capture_error") == "NATIVE_PermissionError"
                else "OTHER_ERROR" if state.get("capture_error") else None)
            result["host_read_probes"] = {n: _probe(work, n) for n in (
                "engine-status.json", "capture-final.json", "paper.sqlite3", "nfi-paper.sqlite3")}
            result["status"] = "AWAITING_INSPECTION"
            prepared.append((name, work, result))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    names = Counter(name for name, _, _ in prepared)
    inspectable = {name for name, count in names.items() if count == 1}
    inspected = inspect(inspectable) if inspectable else {}
    for name, work, result in prepared:
        if names[name] != 1:
            result["status"] = "CONTAINER_IDENTITY_AMBIGUOUS"
            continue
        row = inspected.get(name)
        if row is None:
            result["status"] = "CONTAINER_INSPECTION_UNAVAILABLE"
        else:
            result.update(_mount_context(row, work))
    return dict(scope="READ_ONLY_LOCAL_CRYPTO_PERMISSION_CONTEXT_V1", wallets=rows,
                worker_changes_authorized=False, execution_authorized=False,
                note="Docker inspect only. Mount RW and configured user are static metadata, not "
                     "effective container write access, permission repair, or proof of an old failure. "
                     "No container is created, started, stopped or entered; source paths and raw errors omitted.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", required=True, type=Path)
    parser.add_argument("--base", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(review(_load(args.current), args.base), indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        print("CRYPTO_PERMISSION_CONTEXT_UNVERIFIED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
