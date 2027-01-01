"""PR163 cross-process SQLite revocation/dispatch exclusion rehearsal.

Disposable-only: same-db BEGIN IMMEDIATE serializes a scoped hypothetical
mutation with generation invalidation. No lease is issued, no real dispatch,
no broker SDK/client or operational PAPER database is opened.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


class DisposableAtomicRevocationBarrier:
    def __init__(self, path: str | Path):
        candidate = Path(path)
        if (not candidate.is_absolute()
            or candidate.name != "lease-test.sqlite3"
            or not candidate.parent.is_dir()
            or candidate.parent.is_symlink()
            or not candidate.parent.name.startswith("atlas-pr163-lease-")
            or candidate.is_symlink()):
            raise ValueError("PR163_DISPOSABLE_LEASE_FENCE_PATH_REQUIRED")
        self.path = candidate
        with closing(sqlite3.connect(str(candidate), timeout=5)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS simulated_fence("
                "id INTEGER PRIMARY KEY CHECK(id=1),"
                "generation INTEGER NOT NULL CHECK(generation>=0),"
                "account_id TEXT NOT NULL,"
                "campaign_id TEXT NOT NULL,"
                "startup_id TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO simulated_fence VALUES(1,0,'','','')"
            )
            # closing() closes the connection without committing. Persist
            # the seed row so the first revoke works after reopening SQLite.
            db.commit()

    @staticmethod
    def _scope(account_id: str, campaign_id: str, startup_id: str) -> None:
        if not all(type(value) is str and value.strip()
                   for value in (account_id, campaign_id, startup_id)):
            raise ValueError("PR163_DISPOSABLE_SCOPE_INVALID")

    def revoke(self, *, account_id: str, campaign_id: str, startup_id: str) -> int:
        self._scope(account_id, campaign_id, startup_id)
        with closing(sqlite3.connect(str(self.path), timeout=5)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT generation FROM simulated_fence WHERE id=1"
            ).fetchone()
            if row is None or type(row[0]) is not int:
                raise RuntimeError("PR163_DISPOSABLE_FENCE_MISSING")
            generation = row[0] + 1
            db.execute(
                "UPDATE simulated_fence SET generation=?,account_id=?,"
                "campaign_id=?,startup_id=? WHERE id=1",
                (generation, account_id, campaign_id, startup_id),
            )
            db.commit()
            return generation

    @contextmanager
    def hold_hypothetical_dispatch(
        self, *, generation: int, account_id: str,
        campaign_id: str, startup_id: str,
    ):
        """Hold the SQLite writer lock across a test-only critical section.

        Holding this lock across a real network request would be an
        architectural decision requiring bounded timeouts and crash recovery.
        This contract intentionally cannot be installed in PaperOrderGateway.
        """
        self._scope(account_id, campaign_id, startup_id)
        if type(generation) is not int or generation < 1:
            raise ValueError("PR163_DISPOSABLE_GENERATION_INVALID")
        with closing(sqlite3.connect(str(self.path), timeout=5)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT generation,account_id,campaign_id,startup_id "
                    "FROM simulated_fence WHERE id=1"
                ).fetchone()
                if row != (generation, account_id, campaign_id, startup_id):
                    raise RuntimeError("PR163_STALE_OR_MISMATCHED_DISPOSABLE_GENERATION")
                yield {
                    "mode": "PR163_DISPOSABLE_ATOMIC_REVOCATION_REHEARSAL",
                    "broker_dispatch_authorized": False,
                    "operational_start_authorized": False,
                    "order_mutations_authorized": False,
                }
            finally:
                db.rollback()
