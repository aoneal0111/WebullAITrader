"""PR163 disposable mutation-intent ledger: no broker dispatch or trading authority.

An ambiguous acknowledgement is durable UNCERTAIN, never retryable. This
simulates state durability only; it does not prove external exactly-once delivery.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3


class DisposableMutationIntentLedger:
    def __init__(self, path: str | Path) -> None:
        candidate = Path(path)
        if (
            not candidate.is_absolute()
            or candidate.name != "intent-test.sqlite3"
            or not candidate.parent.is_dir()
            or candidate.parent.is_symlink()
            or not candidate.parent.name.startswith("atlas-pr163-intent-")
            or candidate.is_symlink()
        ):
            raise ValueError("PR163_DISPOSABLE_INTENT_PATH_REQUIRED")
        self.path = candidate
        with closing(sqlite3.connect(str(candidate), timeout=5)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS simulated_mutation_intents ("
                "intent_key TEXT PRIMARY KEY,"
                "account_id TEXT NOT NULL,"
                "campaign_id TEXT NOT NULL,"
                "startup_id TEXT NOT NULL,"
                "state TEXT NOT NULL CHECK(state IN "
                "('PREPARED','UNCERTAIN','ACKNOWLEDGED','VERIFIED_REJECTED')),"
                "ack_reference TEXT)"
            )

    def prepare(
        self, *, intent_key: str, account_id: str,
        campaign_id: str, startup_id: str,
    ) -> dict[str, object]:
        if not all(
            isinstance(value, str) and value.strip()
            for value in (intent_key, account_id, campaign_id, startup_id)
        ):
            raise ValueError("PR163_INTENT_SCOPE_REQUIRED")
        with closing(sqlite3.connect(str(self.path), timeout=5)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO simulated_mutation_intents "
                    "(intent_key,account_id,campaign_id,startup_id,state) "
                    "VALUES(?,?,?,?,'PREPARED')",
                    (intent_key, account_id, campaign_id, startup_id),
                )
                row = conn.execute(
                    "SELECT account_id,campaign_id,startup_id,state,ack_reference "
                    "FROM simulated_mutation_intents WHERE intent_key=?",
                    (intent_key,),
                ).fetchone()
                if row[:3] != (account_id, campaign_id, startup_id):
                    raise RuntimeError("PR163_INTENT_IDENTITY_REUSE_FORBIDDEN")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return self._view(intent_key, row)

    def mark_dispatch_uncertain(self, *, intent_key: str) -> dict[str, object]:
        """Durably fence an intent BEFORE a hypothetical dispatch boundary."""
        with closing(sqlite3.connect(str(self.path), timeout=5)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT state FROM simulated_mutation_intents WHERE intent_key=?",
                    (intent_key,),
                ).fetchone()
                if row is None or row[0] != "PREPARED":
                    raise RuntimeError("PR163_INTENT_DISPATCH_REPLAY_FORBIDDEN")
                conn.execute(
                    "UPDATE simulated_mutation_intents SET state='UNCERTAIN' "
                    "WHERE intent_key=? AND state='PREPARED'",
                    (intent_key,),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return self.inspect(intent_key=intent_key)

    def acknowledge(
        self, *, intent_key: str, reference: str,
        verified_external_evidence: bool = False,
    ) -> dict[str, object]:
        """A bare caller acknowledgement cannot resolve uncertain delivery."""
        if verified_external_evidence is not True:
            raise RuntimeError("PR163_EXTERNAL_ACK_EVIDENCE_REQUIRED")
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError("PR163_ACK_REFERENCE_REQUIRED")
        with closing(sqlite3.connect(str(self.path), timeout=5)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "UPDATE simulated_mutation_intents "
                    "SET state='ACKNOWLEDGED',ack_reference=? "
                    "WHERE intent_key=? AND state='UNCERTAIN'",
                    (reference, intent_key),
                ).rowcount
                if changed != 1:
                    raise RuntimeError("PR163_ACK_TRANSITION_FORBIDDEN")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return self.inspect(intent_key=intent_key)

    def inspect(self, *, intent_key: str) -> dict[str, object]:
        with closing(sqlite3.connect(str(self.path), timeout=5)) as conn:
            row = conn.execute(
                "SELECT account_id,campaign_id,startup_id,state,ack_reference "
                "FROM simulated_mutation_intents WHERE intent_key=?",
                (intent_key,),
            ).fetchone()
        if row is None:
            raise KeyError("PR163_INTENT_NOT_FOUND")
        return self._view(intent_key, row)

    @staticmethod
    def _view(key: str, row: tuple[object, ...]) -> dict[str, object]:
        return {
            "intent_key": key,
            "account_id": row[0],
            "campaign_id": row[1],
            "startup_id": row[2],
            "state": row[3],
            "ack_reference": row[4],
            "automatic_retry_authorized": False,
            "order_mutations_authorized": False,
            "operational_start_authorized": False,
            "broker_dispatch_performed": False,
        }
