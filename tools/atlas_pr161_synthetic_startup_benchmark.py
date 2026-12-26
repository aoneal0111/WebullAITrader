"""Isolated synthetic startup benchmark for PR #161; never opens live Atlas files.

Run from repository root:
    python tools/atlas_pr161_synthetic_startup_benchmark.py --diagnostics 50000

All capture records are generated under a new TemporaryDirectory. No broker,
market-data source, account connector, or operational capture path is used.
"""
from __future__ import annotations

import argparse
import ctypes
import gc
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
from threading import Event, Thread
from time import perf_counter
import tracemalloc

from app.strategies.warrior_momentum.desktop_sidecar import WarriorDesktopSidecar
from app.strategies.warrior_momentum.forward_models import (
    CaptureRecord, CaptureRecordType,
)
from app.strategies.warrior_momentum.forward_store import ForwardCaptureStore


def _rss_bytes() -> int | None:
    """Measure process working-set bytes, including SQLite's native allocations."""
    if os.name == "nt":
        # Windows PROCESS_MEMORY_COUNTERS. ctypes avoids a psutil dependency
        # in the operator's standard Python environment.
        size_t = ctypes.c_size_t

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", size_t),
                ("WorkingSetSize", size_t),
                ("QuotaPeakPagedPoolUsage", size_t),
                ("QuotaPagedPoolUsage", size_t),
                ("QuotaPeakNonPagedPoolUsage", size_t),
                ("QuotaNonPagedPoolUsage", size_t),
                ("PagefileUsage", size_t),
                ("PeakPagefileUsage", size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ProcessMemoryCounters),
            ctypes.c_ulong,
        )
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb,
        ):
            raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo failed")
        return int(counters.WorkingSetSize)
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        return None
    return int(psutil.Process().memory_info().rss)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--diagnostics", type=int, default=50000,
        help="Number of synthetic diagnostic records (default: 50000).",
    )
    parser.add_argument(
        "--payload-bytes", type=int, default=512,
        help="Approximate filler bytes per diagnostic record.",
    )
    parser.add_argument(
        "--mixed-records", type=int, default=0,
        help="Additional synthetic lifecycle/shadow/state records (default: 0).",
    )
    args = parser.parse_args()
    if not 1 <= args.diagnostics <= 250000:
        parser.error("--diagnostics must be between 1 and 250000")
    if not 0 <= args.payload_bytes <= 2048:
        parser.error("--payload-bytes must be between 0 and 2048")
    if not 0 <= args.mixed_records <= 200000:
        parser.error("--mixed-records must be between 0 and 200000")

    base = datetime(2026, 11, 16, 18, tzinfo=UTC)
    with tempfile.TemporaryDirectory(prefix="atlas-pr161-synthetic-") as directory:
        path = Path(directory) / "capture.sqlite3"
        sidecar = WarriorDesktopSidecar(enabled=True, storage_path=path)
        store = ForwardCaptureStore(path)
        fingerprint = sidecar.configuration_fingerprint
        filler = "x" * args.payload_bytes

        print("BENCH_SOURCE=SYNTHETIC_TEMP_ONLY", flush=True)
        print("BENCH_PAPER_ONLY=YES", flush=True)
        print(f"BENCH_DIAGNOSTIC_ROWS={args.diagnostics}", flush=True)
        print(f"BENCH_MIXED_ROWS={args.mixed_records}", flush=True)
        populate_start = perf_counter()
        for start in range(0, args.diagnostics, 500):
            items = tuple(
                CaptureRecord.create(
                    CaptureRecordType.LATENCY_DIAGNOSTIC, "XYZ",
                    base + timedelta(microseconds=i),
                    {"index": i, "filler": filler},
                    identity_parts=("benchmark-diagnostic", str(i)),
                )
                for i in range(start, min(start + 500, args.diagnostics))
            )
            store.append_batch(items)
        bars = tuple(
            CaptureRecord.create(
                CaptureRecordType.MINUTE_BAR, "XYZ",
                base + timedelta(minutes=i),
                {
                    "configuration_fingerprint": fingerprint,
                    "bar_timestamp": (base + timedelta(minutes=i)).isoformat(),
                    "open": "10", "high": "11", "low": "9",
                    "close": "10", "volume": "100",
                },
                identity_parts=("benchmark-bar", str(i)),
            )
            for i in reversed(range(200))
        )
        store.append_batch(bars)
        # Supplement diagnostic-heavy history with stateful but non-executable
        # capture evidence. The shadow items are explicitly phase-A research
        # observations, so they cannot create orders or runtime evaluations.
        mixed_types = (
            CaptureRecordType.OBSERVATION_SESSION,
            CaptureRecordType.STATE_TRANSITION,
            CaptureRecordType.COUNTERFACTUAL,
            CaptureRecordType.MANAGEMENT_CONTEXT,
            CaptureRecordType.SHADOW_EVALUATION,
            CaptureRecordType.SHADOW_OUTCOME,
            CaptureRecordType.DECISION,
        )
        for first in range(0, args.mixed_records, 500):
            mixed = []
            for i in range(first, min(first + 500, args.mixed_records)):
                kind = mixed_types[i % len(mixed_types)]
                if kind is CaptureRecordType.OBSERVATION_SESSION:
                    payload = {
                        "action": "START" if (i // len(mixed_types)) % 2 == 0 else "END",
                        "configuration_fingerprint": fingerprint,
                        "trading_date": base.date().isoformat(),
                    }
                elif kind is CaptureRecordType.STATE_TRANSITION:
                    payload = {"to": "WATCH", "configuration_fingerprint": fingerprint}
                elif kind is CaptureRecordType.COUNTERFACTUAL:
                    payload = {"action": "END", "configuration_fingerprint": fingerprint}
                elif kind is CaptureRecordType.MANAGEMENT_CONTEXT:
                    # No broker/account source, no open position, no authority.
                    payload = {"phase": "CLOSED", "configuration_fingerprint": fingerprint}
                elif kind in (CaptureRecordType.SHADOW_EVALUATION, CaptureRecordType.SHADOW_OUTCOME):
                    payload = {"shadow_version": "PHASE_A", "configuration_fingerprint": fingerprint}
                else:
                    payload = {"reason": "SYNTHETIC", "configuration_fingerprint": fingerprint}
                mixed.append(CaptureRecord.create(
                    kind, "MIX", base + timedelta(microseconds=i),
                    payload, identity_parts=("benchmark-mixed", str(i)),
                ))
            store.append_batch(tuple(mixed))
        print(f"BENCH_BUILD_SECONDS={perf_counter()-populate_start:.3f}", flush=True)
        print(f"BENCH_DB_BYTES={path.stat().st_size}", flush=True)
        # Startup creates its own ForwardCaptureStore, so the preparation
        # store counter must not be used to report startup materialization.
        store_materialized_before = store.records_materialized_total()

        baseline_rss = _rss_bytes()
        peak_rss = [baseline_rss or 0]
        sampler_stop = Event()

        def sample_memory() -> None:
            while not sampler_stop.wait(0.02):
                rss = _rss_bytes()
                if rss is not None:
                    peak_rss[0] = max(peak_rss[0], rss)

        sampler = Thread(target=sample_memory, daemon=True)
        sampler.start()
        tracemalloc.start()
        started = False
        restored = []
        try:
            start = perf_counter()
            sidecar.start("PAPER")
            startup_seconds = perf_counter() - start
            started = True
            _, peak_python = tracemalloc.get_traced_memory()
            restored = sidecar._bars.get("XYZ", [])
            print(f"STARTUP_SECONDS={startup_seconds:.3f}", flush=True)
            print(f"PEAK_PYTHON_ALLOCATED_BYTES={peak_python}", flush=True)
            print(f"RESTORED_BARS={len(restored)}", flush=True)
            startup_store = sidecar._store
            if startup_store is None or startup_store is store:
                raise AssertionError("startup must own a separately measured capture store")
            recovered_count = startup_store.records_materialized_total()
            if recovered_count < len(restored):
                raise AssertionError(
                    "startup capture store did not account for restored bars"
                )
            print(
                f"RECOVERY_RECORDS_MATERIALIZED={recovered_count}",
                flush=True,
            )
            print(
                f"POPULATION_STORE_MATERIALIZED_DELTA={store.records_materialized_total() - store_materialized_before}",
                flush=True,
            )
            if len(restored) != 120:
                raise AssertionError("Expected exactly 120 newest historical bars")
            if restored[0].timestamp != base + timedelta(minutes=80):
                raise AssertionError("Historical bars were not ordered by bar timestamp")
        finally:
            stop_start = perf_counter()
            try:
                if started:
                    sidecar.stop()
            finally:
                print(f"STOP_SECONDS={perf_counter()-stop_start:.3f}", flush=True)
                tracemalloc.stop()
                sampler_stop.set()
                sampler.join(timeout=2.0)
        if baseline_rss is not None:
            print(f"RSS_BEFORE_START_BYTES={baseline_rss}", flush=True)
            print(f"RSS_PEAK_BYTES={peak_rss[0]}", flush=True)
            print(f"RSS_PEAK_DELTA_BYTES={peak_rss[0]-baseline_rss}", flush=True)
        else:
            print("RSS_MEASUREMENT=UNAVAILABLE_ON_THIS_PLATFORM", flush=True)
        # On Windows a SQLite connection held alive in a reference cycle
        # prevents TemporaryDirectory from unlinking the database. Ensure
        # completed worker/sidecar references are released and collect before
        # leaving the temporary directory. Cleanup errors must still fail the
        # benchmark; never report success until the directory is gone.
        del restored, startup_store, bars, items, sidecar, store
        gc.collect()
    print("BENCH_CLEANUP=PASS", flush=True)
    print("BENCH_STATUS=PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
