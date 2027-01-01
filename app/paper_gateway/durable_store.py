"""Durable PAPER execution snapshots and event replay."""

from __future__ import annotations

import json
import sqlite3
from uuid import uuid4
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from threading import RLock

from app.momentum_scanner import AssetClass
from app.operations.runtime import PaperRuntimeEvent, RuntimeDecision
from app.operations_core import OperationsOrder
from app.paper_trading.fill_models import Fill
from app.paper_trading.models import PaperFill
from app.paper_trading.order_models import (
    OrderRequest, OrderSide, OrderStatus, OrderTerminalReason, OrderType,
    PaperOrder, TimeInForce,
)


SCHEMA_VERSION = 1
LEGACY_PAPER_CAMPAIGN_ID = "legacy-paper-campaign"
NO_ACTIVE_PAPER_CAMPAIGN_ID = "no-active-paper-campaign"
DEFAULT_ATLAS_PAPER_STARTING_CASH = Decimal("10000")
DEFAULT_BUSY_TIMEOUT_SECONDS = 1.0
EVENT_SEQUENCE_WATERMARK_KEY = "event_sequence_watermark"


ConnectionFactory = Callable[..., sqlite3.Connection]


class PaperEventConflictError(RuntimeError):
    """A durable sequence already names different PAPER evidence."""


class DurablePaperExecutionStore:
    """Thread-safe PAPER store using one same-thread connection per operation.

    PAPER commands can originate on either the desktop command thread or the
    market-data processing thread.  Connections are therefore deliberately
    short lived: the thread entering an operation opens, uses, and closes its
    connection while ``_lock`` supplies one logical writer and coordinates
    shutdown.  No SQLite connection crosses a thread boundary.
    """

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def read_only(self) -> bool:
        """Whether every SQLite connection is restricted to inspection."""
        return self._read_only

    def __init__(
        self,
        path: str | Path,
        *,
        account_id: str,
        connection_factory: ConnectionFactory = sqlite3.connect,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        read_only: bool = False,
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        if busy_timeout_seconds < 0:
            raise ValueError("busy timeout must be nonnegative")
        self.path = Path(path)
        if not isinstance(read_only, bool):
            raise TypeError("read_only must be bool")
        self._read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise ValueError("read-only PAPER store must already exist")
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._account_id = account_id
        self._connection_factory = connection_factory
        self._busy_timeout_seconds = float(busy_timeout_seconds)
        self._lock = RLock()
        self._closed = False
        if read_only:
            with self._lock:
                connection = self._open_connection()
                try:
                    if (self._metadata(connection, "environment") != "PAPER"
                        or self._metadata(connection, "account_id") != account_id):
                        raise ValueError("PAPER execution store identity mismatch")
                    # No CREATE TABLE, PRAGMA WAL, allocator update or backfill.
                    connection.execute("SELECT 1 FROM orders LIMIT 1")
                    connection.execute("SELECT 1 FROM events LIMIT 1")
                finally:
                    connection.close()
            return
        with self._lock:
            connection = self._open_connection(initialize=True)
            try:
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS orders(order_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS events(sequence INTEGER PRIMARY KEY, event_type TEXT NOT NULL, payload TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS paper_campaigns(
                        campaign_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        reason TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS paper_campaign_operations(
                        operation_key TEXT PRIMARY KEY,
                        campaign_id TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS paper_campaign_capital(
                        campaign_id TEXT PRIMARY KEY,
                        starting_equity TEXT NOT NULL,
                        starting_cash TEXT NOT NULL,
                        buying_power_multiplier TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS protective_stop_intents(
                        campaign_id TEXT NOT NULL,
                        lifecycle_id TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        role TEXT NOT NULL,
                        claimed_at TEXT NOT NULL,
                        PRIMARY KEY(campaign_id,lifecycle_id,symbol,role)
                    );
                    CREATE TABLE IF NOT EXISTS consumed_opportunities(
                        opportunity_id TEXT NOT NULL,
                        lifecycle_id TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        session TEXT,
                        episode_id TEXT,
                        status TEXT NOT NULL,
                        consumed_at TEXT NOT NULL,
                        paper_campaign_id TEXT NOT NULL,
                        PRIMARY KEY(paper_campaign_id, opportunity_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_consumed_opportunities_campaign
                        ON consumed_opportunities(paper_campaign_id, opportunity_id);
                    """
                )
                self._ensure_metadata(connection, "schema_version", str(SCHEMA_VERSION))
                self._ensure_metadata(connection, "environment", "PAPER")
                self._ensure_metadata(connection, "account_id", account_id)
                if (
                    self._metadata(connection, "environment") != "PAPER"
                    or self._metadata(connection, "account_id") != account_id
                ):
                    raise ValueError("PAPER execution store identity mismatch")
                self._ensure_initial_campaign(connection)
                self._backfill_consumed_opportunities(connection)
                self._synchronize_event_sequence_watermark(connection)
            finally:
                connection.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def persist(self, event: PaperRuntimeEvent, order: PaperOrder | None = None) -> None:
        self.persist_batch((event,), order)

    def persist_batch(
        self,
        events: Iterable[PaperRuntimeEvent],
        order: PaperOrder | None = None,
        *, orders: tuple[PaperOrder, ...] = (),
    ) -> None:
        event_values = tuple(events)
        if not event_values:
            raise ValueError("at least one PAPER runtime event is required")
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                connection.execute("BEGIN IMMEDIATE")
                campaign_id = self._active_campaign_id(connection)
                if campaign_id is None:
                    raise RuntimeError(
                        "no active PAPER campaign; start a new campaign explicitly"
                    )
                order_values = ((order,) if order is not None else ()) + orders
                serialized_events = tuple(
                    (
                        event,
                        json.dumps(
                            _event_payload(event, campaign_id), sort_keys=True,
                        ),
                    )
                    for event in event_values
                )
                existing_events = {}
                for event, payload in serialized_events:
                    if event.sequence <= 0:
                        raise ValueError("PAPER event sequence must be positive")
                    row = connection.execute(
                        "SELECT event_type,payload FROM events WHERE sequence=?",
                        (event.sequence,),
                    ).fetchone()
                    if row is None:
                        continue
                    existing_events[event.sequence] = row
                    if row[0] != event.event_type or row[1] != payload:
                        raise PaperEventConflictError(
                            "PAPER event sequence conflict at "
                            f"{event.sequence}: durable evidence differs"
                        )
                if existing_events and len(existing_events) != len(event_values):
                    raise PaperEventConflictError(
                        "PAPER event batch is only partially durable"
                    )
                retry = len(existing_events) == len(event_values)
                serialized_orders = tuple(
                    (
                        value,
                        json.dumps(
                            _order_payload(value, campaign_id), sort_keys=True,
                        ),
                    )
                    for value in order_values
                )
                if retry:
                    for value, payload in serialized_orders:
                        row = connection.execute(
                            "SELECT payload FROM orders WHERE order_id=?",
                            (value.order_id,),
                        ).fetchone()
                        if row is None or row[0] != payload:
                            raise PaperEventConflictError(
                                "PAPER event retry does not match its durable "
                                f"order mutation: {value.order_id}"
                            )
                    connection.commit()
                    return
                for value, payload in serialized_orders:
                    connection.execute(
                        "INSERT INTO orders(order_id,payload) VALUES(?,?) ON CONFLICT(order_id) DO UPDATE SET payload=excluded.payload",
                        (value.order_id, payload),
                    )
                    opportunity_id = value.request.metadata.get("opportunity_id")
                    lifecycle_id = value.request.strategy_lifecycle_id
                    if (
                        value.request.side is OrderSide.BUY
                        and opportunity_id
                        and lifecycle_id
                    ):
                        # Opportunity consumption means authoritative entry
                        # participation, not merely an attempted BUY.  A
                        # zero-fill cancellation/expiry must remain eligible
                        # for a later bounded structural lifecycle.
                        if value.filled_quantity > 0:
                            connection.execute(
                                "INSERT INTO consumed_opportunities "
                                "(opportunity_id,lifecycle_id,symbol,session,episode_id,status,consumed_at,paper_campaign_id) "
                                "VALUES(?,?,?,?,?,?,?,?) "
                                "ON CONFLICT(paper_campaign_id,opportunity_id) DO UPDATE SET "
                                "lifecycle_id=excluded.lifecycle_id,status=excluded.status,consumed_at=excluded.consumed_at",
                                (
                                    str(opportunity_id), str(lifecycle_id), value.symbol,
                                    str(value.request.metadata.get("session", "")),
                                    str(value.request.metadata.get("structural_episode_id", "")),
                                    value.status.value, value.updated_at.isoformat(), campaign_id,
                                ),
                            )
                        else:
                            connection.execute(
                                "DELETE FROM consumed_opportunities "
                                "WHERE paper_campaign_id=? AND opportunity_id=? "
                                "AND lifecycle_id=?",
                                (campaign_id, str(opportunity_id), str(lifecycle_id)),
                            )
                for event, payload in serialized_events:
                    connection.execute(
                        "INSERT INTO events(sequence,event_type,payload) VALUES(?,?,?)",
                        (event.sequence, event.event_type, payload),
                    )
                self._advance_event_sequence_watermark(
                    connection,
                    max(event.sequence for event in event_values),
                )
                connection.commit()
            except Exception:
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                connection.close()

    def claim_protective_stop_intent(
        self, *, lifecycle_id: str, symbol: str, role: str = "STOP",
    ) -> bool:
        """Persist a one-way STOP intent before dispatch; never auto-release.

        False means a previous attempt may have reached the gateway, even if
        its acknowledgment was lost. Claim persists across restart. Operator
        or authoritative reconciliation must explicitly settle its outcome;
        this method NEVER treats a missing order-book row as proof of absence.
        """
        if not all(isinstance(v, str) and v.strip() and v == v.strip()
                   for v in (lifecycle_id, symbol, role)):
            raise ValueError("protective intent identity required")
        if role != "STOP":
            raise ValueError("only STOP intent supported")
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                connection.execute("BEGIN IMMEDIATE")
                campaign = self._active_campaign_id(connection)
                if campaign is None:
                    raise RuntimeError("active PAPER campaign required")
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO protective_stop_intents "
                    "(campaign_id,lifecycle_id,symbol,role,claimed_at) "
                    "VALUES(?,?,?,?,?)",
                    (campaign, lifecycle_id, symbol, role,
                     datetime.now().astimezone().isoformat()),
                )
                connection.commit()
                return cursor.rowcount == 1
            except Exception:
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                connection.close()

    def protective_stop_intents(self) -> tuple[dict[str, str], ...]:
        """Inspect active-campaign STOP claims without settling or retrying.

        A claim records *possible dispatch*, not confirmed protection.
        In particular, an absent current order is never interpreted here as
        evidence of a broker rejection. This accessor makes no mutations.
        """
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                campaign = self._active_campaign_id(connection)
                if campaign is None:
                    return ()
                rows = connection.execute(
                    "SELECT campaign_id,lifecycle_id,symbol,role,claimed_at "
                    "FROM protective_stop_intents WHERE campaign_id=? "
                    "ORDER BY claimed_at,lifecycle_id,symbol,role",
                    (campaign,),
                ).fetchall()
                return tuple(
                    {
                        "campaign_id": row[0],
                        "lifecycle_id": row[1],
                        "symbol": row[2],
                        "role": row[3],
                        "claimed_at": row[4],
                    }
                    for row in rows
                )
            finally:
                connection.close()

    def protective_stop_intent_evidence(self) -> tuple[dict[str, object], ...]:
        """Read-only local ledger evidence; never settle/retry a STOP claim.

        The two snapshots are diagnostic, not an atomic gateway handshake.
        Even a matching locally working STOP cannot prove which invocation
        generated a claim or whether an uncertain prior dispatch settled.
        """
        from app.paper_gateway.protective_stop_evidence import (
            classify_protective_stop_intents,
        )

        return classify_protective_stop_intents(
            self.protective_stop_intents(), self.orders(),
        )

    def reserve_event_sequences(self, count: int = 1) -> tuple[int, ...]:
        """Reserve globally unique event sequences in one durable transaction.

        Reservations intentionally survive a later event-write failure.  That
        can leave a sequence gap, but it prevents reuse after an ambiguous
        commit, process crash, or concurrent writer allocation.
        """
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValueError("event sequence reservation count must be positive")
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                connection.execute("BEGIN IMMEDIATE")
                current = self._event_sequence_watermark(connection)
                end = current + count
                self._set_metadata(
                    connection, EVENT_SEQUENCE_WATERMARK_KEY, str(end),
                )
                connection.commit()
                return tuple(range(current + 1, end + 1))
            except Exception:
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                connection.close()

    @property
    def event_sequence_watermark(self) -> int:
        """Return the global allocation watermark, not campaign replay state."""
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                return self._event_sequence_watermark(connection)
            finally:
                connection.close()

    def orders(self) -> tuple[PaperOrder, ...]:
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                # Use the same read transaction/connection for campaign
                # identity and rows. A separate active_campaign_id connection
                # could observe an intervening rollover from another process.
                connection.execute("BEGIN")
                active_campaign = self._active_campaign_id(connection)
                rows = connection.execute(
                    "SELECT payload FROM orders ORDER BY order_id"
                ).fetchall()
                values = [json.loads(row[0]) for row in rows]
                return tuple(
                    _order_from_payload(value) for value in values
                    if _payload_campaign(value) == active_campaign
                )
            finally:
                connection.close()

    def events(self) -> tuple[PaperRuntimeEvent, ...]:
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                connection.execute("BEGIN")
                active_campaign = self._active_campaign_id(connection)
                rows = connection.execute(
                    "SELECT payload FROM events ORDER BY sequence"
                ).fetchall()
                values = [json.loads(row[0]) for row in rows]
                # Validate every durable row before applying the active
                # campaign filter; corruption must fail closed even when the
                # row belongs to legacy history.
                parsed = tuple(_event_from_payload(value) for value in values)
                return tuple(
                    event for event, value in zip(parsed, values)
                    if _payload_campaign(value) == active_campaign
                )
            finally:
                connection.close()

    @property
    def active_campaign_id(self) -> str | None:
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                return self._active_campaign_id(connection)
            finally:
                connection.close()

    def historical_orders(self) -> tuple[PaperOrder, ...]:
        return self._all_orders()

    def consumed_opportunity(self, opportunity_id: str) -> dict[str, str] | None:
        """Return the durable PAPER consumption marker for one opportunity."""
        normalized = str(opportunity_id).strip()
        if not normalized:
            return None
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                row = connection.execute(
                    "SELECT opportunity_id,lifecycle_id,symbol,session,episode_id,status,consumed_at "
                    "FROM consumed_opportunities WHERE paper_campaign_id=? AND opportunity_id=?",
                    (self._active_campaign_id(connection), normalized),
                ).fetchone()
                if row is None:
                    return None
                return {
                    "opportunity_id": row[0], "lifecycle_id": row[1],
                    "symbol": row[2], "session": row[3] or "",
                    "episode_id": row[4] or "", "status": row[5],
                    "consumed_at": row[6],
                }
            finally:
                connection.close()

    def historical_events(self) -> tuple[PaperRuntimeEvent, ...]:
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                rows = connection.execute("SELECT payload FROM events ORDER BY sequence").fetchall()
                return tuple(_event_from_payload(json.loads(row[0])) for row in rows)
            finally:
                connection.close()

    def campaigns(self) -> tuple[dict[str, str | None], ...]:
        """Return campaign metadata for audit/research, newest first."""
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                rows = connection.execute(
                    "SELECT campaign_id,status,started_at,ended_at,reason FROM paper_campaigns ORDER BY started_at"
                ).fetchall()
                if not rows and self._has_legacy_rows(connection):
                    rows = [
                        (
                            LEGACY_PAPER_CAMPAIGN_ID, "HISTORICAL", None, None,
                            "pre-campaign legacy data",
                        )
                    ]
                return tuple(
                    {
                        "campaign_id": row[0], "status": row[1],
                        "started_at": row[2], "ended_at": row[3],
                        "reason": row[4],
                    }
                    for row in rows
                )
            finally:
                connection.close()

    def active_campaign_capital(self) -> dict[str, Decimal] | None:
        """Return immutable starting-capital metadata for the active campaign."""
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                campaign_id = self._active_campaign_id(connection)
                if campaign_id is None:
                    return None
                row = connection.execute(
                    "SELECT starting_equity,starting_cash,buying_power_multiplier FROM paper_campaign_capital WHERE campaign_id=?",
                    (campaign_id,),
                ).fetchone()
                if row is None:
                    return {
                        "starting_equity": DEFAULT_ATLAS_PAPER_STARTING_CASH,
                        "starting_cash": DEFAULT_ATLAS_PAPER_STARTING_CASH,
                        "buying_power_multiplier": Decimal("1"),
                    }
                return {
                    "starting_equity": Decimal(row[0]),
                    "starting_cash": Decimal(row[1]),
                    "buying_power_multiplier": Decimal(row[2]),
                }
            finally:
                connection.close()

    def start_new_paper_campaign(
        self, *, operation_key: str, campaign_id: str | None = None,
        started_at: datetime | None = None, reason: str = "explicit-rollover",
        starting_equity: Decimal = DEFAULT_ATLAS_PAPER_STARTING_CASH,
        starting_cash: Decimal = DEFAULT_ATLAS_PAPER_STARTING_CASH,
        buying_power_multiplier: Decimal = Decimal("1"),
    ) -> str:
        """Create an auditable active campaign without rewriting old rows."""
        if not operation_key.strip():
            raise ValueError("operation_key is required")
        if not all(_valid_nonnegative(value) for value in (starting_equity, starting_cash)):
            raise ValueError("starting capital must be finite and nonnegative")
        if not _valid_positive(buying_power_multiplier):
            raise ValueError("buying_power_multiplier must be positive")
        campaign_id = campaign_id or f"paper-{uuid4().hex}"
        started_at = started_at or datetime.now().astimezone()
        if started_at.tzinfo is None or started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                connection.execute("BEGIN IMMEDIATE")
                prior = connection.execute(
                    "SELECT campaign_id FROM paper_campaign_operations WHERE operation_key=?",
                    (operation_key,),
                ).fetchone()
                if prior is not None:
                    connection.commit()
                    return str(prior[0])
                active = self._active_campaign_id(connection)
                if active is not None:
                    connection.execute(
                        "UPDATE paper_campaigns SET status='ENDED', ended_at=? WHERE campaign_id=? AND status='ACTIVE'",
                        (started_at.isoformat(), active),
                    )
                if active is None and self._has_legacy_rows(connection):
                    connection.execute(
                        "INSERT OR IGNORE INTO paper_campaigns VALUES(?,?,?,?,?)",
                        (LEGACY_PAPER_CAMPAIGN_ID, "HISTORICAL", started_at.isoformat(), started_at.isoformat(), "pre-campaign legacy data"),
                    )
                connection.execute(
                    "INSERT INTO paper_campaigns VALUES(?,?,?,?,?)",
                    (campaign_id, "ACTIVE", started_at.isoformat(), None, reason),
                )
                connection.execute(
                    "INSERT INTO paper_campaign_capital VALUES(?,?,?,?)",
                    (campaign_id, str(starting_equity), str(starting_cash), str(buying_power_multiplier)),
                )
                self._set_metadata(connection, "active_campaign_id", campaign_id)
                connection.execute(
                    "INSERT INTO paper_campaign_operations VALUES(?,?,?)",
                    (operation_key, campaign_id, started_at.isoformat()),
                )
                connection.commit()
                return campaign_id
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def _all_orders(self) -> tuple[PaperOrder, ...]:
        with self._lock:
            self._require_open()
            connection = self._open_connection()
            try:
                rows = connection.execute("SELECT payload FROM orders ORDER BY order_id").fetchall()
                return tuple(_order_from_payload(json.loads(row[0])) for row in rows)
            finally:
                connection.close()

    def _ensure_initial_campaign(self, connection: sqlite3.Connection) -> None:
        if self._metadata_optional(connection, "active_campaign_id") is not None:
            return
        if self._has_legacy_rows(connection):
            return
        now = datetime.now().astimezone().isoformat()
        campaign_id = f"paper-{uuid4().hex}"
        connection.execute("INSERT INTO paper_campaigns VALUES(?,?,?,?,?)", (campaign_id, "ACTIVE", now, None, "initial-empty-store"))
        connection.execute(
            "INSERT INTO paper_campaign_capital VALUES(?,?,?,?)",
            (campaign_id, str(DEFAULT_ATLAS_PAPER_STARTING_CASH), str(DEFAULT_ATLAS_PAPER_STARTING_CASH), "1"),
        )
        self._set_metadata(connection, "active_campaign_id", campaign_id)

    def _synchronize_event_sequence_watermark(
        self, connection: sqlite3.Connection,
    ) -> None:
        """Migrate only allocator metadata; never rewrite legacy evidence."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            durable_max = int(
                connection.execute(
                    "SELECT COALESCE(MAX(sequence),0) FROM events"
                ).fetchone()[0]
            )
            recorded = self._metadata_optional(
                connection, EVENT_SEQUENCE_WATERMARK_KEY,
            )
            watermark = max(durable_max, int(recorded or 0))
            self._set_metadata(
                connection, EVENT_SEQUENCE_WATERMARK_KEY, str(watermark),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    @classmethod
    def _event_sequence_watermark(cls, connection: sqlite3.Connection) -> int:
        recorded = cls._metadata_optional(
            connection, EVENT_SEQUENCE_WATERMARK_KEY,
        )
        durable_max = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM events"
            ).fetchone()[0]
        )
        return max(durable_max, int(recorded or 0))

    @classmethod
    def _advance_event_sequence_watermark(
        cls, connection: sqlite3.Connection, sequence: int,
    ) -> None:
        current = cls._event_sequence_watermark(connection)
        recorded = int(
            cls._metadata_optional(
                connection, EVENT_SEQUENCE_WATERMARK_KEY,
            ) or 0
        )
        desired = max(current, sequence)
        if desired > recorded:
            cls._set_metadata(
                connection, EVENT_SEQUENCE_WATERMARK_KEY, str(desired),
            )

    @staticmethod
    def _backfill_consumed_opportunities(connection: sqlite3.Connection) -> None:
        campaign_id = DurablePaperExecutionStore._active_campaign_id(connection)
        if campaign_id is None:
            return
        for (payload,) in connection.execute("SELECT payload FROM orders"):
            order = _order_from_payload(json.loads(payload))
            if order.request.side is not OrderSide.BUY:
                continue
            opportunity_id = order.request.metadata.get("opportunity_id")
            lifecycle_id = order.request.strategy_lifecycle_id
            if not opportunity_id or not lifecycle_id or order.filled_quantity <= 0:
                continue
            connection.execute(
                "INSERT OR IGNORE INTO consumed_opportunities "
                "(opportunity_id,lifecycle_id,symbol,session,episode_id,status,consumed_at,paper_campaign_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (str(opportunity_id), str(lifecycle_id), order.symbol,
                 str(order.request.metadata.get("session", "")),
                 str(order.request.metadata.get("structural_episode_id", "")),
                 order.status.value, order.updated_at.isoformat(), campaign_id),
            )

    @staticmethod
    def _has_legacy_rows(connection: sqlite3.Connection) -> bool:
        return bool(connection.execute("SELECT 1 FROM events LIMIT 1").fetchone() or connection.execute("SELECT 1 FROM orders LIMIT 1").fetchone())

    @staticmethod
    def _metadata_optional(connection: sqlite3.Connection, key: str) -> str | None:
        row = connection.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    @classmethod
    def _active_campaign_id(cls, connection: sqlite3.Connection) -> str | None:
        return cls._metadata_optional(connection, "active_campaign_id")

    @staticmethod
    def _set_metadata(connection: sqlite3.Connection, key: str, value: str) -> None:
        connection.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def _open_connection(self, *, initialize: bool = False) -> sqlite3.Connection:
        if self._read_only:
            from urllib.parse import quote
            uri = "file:" + quote(str(self.path.resolve()), safe="/:") + "?mode=ro"
            connection = sqlite3.connect(
                uri, uri=True, timeout=self._busy_timeout_seconds,
                isolation_level=None,
            )
            try:
                connection.execute("PRAGMA query_only=ON")
                return connection
            except Exception:
                connection.close()
                raise
        connection = self._connection_factory(
            str(self.path),
            timeout=self._busy_timeout_seconds,
            isolation_level=None,
        )
        try:
            if initialize:
                connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            return connection
        except Exception:
            connection.close()
            raise

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("PAPER execution store is closed")

    @staticmethod
    def _metadata(connection: sqlite3.Connection, key: str) -> str:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            raise ValueError(f"missing PAPER execution metadata: {key}")
        return row[0]

    @staticmethod
    def _ensure_metadata(
        connection: sqlite3.Connection, key: str, value: str
    ) -> None:
        existing = connection.execute(
            "SELECT value FROM metadata WHERE key=?", (key,)
        ).fetchone()
        if existing is None:
            connection.execute("INSERT INTO metadata VALUES(?,?)", (key, value))
        elif key == "schema_version" and existing[0] != value:
            raise ValueError("unsupported PAPER execution store schema")


def _order_payload(order: PaperOrder, campaign_id: str) -> dict:
    return {
        "paper_campaign_id": campaign_id,
        "order_id": order.order_id, "status": order.status.value,
        "created_at": order.created_at.isoformat(), "updated_at": order.updated_at.isoformat(),
        "filled_quantity": str(order.filled_quantity),
        "average_fill_price": None if order.average_fill_price is None else str(order.average_fill_price),
        "rejection_reason": order.rejection_reason,
        "terminal_reason": (
            None if order.terminal_reason is None else order.terminal_reason.value
        ),
        "request": {
            "symbol": order.request.symbol, "asset_class": order.request.asset_class.value,
            "side": order.request.side.value, "order_type": order.request.order_type.value,
            "quantity": str(order.request.quantity), "time_in_force": order.request.time_in_force.value,
            "limit_price": None if order.request.limit_price is None else str(order.request.limit_price),
            "stop_price": None if order.request.stop_price is None else str(order.request.stop_price),
            "client_order_id": order.request.client_order_id,
            "strategy_lifecycle_id": order.request.strategy_lifecycle_id,
            "structural_stop_price": (
                None
                if order.request.structural_stop_price is None
                else str(order.request.structural_stop_price)
            ),
            "execution_reason": order.request.execution_reason,
            "entry_valid_until": (
                None
                if order.request.entry_valid_until is None
                else order.request.entry_valid_until.isoformat()
            ),
            "metadata": dict(order.request.metadata),
        },
        "fills": [_fill_payload(fill) for fill in order.fills],
    }


def _order_from_payload(value: dict) -> PaperOrder:
    request = value["request"]
    return PaperOrder(
        order_id=value["order_id"], status=OrderStatus(value["status"]),
        created_at=datetime.fromisoformat(value["created_at"]), updated_at=datetime.fromisoformat(value["updated_at"]),
        filled_quantity=Decimal(value["filled_quantity"]),
        average_fill_price=None if value["average_fill_price"] is None else Decimal(value["average_fill_price"]),
        rejection_reason=value["rejection_reason"],
        terminal_reason=(
            None
            if value.get("terminal_reason") is None
            else OrderTerminalReason(value["terminal_reason"])
        ),
        request=OrderRequest(
            symbol=request["symbol"], asset_class=AssetClass(request["asset_class"]),
            side=OrderSide(request["side"]), order_type=OrderType(request["order_type"]),
            quantity=Decimal(request["quantity"]), time_in_force=TimeInForce(request["time_in_force"]),
            limit_price=None if request["limit_price"] is None else Decimal(request["limit_price"]),
            stop_price=None if request["stop_price"] is None else Decimal(request["stop_price"]),
            client_order_id=request["client_order_id"],
            strategy_lifecycle_id=request.get("strategy_lifecycle_id"),
            structural_stop_price=(
                None
                if request.get("structural_stop_price") is None
                else Decimal(request["structural_stop_price"])
            ),
            execution_reason=request.get("execution_reason"),
            entry_valid_until=(
                None
                if request.get("entry_valid_until") is None
                else datetime.fromisoformat(request["entry_valid_until"])
            ),
            metadata=request.get("metadata", {}),
        ),
        fills=tuple(_fill_from_payload(fill) for fill in value["fills"]),
    )


def _fill_payload(fill: Fill) -> dict:
    return {"fill_id": fill.fill_id, "order_id": fill.order_id, "quantity": str(fill.quantity), "price": str(fill.price), "timestamp": fill.timestamp.isoformat(), "commission": str(fill.commission), "slippage": str(fill.slippage), "venue": fill.venue, "liquidity_flag": fill.liquidity_flag}


def _fill_from_payload(value: dict) -> Fill:
    return Fill(fill_id=value["fill_id"], order_id=value["order_id"], quantity=Decimal(value["quantity"]), price=Decimal(value["price"]), timestamp=datetime.fromisoformat(value["timestamp"]), commission=Decimal(value["commission"]), slippage=Decimal(value["slippage"]), venue=value["venue"], liquidity_flag=value["liquidity_flag"])


def _event_payload(event: PaperRuntimeEvent, campaign_id: str) -> dict:
    order = event.order
    return {"paper_campaign_id": campaign_id, "sequence": event.sequence, "event_type": event.event_type, "timestamp": event.timestamp.isoformat(), "message": event.message, "cycle": event.cycle, "symbol": event.symbol, "source": event.source, "order": None if order is None else {"order_id": order.order_id, "symbol": order.symbol, "side": order.side, "quantity": order.quantity, "status": order.status, "updated_at": order.updated_at.isoformat(), "order_type": order.order_type, "limit_price": order.limit_price, "stop_price": order.stop_price, "filled_quantity": order.filled_quantity, "remaining_quantity": order.remaining_quantity, "average_fill_price": order.average_fill_price, "submitted_at": None if order.submitted_at is None else order.submitted_at.isoformat(), "lifecycle_id": order.lifecycle_id, "execution_reason": order.execution_reason, "execution_source": order.execution_source, "structural_stop_price": order.structural_stop_price}, "fill": None if event.fill is None else {"request_id": event.fill.request_id, "symbol": event.fill.symbol, "side": event.fill.side, "quantity": str(event.fill.quantity), "fill_price": str(event.fill.fill_price), "notional": str(event.fill.notional), "realized_pnl": str(event.fill.realized_pnl), "timestamp": event.fill.timestamp.isoformat()}}


def _payload_campaign(value: dict) -> str:
    return str(value.get("paper_campaign_id") or LEGACY_PAPER_CAMPAIGN_ID)


def _valid_nonnegative(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value >= 0


def _valid_positive(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _event_from_payload(value: dict) -> PaperRuntimeEvent:
    order = value["order"]
    fill = value["fill"]
    return PaperRuntimeEvent(
        sequence=value["sequence"], timestamp=datetime.fromisoformat(value["timestamp"]), event_type=value.get("event_type", "ORDER_REPLAY"), message=value["message"], cycle=value["cycle"], symbol=value["symbol"], source="paper-execution-replay",
        order=None if order is None else OperationsOrder(order_id=order["order_id"], symbol=order["symbol"], side=order["side"], quantity=order["quantity"], status=order["status"], updated_at=datetime.fromisoformat(order["updated_at"]), order_type=order.get("order_type"), limit_price=order.get("limit_price"), stop_price=order.get("stop_price"), filled_quantity=order.get("filled_quantity"), remaining_quantity=order.get("remaining_quantity"), average_fill_price=order.get("average_fill_price"), submitted_at=None if order.get("submitted_at") is None else datetime.fromisoformat(order["submitted_at"]), lifecycle_id=order.get("lifecycle_id"), execution_reason=order.get("execution_reason"), execution_source=order.get("execution_source"), structural_stop_price=order.get("structural_stop_price")),
        fill=None if fill is None else PaperFill(request_id=fill["request_id"], symbol=fill["symbol"], side=fill["side"], quantity=Decimal(fill["quantity"]), fill_price=Decimal(fill["fill_price"]), notional=Decimal(fill["notional"]), realized_pnl=Decimal(fill["realized_pnl"]), timestamp=datetime.fromisoformat(fill["timestamp"])),
    )


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_SECONDS",
    "DurablePaperExecutionStore",
    "PaperEventConflictError",
    "EVENT_SEQUENCE_WATERMARK_KEY",
    "SCHEMA_VERSION",
    "LEGACY_PAPER_CAMPAIGN_ID",
    "NO_ACTIVE_PAPER_CAMPAIGN_ID",
    "DEFAULT_ATLAS_PAPER_STARTING_CASH",
]
