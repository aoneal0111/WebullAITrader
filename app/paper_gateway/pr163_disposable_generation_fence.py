"""Disposable-only durable generation fence for PR163 lease-policy tests.

This is NOT an operational lease issuer. It persists a monotonically increasing
revocation generation across synthetic startup/restart cycles, and can never
authorize any PAPER gateway or broker action.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


class DisposableRecoveryGenerationFence:
    """Persist an invalidating generation in an isolated test-only SQLite DB."""

    def __init__(self, path: str | Path):
        candidate = Path(path)
        if (not candidate.is_absolute() or candidate.name != "lease-test.sqlite3"
            or not candidate.parent.is_dir() or candidate.parent.is_symlink()
            or not candidate.parent.name.startswith("atlas-pr163-lease-")
            or candidate.is_symlink()):
            raise ValueError("PR163_DISPOSABLE_LEASE_FENCE_PATH_REQUIRED")
        self.path = candidate
        with closing(sqlite3.connect(str(self.path), isolation_level=None)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS generation_fence("
                "id INTEGER PRIMARY KEY CHECK (id=1), "
                "generation INTEGER NOT NULL CHECK(generation>=0), "
                "account_id TEXT, campaign_id TEXT, startup_id TEXT)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO generation_fence(id,generation) VALUES(1,0)"
            )

    def snapshot(self) -> dict[str, object]:
        with closing(sqlite3.connect(str(self.path))) as conn:
            row = conn.execute(
                "SELECT generation,account_id,campaign_id,startup_id "
                "FROM generation_fence WHERE id=1"
            ).fetchone()
            if row is None or type(row[0]) is not int or row[0] < 0:
                raise RuntimeError("PR163_DISPOSABLE_GENERATION_FENCE_INVALID")
            return {
                "generation": row[0],
                "account_id": row[1],
                "campaign_id": row[2],
                "startup_id": row[3],
                "mutation_lease_issued": False,
                "operational_start_authorized": False,
                "order_mutations_authorized": False,
            }

    def invalidate(self, *, account_id: str, campaign_id: str, startup_id: str) -> int:
        """Advance generation for every restart/revocation, never issue a lease."""
        if not all(isinstance(value, str) and value.strip() for value in
                   (account_id, campaign_id, startup_id)):
            raise ValueError("PR163_DISPOSABLE_GENERATION_SCOPE_REQUIRED")
        with closing(sqlite3.connect(str(self.path), timeout=5)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT generation FROM generation_fence WHERE id=1"
                ).fetchone()
                if row is None or type(row[0]) is not int or row[0] < 0:
                    raise RuntimeError("PR163_DISPOSABLE_GENERATION_FENCE_INVALID")
                next_generation = row[0] + 1
                conn.execute(
                    "UPDATE generation_fence SET generation=?,account_id=?,"
                    "campaign_id=?,startup_id=? WHERE id=1",
                    (next_generation, account_id, campaign_id, startup_id),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return next_generation
