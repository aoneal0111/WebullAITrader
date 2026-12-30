"""Read-only local PAPER crypto ledger and file-access diagnostics.

Never invokes Docker, contacts exchange providers, starts/stops workers, writes
worker files, changes permissions or promotes a strategy.
"""
from collections import defaultdict
from decimal import Decimal as D
from pathlib import Path
from time import monotonic
import argparse
import json
import sqlite3

from tools.atlas_pr163_crypto_review import _load, _wallets

MAX_JSON = 2 * 1024**2
MAX_DB = 512 * 1024**2
MAX_CLOSED = 10000


def _local_file(work, name):
    p = work / name
    if p.resolve() != p:
        raise ValueError("LINKED_FILE_UNVERIFIED")
    return p


def _json(work, name):
    p = _local_file(work, name)
    with p.open("rb") as stream:
        raw = stream.read(MAX_JSON+1)
    if len(raw)>MAX_JSON:
        raise ValueError("JSON_BOUND")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("INVALID_JSON_OBJECT")
    return value


def _probe(work, name):
    # Only read one byte. Does not claim write access or container access.
    try:
        with _local_file(work,name).open("rb") as stream:
            stream.read(1)
        return "HOST_READABLE"
    except FileNotFoundError:
        return "MISSING"
    except PermissionError:
        return "HOST_READ_DENIED"
    except (OSError, ValueError):
        return "HOST_READ_UNVERIFIED"


def _stats(values):
    return dict(closed=len(values), wins=sum(v > 0 for v in values),
                losses=sum(v < 0 for v in values), flat=sum(v == 0 for v in values),
                net_usd=str(sum(values,D(0))), gross_win_usd=str(sum((v for v in values if v>0),D(0))),
                gross_loss_usd=str(-sum((v for v in values if v<0),D(0))))


def _ledger(path):
    if not path.is_file() or path.stat().st_size>MAX_DB:
        raise ValueError("LEDGER_UNAVAILABLE_OR_BOUND")
    start = monotonic()
    db = sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.25)
    db.set_progress_handler(lambda: int(monotonic()-start>2), 1000)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        fields = {r[1] for r in db.execute("PRAGMA table_info(trades)")}
        if not {"id","pair","is_open","close_profit_abs","close_date","exit_reason"} <= fields:
            raise ValueError("TRADE_SCHEMA_UNVERIFIED")
        count = db.execute("SELECT COUNT(*) FROM trades WHERE is_open=0").fetchone()[0]
        if count > MAX_CLOSED:
            raise ValueError("CLOSED_LEDGER_BOUND")
        rows = []
        ids = set()
        for identity,pair,when,reason,value in db.execute(
                "SELECT id,pair,close_date,exit_reason,close_profit_abs FROM trades WHERE is_open=0 ORDER BY id"):
            net = D(str(value))
            if (type(identity) is not int or identity in ids or not isinstance(pair,str) or not pair
                    or not isinstance(when,str) or not when or not net.is_finite()
                    or (reason is not None and not isinstance(reason,str))):
                raise ValueError("INVALID_CLOSED_TRADE")
            ids.add(identity)
            rows.append(dict(id=identity,pair=pair,close_date=when,exit_reason=reason or "UNREPORTED",net_usd=str(net)))
        if len(rows)!=count:
            raise ValueError("CLOSED_LEDGER_COUNT_MISMATCH")
        opened = db.execute("SELECT COUNT(*) FROM trades WHERE is_open=1").fetchone()[0]
    finally:
        db.close()
    reasons, pairs = defaultdict(list), defaultdict(list)
    for row in rows:
        value = D(row["net_usd"])
        reasons[row["exit_reason"]].append(value)
        pairs[row["pair"]].append(value)
    return dict(closed_summary=_stats([D(row["net_usd"]) for row in rows]),open_positions=opened,
                by_exit_reason={k:_stats(v) for k,v in sorted(reasons.items())},
                by_pair={k:_stats(v) for k,v in sorted(pairs.items())},closed_trades=rows)


def review(snapshot, base):
    base = Path(base).resolve(strict=True)
    wallets = _wallets(snapshot)
    if len(wallets)>32:
        raise ValueError("WALLET_BOUND")
    output = []
    for identity, engine in wallets.items():
        result = dict(label=engine.get("label"),strategy=engine.get("strategy"),
                      capture_error=engine.get("capture_error"),ledger_status="UNVERIFIED")
        output.append(result)
        try:
            path = Path(engine["work"])
            if not path.is_absolute():
                raise ValueError("ABSOLUTE_WALLET_PATH_REQUIRED")
            work = path.resolve(strict=True)
            if (not work.is_relative_to(base) or work == base or work != path
                    or str(path) != identity or not work.is_dir()
                    or engine.get("live_trading_enabled") is not False):
                raise ValueError("LOCAL_PAPER_WALLET_UNVERIFIED")
            result["file_access"] = {name:_probe(work,name) for name in (
                "config.json","resolved-config.json","profile.json","paper-manifest.json",
                "engine-status.json","capture-final.json","paper.sqlite3","nfi-paper.sqlite3")}
            config_name = "resolved-config.json" if _local_file(work,"resolved-config.json").is_file() else "config.json"
            profile_name = "profile.json" if _local_file(work,"profile.json").is_file() else "paper-manifest.json"
            config, profile = _json(work,config_name), _json(work,profile_name)
            # A missing engine status is not permission to read an unverified wallet.
            status = _json(work,"engine-status.json")
            if (config.get("dry_run") is not True or profile.get("live_trading_enabled") is not False
                    or status.get("live_trading_enabled",False) is not False):
                raise ValueError("PAPER_SCOPE_REQUIRED")
            ledger_name = "nfi-paper.sqlite3" if _local_file(work,"paper-manifest.json").is_file() else "paper.sqlite3"
            for suffix in ("-wal","-shm"):
                _local_file(work,ledger_name+suffix)
            result["ledger"] = _ledger(_local_file(work,ledger_name))
            summary = result["ledger"]["closed_summary"]
            try:
                net = D(str(engine["closed_lifecycle_net_usd"]))
                matches = (net.is_finite() and summary["closed"]==engine["closed_trades"]
                           and abs(D(summary["net_usd"])-net)<=D(".000001"))
            except (KeyError,TypeError,ValueError,ArithmeticError):
                matches = False
            result["ledger_status"] = "MATCHES_MONITOR_AGGREGATE" if matches else "CHANGED_OR_SNAPSHOT_UNVERIFIED"
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error) as exc:
            result["error_type"] = type(exc).__name__
            # Never expose configuration, file contents or exception strings.
    return dict(scope="OFFLINE_LOCAL_CRYPTO_LEDGER_REVIEW_V1",wallets=output,
                execution_authorized=False,policy_changes_applied=False,
                note="Consistent read per validated PAPER wallet. Independent snapshots can change. "
                     "Host read access does not prove worker write access or root cause of old permission errors.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current",required=True,type=Path)
    parser.add_argument("--base",required=True,type=Path)
    args=parser.parse_args()
    try:
        print(json.dumps(review(_load(args.current),args.base),indent=2))
        return 0
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError):
        print("CRYPTO_LEDGER_REVIEW_UNVERIFIED")
        return 1


if __name__=="__main__":
    raise SystemExit(main())
