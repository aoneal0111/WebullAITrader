"""Recovery preserves bars and identity without decoding unrelated capture history."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import sqlite3
import tracemalloc
from threading import Event, Thread
import pytest

from app.strategies.warrior_momentum.desktop_sidecar import WarriorDesktopSidecar
from app.strategies.warrior_momentum.forward_models import CaptureRecord, CaptureRecordType
from app.strategies.warrior_momentum.forward_store import ForwardCaptureStore
from app.strategies.warrior_momentum.forward_queue import ForwardCaptureWriter
from app.strategies.warrior_momentum.forward_runtime import WarriorForwardCaptureService
from app.strategies.warrior_momentum.shadow_analysis import ShadowOpportunityAnalyzer

NOW = datetime(2026, 11, 16, 18, tzinfo=UTC)


def record(kind, payload, index=0, symbol='XYZ'):
    return CaptureRecord.create(kind, symbol, NOW + timedelta(minutes=index), payload)


def bar(index, fingerprint=None):
    payload = dict(bar_timestamp=(NOW + timedelta(minutes=index)).isoformat(),
                   open='10', high='11', low='9', close='10', volume='100')
    if fingerprint is not None:
        payload['configuration_fingerprint'] = fingerprint
    return record(CaptureRecordType.MINUTE_BAR, payload, index)


def test_recovery_filters_diagnostics_retains_legacy_identity_and_newest_120(tmp_path):
    sidecar = WarriorDesktopSidecar(enabled=True, storage_path=tmp_path/'capture.sqlite3')
    fingerprint = sidecar.configuration_fingerprint
    store = ForwardCaptureStore(sidecar.storage_path)
    rows = [record(CaptureRecordType.OBSERVATION_SESSION,
                   dict(action='START', configuration_fingerprint=fingerprint))]
    rows.extend(record(CaptureRecordType.LATENCY_DIAGNOSTIC, dict(index=i), i)
                for i in range(3000))
    # Reverse arrival order must not evict newer bars during streaming recovery.
    rows.extend(bar(i) for i in reversed(range(150)))
    rows.append(record(CaptureRecordType.OBSERVATION_SESSION, dict(action='END'), 151))
    rows.append(bar(152))  # unbound legacy bar must not inherit after END
    rows.append(bar(153, 'another-configuration'))
    rows.append(bar(154, fingerprint))  # direct identity remains recoverable
    store.append_batch(tuple(rows))
    sidecar._store = store
    sidecar._restore_bars()
    values = sidecar._bars['XYZ']
    assert len(values) == 120
    assert values[0].timestamp == NOW + timedelta(minutes=31)
    assert values[-1].timestamp == NOW + timedelta(minutes=154)
    assert values[-1].close == Decimal('10')
    assert store.records_materialized_total() == 155
    assert store.count() == 3155



def test_recovery_query_never_sorts_capture_payload_history(tmp_path):
    store = ForwardCaptureStore(tmp_path / 'capture.sqlite3')
    with sqlite3.connect(store.path) as db:
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT schema_version,record_id,record_type,"
            "symbol,timestamp,payload_json FROM capture_records NOT INDEXED "
            "WHERE record_type IN (?,?) ORDER BY sequence",
            (CaptureRecordType.MINUTE_BAR.value,
             CaptureRecordType.OBSERVATION_SESSION.value),
        ).fetchall()
    assert not any("TEMP B-TREE" in row[3].upper() for row in plan)


def test_recovery_cancellation_closes_sqlite_reader(tmp_path):
    store = ForwardCaptureStore(tmp_path / 'capture.sqlite3')
    store.append_batch(tuple(bar(i) for i in range(30)))
    signal = [False]
    generator = store.records_for_bar_recovery(cancelled=lambda: signal[0])
    first = next(generator)
    assert first.record_type is CaptureRecordType.MINUTE_BAR
    signal[0] = True
    with pytest.raises(RuntimeError, match='recovery cancelled'):
        next(generator)
    # Closing the generator releases its read connection on Windows.
    generator.close()
    assert store.count() == 30


def test_recovery_rejects_pre_cancelled_start(tmp_path):
    sidecar = WarriorDesktopSidecar(
        enabled=True, storage_path=tmp_path / 'capture.sqlite3',
    )
    sidecar._store = ForwardCaptureStore(sidecar.storage_path)
    sidecar._bar_recovery_cancel.set()
    with pytest.raises(RuntimeError, match='recovery cancelled'):
        sidecar._restore_bars()


def test_stop_interrupts_recovery_while_processing_lock_is_held(tmp_path, monkeypatch):
    sidecar = WarriorDesktopSidecar(
        enabled=True, storage_path=tmp_path / 'capture.sqlite3',
    )
    store = ForwardCaptureStore(sidecar.storage_path)
    sidecar._store = store
    started, allow_next = Event(), Event()
    failures = []

    def interrupted_records(*, cancelled):
        yield bar(1, sidecar.configuration_fingerprint)
        started.set()
        if not allow_next.wait(timeout=3):
            raise AssertionError('test recovery was not released')
        yield bar(2, sidecar.configuration_fingerprint)

    monkeypatch.setattr(store, 'records_for_bar_recovery', interrupted_records)

    def recovering():
        try:
            with sidecar._processing_lock:
                sidecar._restore_bars()
        except RuntimeError as exc:
            failures.append(str(exc))

    recovery_thread = Thread(target=recovering, daemon=True)
    recovery_thread.start()
    assert started.wait(timeout=3)
    # STOP sets cancellation before it attempts to acquire processing lock.
    stop_thread = Thread(target=sidecar.stop, daemon=True)
    stop_thread.start()
    try:
        assert sidecar._bar_recovery_cancel.wait(timeout=3)
    finally:
        allow_next.set()
        recovery_thread.join(timeout=3)
        stop_thread.join(timeout=3)
    assert not recovery_thread.is_alive()
    assert not stop_thread.is_alive()
    assert failures == ['Warrior bar recovery cancelled']


def test_recovery_stream_memory_stays_bounded_with_large_unrelated_history(tmp_path):
    sidecar = WarriorDesktopSidecar(
        enabled=True, storage_path=tmp_path / 'capture.sqlite3',
    )
    store = ForwardCaptureStore(sidecar.storage_path)
    fp = sidecar.configuration_fingerprint
    # Large unrelated diagnostic volume must not be decoded as bar history.
    for start in range(0, 12000, 1000):
        diagnostics = tuple(
            record(CaptureRecordType.LATENCY_DIAGNOSTIC,
                   dict(index=i, filler='x' * 512), i)
            for i in range(start, start + 1000)
        )
        store.append_batch(diagnostics)
    store.append_batch(tuple(bar(i, fp) for i in reversed(range(160))))
    sidecar._store = store

    tracemalloc.start()
    try:
        sidecar._restore_bars()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert store.records_materialized_total() == 160
    assert len(sidecar._bars['XYZ']) == 120
    assert sidecar._bars['XYZ'][0].timestamp == NOW + timedelta(minutes=40)
    assert peak < 12 * 1024 * 1024


def test_recovery_memory_with_many_symbols_and_out_of_order_bars(tmp_path):
    sidecar = WarriorDesktopSidecar(
        enabled=True, storage_path=tmp_path / 'capture.sqlite3',
    )
    store = ForwardCaptureStore(sidecar.storage_path)
    fingerprint = sidecar.configuration_fingerprint
    symbols = 50
    per_symbol = 140
    # Construct in modest batches; tracemalloc measures only the recovery path.
    for first in range(0, symbols * per_symbol, 500):
        rows = []
        for position in range(first, min(first + 500, symbols * per_symbol)):
            symbol_index, number = divmod(position, per_symbol)
            rows.append(record(
                CaptureRecordType.MINUTE_BAR,
                dict(
                    configuration_fingerprint=fingerprint,
                    bar_timestamp=(NOW + timedelta(minutes=per_symbol - number)).isoformat(),
                    open='10', high='11', low='9', close='10', volume='100',
                ),
                index=position, symbol=f'S{symbol_index:03d}',
            ))
        store.append_batch(tuple(rows))
    sidecar._store = store
    tracemalloc.start()
    try:
        sidecar._restore_bars()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(sidecar._bars) == symbols
    assert all(len(bars) == 120 for bars in sidecar._bars.values())
    assert all(
        bars[0].timestamp == NOW + timedelta(minutes=21)
        and bars[-1].timestamp == NOW + timedelta(minutes=140)
        for bars in sidecar._bars.values()
    )
    assert store.records_materialized_total() == symbols * per_symbol
    assert peak < 24 * 1024 * 1024


def test_runtime_recovery_streams_without_full_history_materialization(tmp_path, monkeypatch):
    store = ForwardCaptureStore(tmp_path / 'runtime-recovery.sqlite3')
    fp = 'test-runtime-fingerprint'
    for start in range(0, 6000, 500):
        store.append_batch(tuple(
            record(
                CaptureRecordType.LATENCY_DIAGNOSTIC,
                dict(index=i, filler='x' * 400), index=i,
            ) for i in range(start, start + 500)
        ))
    store.append_batch(tuple(bar(i, fp) for i in reversed(range(160))))

    def forbid_unbounded_records(*args, **kwargs):
        raise AssertionError('runtime recovery must not call store.records()')

    monkeypatch.setattr(store, 'records', forbid_unbounded_records)
    writer = ForwardCaptureWriter(store)
    tracemalloc.start()
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint=fp,
        )
        _, peak = tracemalloc.get_traced_memory()
        observed = sorted(
            stamp for symbol, stamp in service._seen_bars if symbol == 'XYZ'
        )
    finally:
        tracemalloc.stop()
        writer.close()
    assert len(observed) == 120
    assert observed[0] == NOW + timedelta(minutes=40)
    assert observed[-1] == NOW + timedelta(minutes=159)
    assert peak < 12 * 1024 * 1024
    # SQL must discard unrelated diagnostic payloads before object creation.
    assert store.records_materialized_total() == 160


def test_runtime_recovery_inherits_legacy_session_identity(tmp_path):
    store = ForwardCaptureStore(tmp_path / 'legacy-runtime.sqlite3')
    fp = 'legacy-fingerprint'
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION,
               dict(action='START', configuration_fingerprint=fp)),
        bar(1),
        record(CaptureRecordType.OBSERVATION_SESSION,
               dict(action='END'), 2),
        bar(3),
    ))
    writer = ForwardCaptureWriter(store)
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint=fp,
        )
        assert service._seen_bars == {('XYZ', NOW + timedelta(minutes=1))}
    finally:
        writer.close()


def test_runtime_recovery_cancelled_before_read_releases_connection(tmp_path):
    store = ForwardCaptureStore(tmp_path / 'cancel-runtime.sqlite3')
    store.append_batch(tuple(bar(i) for i in range(20)))
    generator = store.stream_records_for_runtime_recovery(
        cancelled=lambda: True,
    )
    with pytest.raises(RuntimeError, match='runtime recovery cancelled'):
        next(generator)
    generator.close()
    assert store.count() == 20


def test_runtime_recovery_cancelled_between_buffered_records(tmp_path):
    store = ForwardCaptureStore(tmp_path / 'cancel-runtime-batch.sqlite3')
    store.append_batch(tuple(bar(i) for i in range(30)))
    signal = [False]
    generator = store.stream_records_for_runtime_recovery(
        cancelled=lambda: signal[0],
    )
    assert next(generator).record_type is CaptureRecordType.MINUTE_BAR
    signal[0] = True
    with pytest.raises(RuntimeError, match='runtime recovery cancelled'):
        next(generator)
    generator.close()
    assert store.count() == 30


def test_shadow_recovery_does_not_materialize_full_capture_history(tmp_path, monkeypatch):
    store = ForwardCaptureStore(tmp_path / 'shadow-stream.sqlite3')
    for start in range(0, 5000, 500):
        store.append_batch(tuple(record(
            CaptureRecordType.LATENCY_DIAGNOSTIC,
            dict(index=i, filler='x' * 400), i,
        ) for i in range(start, start + 500)))

    def forbid_records(*args, **kwargs):
        raise AssertionError('shadow startup must not call unbounded store.records()')

    monkeypatch.setattr(store, 'records', forbid_records)
    tracemalloc.start()
    try:
        analyzer = ShadowOpportunityAnalyzer(
            store, configuration_fingerprint='target-fingerprint',
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert analyzer._active == {}
    assert store.records_materialized_total() == 0
    assert peak < 12 * 1024 * 1024


def test_synthetic_benchmark_reports_process_working_set_on_windows():
    import os
    from tools.atlas_pr161_synthetic_startup_benchmark import _rss_bytes

    rss = _rss_bytes()
    if os.name == "nt":
        assert isinstance(rss, int) and rss > 0
    elif rss is not None:
        assert isinstance(rss, int) and rss > 0


def test_shadow_first_pass_skips_lifecycle_payloads_and_bars(tmp_path):
    from contextlib import closing

    store = ForwardCaptureStore(tmp_path / 'shadow-only.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'active'}),
        record(CaptureRecordType.PAPER_FILL, {'lifecycle_id': 'must-not-decode'}, 1),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'must-not-decode'}, 2),
        bar(3, 'active'),
        record(CaptureRecordType.SHADOW_EVALUATION,
               {'shadow_version': 'PHASE_A'}, 4),
        record(CaptureRecordType.SHADOW_OUTCOME,
               {'shadow_version': 'PHASE_A'}, 5),
        record(CaptureRecordType.OBSERVATION_SESSION, {'action': 'END'}, 6),
    ))
    with closing(store.stream_records_for_runtime_recovery(
        shadow_only=True, include_bars=False,
    )) as source:
        observed = tuple(source)
    assert [record.record_type for record in observed] == [
        CaptureRecordType.OBSERVATION_SESSION,
        CaptureRecordType.SHADOW_EVALUATION,
        CaptureRecordType.SHADOW_OUTCOME,
        CaptureRecordType.OBSERVATION_SESSION,
    ]
    assert store.records_materialized_total() == 4


def test_actual_startup_sql_plans_do_not_sort_historical_payloads(tmp_path, monkeypatch):
    """Capture executed SELECTs, rather than checking a copied query string."""
    from contextlib import closing

    store = ForwardCaptureStore(tmp_path / 'query-plan.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'fp'}),
        bar(1, 'fp'),
        record(CaptureRecordType.SHADOW_EVALUATION,
               {'shadow_version': 'PHASE_A'}, 2),
        record(CaptureRecordType.SHADOW_OUTCOME,
               {'shadow_version': 'PHASE_A'}, 3),
        record(CaptureRecordType.PAPER_FILL,
               {'lifecycle_id': 'identity-only'}, 4),
    ))
    captured = []
    original_connect = store._connect

    def trace_connection():
        connection = original_connect()
        connection.set_trace_callback(
            lambda sql: captured.append(sql)
            if sql.lstrip().upper().startswith('SELECT SCHEMA_VERSION,RECORD_ID')
            else None
        )
        return connection

    monkeypatch.setattr(store, '_connect', trace_connection)
    with closing(store.records_for_bar_recovery()) as reader:
        tuple(reader)
    with closing(store.stream_records_for_runtime_recovery()) as reader:
        tuple(reader)
    with closing(store.stream_records_for_runtime_recovery(
        shadow_only=True, include_bars=False,
    )) as reader:
        tuple(reader)

    assert len(captured) == 3
    with sqlite3.connect(store.path) as connection:
        for position, statement in enumerate(captured):
            plan = connection.execute('EXPLAIN QUERY PLAN ' + statement).fetchall()
            details = ' '.join(str(row[3]).upper() for row in plan)
            assert 'TEMP B-TREE' not in details
            assert 'SCAN CAPTURE_RECORDS' in details
            if position == 0:
                # Bars/session boundaries must be scanned in sequence order
                # through the selective PARTIAL index. Neither a full scan
                # of diagnostic payloads nor a temp sorting B-tree is allowed.
                assert 'CAPTURE_BAR_RECOVERY_SEQUENCE' in details
                assert 'CAPTURE_TYPE_TIME' not in details
            else:
                # Runtime recovery still uses sequence scans so PAPER fills
                # and protection events are not skipped on restart.
                assert 'USING INDEX' not in details


def test_runtime_reader_preserves_paper_lifecycle_evidence_and_sql_order(tmp_path):
    from contextlib import closing

    store = ForwardCaptureStore(tmp_path / 'lifecycle-stream.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'old'}),
        record(CaptureRecordType.DECISION,
               {'lifecycle_id': 'campaign-1-same-lifecycle',
                'generation_id': 'old-generation'}, 1),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'ENTRY', 'lifecycle_id': 'campaign-1-same-lifecycle',
                'filled_shares': '10'}, 2),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'campaign-1-same-lifecycle',
                'phase': 'ACTIVE'}, 3),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'EXIT', 'lifecycle_id': 'campaign-1-same-lifecycle',
                'filled_shares': '5'}, 4),
        record(CaptureRecordType.OBSERVATION_SESSION, {'action': 'END'}, 5),
        record(CaptureRecordType.LATENCY_DIAGNOSTIC,
               {'index': 1, 'unrelated': True}, 6),
    ))
    with closing(store.stream_records_for_runtime_recovery()) as reader:
        observed = tuple(reader)

    assert [r.record_type for r in observed] == [
        CaptureRecordType.OBSERVATION_SESSION,
        CaptureRecordType.DECISION,
        CaptureRecordType.PAPER_FILL,
        CaptureRecordType.MANAGEMENT_CONTEXT,
        CaptureRecordType.PAPER_FILL,
        CaptureRecordType.OBSERVATION_SESSION,
    ]
    assert [r.payload.get('action') for r in observed
            if r.record_type is CaptureRecordType.PAPER_FILL] == ['ENTRY', 'EXIT']
    assert store.records_materialized_total() == len(observed)


def _create_closed_readonly_audit_fixture(path):
    """Fixture uses a fully closed, journal-free SQLite DB, not a WAL writer."""
    connection = sqlite3.connect(path)
    try:
        connection.executescript("""
            CREATE TABLE capture_metadata (
                singleton INTEGER PRIMARY KEY, schema_version INTEGER NOT NULL
            );
            CREATE TABLE capture_records (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL UNIQUE,
                schema_version INTEGER NOT NULL,
                record_type TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
        """)
        connection.commit()
    finally:
        connection.close()


def test_readonly_capture_audit_does_not_change_database_or_sidecars(tmp_path):
    from tools.atlas_pr161_readonly_capture_audit import inspect_capture_database

    path = tmp_path / 'capture.sqlite3'
    _create_closed_readonly_audit_fixture(path)
    assert not (tmp_path / 'capture.sqlite3-wal').exists()
    before = path.stat()
    before_artifacts = sorted(p.name for p in tmp_path.iterdir())
    result = inspect_capture_database(path)
    after = path.stat()
    assert result['audit_status'] == 'PASS'
    assert result['payload_rows_read'] == 0
    assert result['full_history_timing_measured'] is False
    assert all('TEMP B-TREE' not in str(plan) for plan
               in result['query_plans'].values())
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert sorted(p.name for p in tmp_path.iterdir()) == before_artifacts


def test_readonly_capture_audit_refuses_nonempty_wal(tmp_path):
    from tools.atlas_pr161_readonly_capture_audit import inspect_capture_database

    path = tmp_path / 'capture.sqlite3'
    _create_closed_readonly_audit_fixture(path)
    # Simulate pending WAL evidence without opening a WAL-mode SQLite handle.
    wal = tmp_path / 'capture.sqlite3-wal'
    wal.write_bytes(b'pending-evidence')
    with pytest.raises(RuntimeError, match='NONEMPTY_WAL_PRESENT'):
        inspect_capture_database(path)
    assert wal.read_bytes() == b'pending-evidence'
    assert wal.stat().st_size == len(b'pending-evidence')


def test_indexed_recovery_research_probes_old_and_new_evidence_without_payloads(tmp_path):
    from tools.atlas_pr161_indexed_recovery_research import (
        RECOVERY_TYPES, probe_indexed_history,
    )

    store = ForwardCaptureStore(tmp_path / 'index-only.sqlite3')
    store.append_batch((
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'ENTRY', 'lifecycle_id': 'old-but-still-open'}, 0),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'old-but-still-open', 'phase': 'ACTIVE'}, 1),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'EXIT', 'lifecycle_id': 'other-position'}, 10),
    ))
    with sqlite3.connect(store.path) as connection:
        observed = probe_indexed_history(connection, limit=2)
    assert len(observed) == len(RECOVERY_TYPES) * 2
    entry = next(item for item in observed
                 if item['record_type'] == 'PAPER_FILL'
                 and item['direction'] == 'ASC')
    exit_item = next(item for item in observed
                     if item['record_type'] == 'PAPER_FILL'
                     and item['direction'] == 'DESC')
    assert entry['first_timestamp'] == NOW.isoformat()
    assert exit_item['first_timestamp'] == (NOW + timedelta(minutes=10)).isoformat()
    assert all(item['covering_index'] is True for item in observed)
    assert all(item['payloads_decoded'] == 0 for item in observed)
    assert store.records_materialized_total() == 0


def test_indexed_recovery_research_rejects_unbounded_sampling(tmp_path):
    from tools.atlas_pr161_indexed_recovery_research import probe_indexed_history

    store = ForwardCaptureStore(tmp_path / 'index-limit.sqlite3')
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(ValueError, match='limit'):
            probe_indexed_history(connection, limit=1001)


def test_indexed_lifecycle_evidence_matches_all_sequence_records_without_cutoff(tmp_path):
    from tools.atlas_pr161_lifecycle_equivalence_research import (
        compare_synthetic_lifecycle_rows,
    )

    store = ForwardCaptureStore(tmp_path / 'lifecycle-equivalence.sqlite3')
    # Older campaign entry remains in evidence even after much newer records.
    items = [
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'old'}, 0),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'ENTRY', 'lifecycle_id': 'old-open',
                'filled_shares': 15}, 1),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'old-open', 'phase': 'ACTIVE'}, 2),
    ]
    items.extend(
        record(CaptureRecordType.LATENCY_DIAGNOSTIC,
               {'index': i, 'padding': 'x' * 64}, i)
        for i in range(3, 205)
    )
    items.extend((
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'END'}, 205),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'ENTRY', 'lifecycle_id': 'recent-closed',
                'filled_shares': 8}, 206),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'EXIT', 'lifecycle_id': 'recent-closed',
                'filled_shares': 8}, 207),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'recent-closed', 'phase': 'CLOSED'}, 208),
        # Timestamp ordering is not necessarily append sequence ordering.
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'current'}, 15),
    ))
    for first in range(0, len(items), 200):
        store.append_batch(tuple(items[first:first + 200]))
    with sqlite3.connect(store.path) as connection:
        comparison = compare_synthetic_lifecycle_rows(connection)
    assert comparison.matching
    assert comparison.source_rows == comparison.indexed_rows == 8
    assert dict(comparison.types) == {
        'OBSERVATION_SESSION': 3,
        'PAPER_FILL': 3,
        'MANAGEMENT_CONTEXT': 2,
    }


def test_indexed_lifecycle_equivalence_refuses_unbounded_fixture(tmp_path):
    from tools.atlas_pr161_lifecycle_equivalence_research import (
        compare_synthetic_lifecycle_rows,
    )

    store = ForwardCaptureStore(tmp_path / 'lifecycle-cap.sqlite3')
    store.append_batch(tuple(
        record(CaptureRecordType.LATENCY_DIAGNOSTIC, {'index': i}, i)
        for i in range(20)
    ))
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(RuntimeError, match='ROW_LIMIT_EXCEEDED'):
            compare_synthetic_lifecycle_rows(connection, max_rows=10)


def test_position_projection_index_matches_old_partial_and_cross_campaign_state(tmp_path):
    from tools.atlas_pr161_position_projection_research import (
        compare_synthetic_projected_state,
    )

    store = ForwardCaptureStore(tmp_path / 'position-projection.sqlite3')
    records = [
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'fp-old'}, 0),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'ENTRY', 'lifecycle_id': 'old-active',
                'paper_campaign_id': 'C1', 'filled_shares': 30}, 1),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'EXIT', 'lifecycle_id': 'old-active',
                'paper_campaign_id': 'C1', 'filled_shares': 10,
                'label': 'FIRST_TARGET'}, 2),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'old-active', 'paper_campaign_id': 'C1',
                'phase': 'MANAGING', 'remaining': 20, 'stop': '11.5',
                'structural_stop': '9', 'planned_entry': '10',
                'first_taken': True, 'second_taken': False}, 3),
    ]
    records.extend(
        record(CaptureRecordType.LATENCY_DIAGNOSTIC, {'n': i}, i)
        for i in range(4, 215)
    )
    records.extend([
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'END'}, 215),
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'fp-new'}, 216),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'ENTRY', 'lifecycle_id': 'old-active',
                'paper_campaign_id': 'C2', 'filled_shares': 5}, 217),
        record(CaptureRecordType.PAPER_FILL,
               {'action': 'EXIT', 'lifecycle_id': 'old-active',
                'paper_campaign_id': 'C2', 'filled_shares': 5}, 218),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'old-active', 'paper_campaign_id': 'C2',
                'phase': 'CLOSED', 'remaining': 0, 'stop': '11'}, 219),
        # Earlier timestamp, later sequence: session attribution must use sequence.
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'old-active', 'paper_campaign_id': 'C1',
                'phase': 'EXIT_WORKING', 'remaining': 20, 'stop': '12.25',
                'structural_stop': '9', 'planned_entry': '10',
                'first_taken': True, 'second_taken': False}, 7),
    ])
    for offset in range(0, len(records), 100):
        store.append_batch(tuple(records[offset:offset + 100]))
    with sqlite3.connect(store.path) as connection:
        observed = compare_synthetic_projected_state(connection)
    assert len(observed) == 2
    old = next(x for x in observed if x.campaign == 'C1')
    new = next(x for x in observed if x.campaign == 'C2')
    assert old.remaining_from_fills == 20
    assert old.last_context_remaining == 20
    assert old.stop == '12.25'
    assert old.last_context_phase == 'EXIT_WORKING'
    assert old.first_taken is True
    assert old.inherited_fingerprint == 'fp-old'
    assert old.last_context_fingerprint == 'fp-new'
    assert new.remaining_from_fills == 0
    assert new.last_context_phase == 'CLOSED'
    assert new.inherited_fingerprint == 'fp-new'


def test_position_projection_refuses_large_fixture(tmp_path):
    from tools.atlas_pr161_position_projection_research import (
        compare_synthetic_projected_state,
    )

    store = ForwardCaptureStore(tmp_path / 'projection-limit.sqlite3')
    store.append_batch(tuple(
        record(CaptureRecordType.LATENCY_DIAGNOSTIC, {'n': i}, i)
        for i in range(20)
    ))
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(RuntimeError, match='SYNTHETIC_STATE_LIMIT_EXCEEDED'):
            compare_synthetic_projected_state(connection, max_rows=10)


def test_actual_runtime_recovery_does_not_adopt_bare_old_context(tmp_path):
    """A context alone must not create a managed PAPER position."""
    store = ForwardCaptureStore(tmp_path / 'bare-context-runtime.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION, {
            'action': 'START', 'configuration_fingerprint': 'previous-fp',
        }),
        record(CaptureRecordType.MANAGEMENT_CONTEXT, {
            'lifecycle_id': 'old-unknown-entry',
            'paper_campaign_id': 'OLD',
            'environment': 'PAPER',
            'strategy': 'WARRIOR_MOMENTUM_V1',
            'phase': 'MANAGING',
            'stop': '9', 'structural_stop': '9',
            'planned_entry': '10', 'remaining': 12,
        }, 1),
        record(CaptureRecordType.OBSERVATION_SESSION, {
            'action': 'END',
        }, 2),
    ))
    submit_calls = []
    writer = ForwardCaptureWriter(store)
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='current-fp',
            paper_campaign_id='CURRENT',
            paper_position_quantity_source=lambda _symbol: 12,
            paper_entry_submitter=lambda *args: submit_calls.append(args),
            paper_exit_submitter=lambda *args: submit_calls.append(args),
        )
        assert service._paper == {}
        assert submit_calls == []
    finally:
        writer.close()


def test_actual_runtime_recovery_rejects_pre_cancelled_start_without_orders(tmp_path):
    """Recovery STOP must interrupt before any records are processed."""
    store = ForwardCaptureStore(tmp_path / 'pre-cancel-real-runtime.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION, {
            'action': 'START', 'configuration_fingerprint': 'current-fp',
        }),
        record(CaptureRecordType.MANAGEMENT_CONTEXT, {
            'lifecycle_id': 'old-position', 'phase': 'MANAGING',
            'stop': '9', 'remaining': 12,
        }, 1),
    ))
    submit_calls = []
    writer = ForwardCaptureWriter(store)
    try:
        with pytest.raises(RuntimeError, match='runtime recovery cancelled'):
            WarriorForwardCaptureService(
                store, writer, configuration_fingerprint='current-fp',
                recovery_cancelled=lambda: True,
                paper_position_quantity_source=lambda _symbol: 12,
                paper_entry_submitter=lambda *args: submit_calls.append(args),
                paper_exit_submitter=lambda *args: submit_calls.append(args),
            )
        assert submit_calls == []
        assert store.count() == 2
    finally:
        writer.close()


def test_actual_runtime_recovery_discards_unattributed_exit_and_closed_context(tmp_path):
    """An EXIT or CLOSED management context cannot invent an ENTRY."""
    store = ForwardCaptureStore(tmp_path / 'closed-only-runtime.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION, {
            'action': 'START', 'configuration_fingerprint': 'current-fp',
        }),
        record(CaptureRecordType.PAPER_FILL, {
            'action': 'EXIT', 'filled_shares': 5, 'fill_price': '11',
            'lifecycle_id': 'historical-closed', 'paper_campaign_id': 'CURRENT',
        }, 1),
        record(CaptureRecordType.MANAGEMENT_CONTEXT, {
            'lifecycle_id': 'historical-closed',
            'paper_campaign_id': 'CURRENT', 'phase': 'CLOSED',
        }, 2),
    ))
    writer = ForwardCaptureWriter(store)
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='current-fp',
            paper_campaign_id='CURRENT',
            paper_position_quantity_source=lambda _symbol: 0,
        )
        assert service._paper == {}
    finally:
        writer.close()


def _old_valid_paper_position_records(*, context_overrides=None):
    """One complete old-generation PAPER position, with a partial target."""
    entry = {
        'action': 'ENTRY', 'lifecycle_id': 'old-valid-paper-lifecycle',
        'paper_campaign_id': 'OLDER_CAMPAIGN',
        'filled_shares': 30, 'fill_price': '10',
        'session': 'REGULAR', 'momentum_score': '88',
        'setup': 'HIGH_OF_DAY_BREAKOUT', 'entry_trigger': '10',
        'structural_stop': '9', 'stop_model': 'BREAKOUT_LEVEL',
        'risk_per_share': '1', 'targets': ['11', '12', '13'],
        'catalyst_state': 'TRUE', 'relative_volume': '5',
    }
    context = {
        'lifecycle_id': 'old-valid-paper-lifecycle',
        'paper_campaign_id': 'OLDER_CAMPAIGN',
        'environment': 'PAPER', 'strategy': 'WARRIOR_MOMENTUM_V1',
        'phase': 'MANAGING', 'stop': '10.75',
        'structural_stop': '9', 'planned_entry': '10',
        'remaining': 20, 'managed_quantity': 30,
        'first_taken': True, 'second_taken': False,
        'realized_from_partials': '10',
        'profit_defense_armed': True,
        'profit_defense_stop_tightened': True,
    }
    if context_overrides:
        context.update(context_overrides)
    return (
        record(CaptureRecordType.OBSERVATION_SESSION, {
            'action': 'START', 'configuration_fingerprint': 'old-generation',
        }, 0),
        record(CaptureRecordType.PAPER_FILL, entry, 1),
        record(CaptureRecordType.PAPER_FILL, {
            'action': 'EXIT', 'lifecycle_id': 'old-valid-paper-lifecycle',
            'paper_campaign_id': 'OLDER_CAMPAIGN',
            'filled_shares': 10, 'fill_price': '11',
            'label': 'FIRST_TARGET',
        }, 2),
        record(CaptureRecordType.MANAGEMENT_CONTEXT, context, 3),
        record(CaptureRecordType.OBSERVATION_SESSION, {'action': 'END'}, 4),
    )


@pytest.mark.parametrize('broker_quantity,overrides,expected_restored', [
    (20, {}, True),
    (0, {}, False),
    (20, {'structural_stop': '8.50'}, False),
    (20, {'environment': 'LIVE'}, False),
    (20, {'phase': 'CLOSED'}, False),
    (20, {'planned_entry': '10.50'}, False),
])
def test_actual_prior_campaign_paper_recovery_requires_proven_context(
    tmp_path, broker_quantity, overrides, expected_restored,
):
    """Migration across campaigns needs a complete immutable ENTRY/context match."""
    store = ForwardCaptureStore(tmp_path / 'prior-campaign.sqlite3')
    store.append_batch(_old_valid_paper_position_records(
        context_overrides=overrides,
    ))
    writer = ForwardCaptureWriter(store)
    submit_calls = []
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda symbol: broker_quantity,
            paper_entry_submitter=lambda *args: submit_calls.append(args),
            paper_exit_submitter=lambda *args: submit_calls.append(args),
        )
        if expected_restored:
            assert set(service._paper) == {'XYZ'}
            state = service._paper['XYZ']
            assert state.remaining == 20
            assert state.initial_quantity == 30
            assert state.stop == Decimal('10.75')
            assert state.first_taken is True
            assert state.second_taken is False
            assert state.profit_defense_stop_tightened is True
            assert state.realized_from_partials == Decimal('10')
        else:
            assert service._paper == {}
        assert submit_calls == []
    finally:
        writer.close()


@pytest.mark.parametrize('quantity,context_overrides', [
    (20, {}), (0, {}), (20, {'structural_stop': '8.50'}),
    (20, {'environment': 'LIVE'}), (20, {'phase': 'CLOSED'}),
    (20, {'planned_entry': '11'}),
])
def test_actual_warrior_recovery_state_matches_indexed_synthetic_input(
    tmp_path, monkeypatch, quantity, context_overrides,
):
    """Same actual _recover(), two independently queried record input streams.

    This is an equivalence oracle, not an operational index reader. Both
    implementations inspect the entire bounded synthetic fixture; the second
    enumerates records through the existing type/time index before restoring
    the original append sequence.
    """
    from tools.atlas_pr161_lifecycle_equivalence_research import (
        synthetic_indexed_runtime_records,
    )

    store = ForwardCaptureStore(tmp_path / 'actual-indexed-replay.sqlite3')
    items = list(_old_valid_paper_position_records(
        context_overrides=context_overrides,
    ))
    items.extend(
        record(CaptureRecordType.LATENCY_DIAGNOSTIC, {'padding': i}, 100 + i)
        for i in range(250)
    )
    items.append(record(CaptureRecordType.DECISION, {
        'lifecycle_id': 'old-valid-paper-lifecycle',
        'generation_id': 'old-valid-paper-lifecycle',
    }, 400))
    for start in range(0, len(items), 100):
        store.append_batch(tuple(items[start:start + 100]))
    writer = ForwardCaptureWriter(store)

    def recovered_snapshot():
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda _: quantity,
        )
        return {
            symbol: (
                state.initial_quantity, state.remaining, state.stop,
                state.first_taken, state.second_taken,
                state.realized_pnl, state.realized_from_partials,
                state.profit_defense_stop_tightened,
                state.signal.taxonomy_execution_identity,
            )
            for symbol, state in service._paper.items()
        }

    try:
        sequential = recovered_snapshot()
        with sqlite3.connect(store.path) as conn:
            indexed = synthetic_indexed_runtime_records(conn)

        def indexed_input(*, cancelled=None, **_kwargs):
            for row in indexed:
                if cancelled is not None and cancelled():
                    raise RuntimeError('Warrior runtime recovery cancelled')
                yield store._materialize([row[1:]])[0]

        monkeypatch.setattr(
            store, 'stream_records_for_runtime_recovery', indexed_input,
        )
        from_index = recovered_snapshot()
        assert from_index == sequential
        assert bool(from_index) == (
            quantity > 0 and not context_overrides
        )
    finally:
        writer.close()


def test_synthetic_indexed_actual_recovery_refuses_unbounded_records(tmp_path):
    from tools.atlas_pr161_lifecycle_equivalence_research import (
        synthetic_indexed_runtime_records,
    )

    store = ForwardCaptureStore(tmp_path / 'actual-index-cap.sqlite3')
    store.append_batch(tuple(
        record(CaptureRecordType.LATENCY_DIAGNOSTIC, {'n': i}, i)
        for i in range(12)
    ))
    with sqlite3.connect(store.path) as conn:
        with pytest.raises(RuntimeError, match='ROW_LIMIT_EXCEEDED'):
            synthetic_indexed_runtime_records(conn, max_rows=10)


@pytest.mark.parametrize('case,expected_exact,expected_active', [
    ('valid', True, 1),
    ('duplicate', False, 2),
    ('undersized', False, 1),
    ('below_tightened_stop', False, 1),
    ('wrong_lifecycle', False, 0),
    ('terminal', False, 0),
    ('wrong_side', False, 0),
    ('wrong_order_type', False, 0),
])
def test_actual_durable_stop_recognition_requires_unique_correct_ledger_leg(
    tmp_path, case, expected_exact, expected_active,
):
    """Offline durable-ledger read cannot mistake duplicate/weak stops for proof."""
    from types import SimpleNamespace
    from app.strategies.warrior_momentum.forward_runtime import lifecycle_identity

    store = ForwardCaptureStore(tmp_path / 'canonical-stop-fixture.sqlite3')
    store.append_batch(_old_valid_paper_position_records())
    writer = ForwardCaptureWriter(store)
    calls = []

    class FakeBook:
        def __init__(self):
            self.orders = ()

        def open_orders_for_symbol(self, symbol):
            assert symbol == 'XYZ'
            return self.orders

    class FakeBridge:
        def __init__(self):
            self.order_book = FakeBook()

        def submit_exit(self, *args):
            calls.append(args)
            raise AssertionError('read-only durable order inspection submitted an order')

    bridge = FakeBridge()
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda _symbol: 20,
            paper_exit_submitter=bridge.submit_exit,
        )
        state = service._paper['XYZ']
        identity = lifecycle_identity(state.signal)

        def order(*, lifecycle=identity, quantity=20, stop=Decimal('10.75'),
                  side='SELL', order_type='STOP', terminal=False):
            request = SimpleNamespace(
                side=SimpleNamespace(value=side),
                order_type=SimpleNamespace(value=order_type),
                strategy_lifecycle_id=lifecycle,
                execution_reason='STOP',
                stop_price=stop,
            )
            return SimpleNamespace(
                request=request,
                remaining_quantity=quantity,
                is_terminal=terminal,
            )

        base = order()
        if case == 'valid':
            orders = (base,)
        elif case == 'duplicate':
            orders = (base, base)
        elif case == 'undersized':
            orders = (order(quantity=19),)
        elif case == 'below_tightened_stop':
            orders = (order(stop=Decimal('10.50')),)
        elif case == 'wrong_lifecycle':
            orders = (order(lifecycle='unrelated-generation'),)
        elif case == 'terminal':
            orders = (order(terminal=True),)
        elif case == 'wrong_side':
            orders = (order(side='BUY'),)
        elif case == 'wrong_order_type':
            orders = (order(order_type='LIMIT'),)
        else:
            raise AssertionError(case)
        bridge.order_book.orders = orders
        leg = service._durable_exit_leg(
            state, 'STOP', desired_quantity=20,
            desired_price=Decimal('10.75'),
        )
        assert leg.is_exact is expected_exact
        assert len(leg.active_orders) == expected_active
        assert calls == []
    finally:
        writer.close()


def test_actual_recovered_position_is_not_assumed_broker_protected(tmp_path):
    """A recovered internal stop is not evidence of an actual working STOP order."""
    store = ForwardCaptureStore(tmp_path / 'unproven-protection.sqlite3')
    store.append_batch(_old_valid_paper_position_records())
    writer = ForwardCaptureWriter(store)
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda _: 20,
        )
        state = service._paper['XYZ']
        assert state.remaining == 20
        assert state.stop == Decimal('10.75')
        assert state.protection_reconciled is False
        assert not service._durable_exit_leg(
            state, 'STOP', desired_quantity=20,
            desired_price=state.stop,
        ).is_exact
    finally:
        writer.close()


@pytest.mark.parametrize('case,expected_mismatch,expected_exact', [
    ('matching', False, True),
    ('foreign_active', True, False),
    ('foreign_terminal', False, False),
    ('duplicate', False, False),
    ('wrong_price', False, False),
])
def test_actual_durable_target_recognition_rejects_wrong_generation_and_duplicates(
    tmp_path, case, expected_mismatch, expected_exact,
):
    from types import SimpleNamespace
    from app.strategies.warrior_momentum.forward_runtime import lifecycle_identity

    store = ForwardCaptureStore(tmp_path / 'target-ledger-fixture.sqlite3')
    store.append_batch(_old_valid_paper_position_records())
    writer = ForwardCaptureWriter(store)

    class FakeBook:
        def __init__(self):
            self.orders = ()

        def open_orders_for_symbol(self, _symbol):
            return self.orders

    class FakeBridge:
        def __init__(self):
            self.order_book = FakeBook()

        def submit_exit(self, *_args):
            raise AssertionError('read-only target check submitted an order')

    bridge = FakeBridge()
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda _: 20,
            paper_exit_submitter=bridge.submit_exit,
        )
        state = service._paper['XYZ']
        identity = lifecycle_identity(state.signal)

        def make(*, lifecycle=identity, price=Decimal('12'), terminal=False):
            return SimpleNamespace(
                symbol='XYZ', is_terminal=terminal, remaining_quantity=6,
                request=SimpleNamespace(
                    side=SimpleNamespace(value='SELL'),
                    order_type=SimpleNamespace(value='LIMIT'),
                    strategy_lifecycle_id=lifecycle,
                    execution_reason='SECOND_TARGET',
                    limit_price=price,
                ),
            )

        valid = make()
        if case == 'matching':
            orders = (valid,)
        elif case == 'foreign_active':
            orders = (make(lifecycle='other-lifecycle'),)
        elif case == 'foreign_terminal':
            orders = (make(lifecycle='other-lifecycle', terminal=True),)
        elif case == 'duplicate':
            orders = (valid, valid)
        else:
            orders = (make(price=Decimal('12.25')),)
        bridge.order_book.orders = orders
        assert service._has_target_lifecycle_mismatch(
            state, 'SECOND_TARGET',
        ) is expected_mismatch
        leg = service._durable_exit_leg(
            state, 'SECOND_TARGET',
            desired_quantity=6, desired_price=Decimal('12'),
        )
        assert leg.is_exact is expected_exact
    finally:
        writer.close()


class _IsolatedPaperBracketBridge:
    """Durable synthetic ledger; no broker, no market, no disk side effects."""

    def __init__(self, *, durable=True):
        self.durable = durable
        self.submissions = []
        self.working = []
        self.filled = []
        self.order_book = self

    def open_orders_for_symbol(self, symbol):
        return tuple(x for x in self.working if x.symbol == symbol)

    def history(self):
        return tuple(self.filled)

    def _order(self, symbol, quantity, price, role, lifecycle, *,
               filled=0, terminal=False):
        from types import SimpleNamespace
        is_stop = role == 'STOP'
        return SimpleNamespace(
            order_id=f'fixture-{len(self.working) + len(self.filled) + 1}',
            symbol=symbol, is_terminal=terminal,
            remaining_quantity=quantity, filled_quantity=filled,
            updated_at=NOW,
            request=SimpleNamespace(
                side=SimpleNamespace(value='SELL'),
                order_type=SimpleNamespace(value='STOP' if is_stop else 'LIMIT'),
                strategy_lifecycle_id=lifecycle,
                execution_reason=role,
                stop_price=price if is_stop else None,
                limit_price=None if is_stop else price,
            ),
        )

    def submit_exit(self, symbol, quantity, price, reason, lifecycle, *,
                    target_stage_only=False):
        self.submissions.append((symbol, quantity, price, reason,
                                 lifecycle, target_stage_only))
        if self.durable:
            self.working.append(
                self._order(symbol, quantity, price, reason, lifecycle)
            )
        return True


@pytest.mark.parametrize('scenario', [
    'existing_bracket', 'missing_stop', 'missing_target',
    'missing_both', 'ack_without_durable_stop',
])
def test_actual_paper_recovery_reconciles_durable_bracket_without_duplicates(
    tmp_path, scenario,
):
    """Exercise real reconciliation twice against an isolated canonical ledger."""
    from app.strategies.warrior_momentum.forward_runtime import lifecycle_identity
    store = ForwardCaptureStore(tmp_path / 'real-paper-bracket.sqlite3')
    store.append_batch(_old_valid_paper_position_records())
    writer = ForwardCaptureWriter(store)
    bridge = _IsolatedPaperBracketBridge(
        durable=scenario != 'ack_without_durable_stop',
    )
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda _: 20,
            paper_exit_submitter=bridge.submit_exit,
        )
        state = service._paper['XYZ']
        identity = lifecycle_identity(state.signal)
        # Durable first target fill establishes that this is a partially
        # exited position, not an intention-only 'first_taken' flag.
        bridge.filled.append(bridge._order(
            'XYZ', 0, Decimal('11'), 'FIRST_TARGET', identity,
            filled=state.first_quantity, terminal=True,
        ))
        assert state.first_quantity > 0
        assert state.second_quantity > 0
        second_qty = min(state.second_quantity, state.remaining)
        if scenario in {'existing_bracket', 'missing_target'}:
            bridge.working.append(bridge._order(
                'XYZ', 20, Decimal('10.75'), 'STOP', identity,
            ))
        if scenario in {'existing_bracket', 'missing_stop'}:
            bridge.working.append(bridge._order(
                'XYZ', second_qty, Decimal('12'), 'SECOND_TARGET', identity,
            ))
        result = service.reconcile_authoritative_protection('XYZ', NOW)
        if scenario == 'ack_without_durable_stop':
            assert result is False
            assert state.protection_reconciled is False
            assert bridge.submissions
        else:
            assert result is True
            assert state.protection_reconciled is True
            assert service._durable_exit_leg(
                state, 'STOP', desired_quantity=20,
                desired_price=Decimal('10.75'),
            ).is_exact
            assert service._durable_exit_leg(
                state, 'SECOND_TARGET', desired_quantity=second_qty,
                desired_price=Decimal('12'),
            ).is_exact
            before = len(bridge.submissions)
            assert service.reconcile_authoritative_protection('XYZ', NOW)
            assert len(bridge.submissions) == before
            expected = {
                'existing_bracket': 0,
                'missing_stop': 1,
                'missing_target': 1,
                'missing_both': 2,
            }[scenario]
            assert len(bridge.submissions) == expected
    finally:
        writer.close()


@pytest.mark.parametrize('fault', [
    'duplicate_stop', 'foreign_target', 'accepted_target_not_durable',
])
def test_actual_paper_recovery_refuses_contradictory_or_undurable_bracket(
    tmp_path, fault,
):
    from app.strategies.warrior_momentum.forward_runtime import lifecycle_identity

    store = ForwardCaptureStore(tmp_path / 'contradictory-bracket.sqlite3')
    store.append_batch(_old_valid_paper_position_records())
    writer = ForwardCaptureWriter(store)
    bridge = _IsolatedPaperBracketBridge()
    try:
        service = WarriorForwardCaptureService(
            store, writer, configuration_fingerprint='new-generation',
            paper_campaign_id='NEW_CAMPAIGN',
            paper_position_quantity_source=lambda _: 20,
            paper_exit_submitter=bridge.submit_exit,
        )
        state = service._paper['XYZ']
        identity = lifecycle_identity(state.signal)
        bridge.filled.append(bridge._order(
            'XYZ', 0, Decimal('11'), 'FIRST_TARGET', identity,
            filled=state.first_quantity, terminal=True,
        ))
        stop = bridge._order('XYZ', 20, state.stop, 'STOP', identity)
        bridge.working.append(stop)
        if fault == 'duplicate_stop':
            bridge.working.append(bridge._order(
                'XYZ', 20, state.stop, 'STOP', identity,
            ))
        elif fault == 'foreign_target':
            bridge.working.append(bridge._order(
                'XYZ', state.second_quantity, Decimal('12'),
                'SECOND_TARGET', 'foreign-generation',
            ))
        else:
            bridge.durable = False
        result = service.reconcile_authoritative_protection('XYZ', NOW)
        assert result is False
        if fault == 'foreign_target':
            assert bridge.submissions == []
        if fault == 'accepted_target_not_durable':
            assert any(call[3] == 'SECOND_TARGET' for call in bridge.submissions)
            assert service._durable_exit_leg(
                state, 'SECOND_TARGET', desired_quantity=state.second_quantity,
                desired_price=Decimal('12'),
            ).is_exact is False
        if fault == 'duplicate_stop':
            assert service._durable_exit_leg(
                state, 'STOP', desired_quantity=20,
                desired_price=state.stop,
            ).is_exact is False
    finally:
        writer.close()


@pytest.mark.parametrize('query_kind', ['bar', 'runtime', 'shadow'])
def test_snapshot_bounded_diagnostic_stops_at_row_limit_without_mutation(
    tmp_path, query_kind,
):
    from tools.atlas_pr161_snapshot_bounded_performance import sample_query

    store = ForwardCaptureStore(tmp_path / 'bounded-prefix.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'fp'}, 0),
        bar(1, 'fp'),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'historical', 'phase': 'CLOSED'}, 2),
        record(CaptureRecordType.SHADOW_OUTCOME,
               {'shadow_version': 'PHASE_A'}, 3),
    ))
    before = store.count()
    with sqlite3.connect(store.path) as connection:
        connection.execute('PRAGMA query_only=ON')
        result = sample_query(connection, query_kind, max_rows=1, seconds=1)
    assert result['rows'] == 1
    assert result['end_reason'] == 'ROW_LIMIT'
    assert result['full_startup_benchmarked'] is False
    assert store.count() == before


def test_snapshot_bounded_diagnostic_refuses_unbounded_scan(tmp_path):
    from tools.atlas_pr161_snapshot_bounded_performance import sample_query

    store = ForwardCaptureStore(tmp_path / 'bounded-guard.sqlite3')
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(ValueError, match='INVALID_ROW_LIMIT'):
            sample_query(connection, 'runtime', max_rows=10001)
        with pytest.raises(ValueError, match='INVALID_TIME_LIMIT'):
            sample_query(connection, 'runtime', seconds=16)


def test_snapshot_bounded_diagnostic_refuses_operational_path(tmp_path):
    from tools.atlas_pr161_snapshot_bounded_performance import (
        validated_snapshot_path,
    )

    path = tmp_path / 'forward_capture.sqlite3'
    path.write_bytes(b'not-a-database')
    with pytest.raises(ValueError, match='NOT_APPROVED_OFFLINE_SNAPSHOT'):
        validated_snapshot_path(path)


def test_bounded_historical_sample_obeys_anchor_across_legacy_or_branches(tmp_path):
    from tools.atlas_pr161_snapshot_bounded_performance import sample_query

    store = ForwardCaptureStore(tmp_path / 'anchored-scan.sqlite3')
    store.append_batch((
        record(CaptureRecordType.DECISION,
               {'lifecycle_id': 'old-generation'}, 0),
        record(CaptureRecordType.LATENCY_DIAGNOSTIC,
               {'generation_id': 'old-generation'}, 1),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'current-generation'}, 2),
        record(CaptureRecordType.DECISION,
               {'entry_trigger': '10'}, 3),
    ))
    with sqlite3.connect(store.path) as connection:
        latest_two = connection.execute(
            'SELECT sequence FROM capture_records ORDER BY sequence DESC LIMIT 2'
        ).fetchall()
        anchor = min(row[0] for row in latest_two)
        connection.execute('PRAGMA query_only=ON')
        result = sample_query(
            connection, 'runtime', max_rows=100,
            start_sequence=anchor, seconds=1,
        )
    assert result['starting_sequence'] == anchor
    assert result['rows'] == 2
    assert result['end_reason'] == 'END_OF_MATCHING_STREAM'


def test_bounded_historical_sample_refuses_invalid_anchor(tmp_path):
    from tools.atlas_pr161_snapshot_bounded_performance import sample_query

    store = ForwardCaptureStore(tmp_path / 'invalid-anchor.sqlite3')
    with sqlite3.connect(store.path) as connection:
        with pytest.raises(ValueError, match='INVALID_START_SEQUENCE'):
            sample_query(connection, 'runtime', start_sequence=0)


def test_expanded_offline_snapshot_benchmark_samples_eight_sequence_anchors():
    from tools.atlas_pr161_snapshot_bounded_performance import (
        EXPANDED_SEQUENCE_FRACTIONS, DEFAULT_SEQUENCE_FRACTIONS,
    )

    assert EXPANDED_SEQUENCE_FRACTIONS == (
        0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99,
    )
    assert len(EXPANDED_SEQUENCE_FRACTIONS) > len(DEFAULT_SEQUENCE_FRACTIONS)
    assert len(set(EXPANDED_SEQUENCE_FRACTIONS)) == 8
    assert all(0 < f < 1 for f in EXPANDED_SEQUENCE_FRACTIONS)


def test_expanded_snapshot_sample_remains_bounded_by_byte_cap(tmp_path):
    from tools.atlas_pr161_snapshot_bounded_performance import sample_query

    store = ForwardCaptureStore(tmp_path / 'expanded-byte-limit.sqlite3')
    store.append_batch(tuple(
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': f'life-{i}', 'filler': 'x' * 600}, i)
        for i in range(25)
    ))
    with sqlite3.connect(store.path) as connection:
        connection.execute('PRAGMA query_only=ON')
        result = sample_query(
            connection, 'runtime', max_rows=4096,
            max_payload_bytes=1024, seconds=1,
        )
    assert result['end_reason'] == 'BYTE_LIMIT'
    assert 1 <= result['rows'] < 25
    assert result['payload_bytes'] >= 1024
    assert result['full_startup_benchmarked'] is False


@pytest.mark.parametrize('stream_name', ['bar', 'runtime', 'shadow'])
def test_isolated_offline_stream_stress_obeys_row_limit(tmp_path, stream_name):
    from tools.atlas_pr161_isolated_snapshot_stream_stress import stream_one

    store = ForwardCaptureStore(tmp_path / 'worker-readonly.sqlite3')
    store.append_batch((
        record(CaptureRecordType.OBSERVATION_SESSION,
               {'action': 'START', 'configuration_fingerprint': 'fp'}, 0),
        bar(1, 'fp'),
        record(CaptureRecordType.SHADOW_OUTCOME,
               {'shadow_version': 'PHASE_A'}, 2),
        record(CaptureRecordType.MANAGEMENT_CONTEXT,
               {'lifecycle_id': 'fixture'}, 3),
    ))
    before = store.count()
    with sqlite3.connect(store.path) as connection:
        connection.execute('PRAGMA query_only=ON')
        result = stream_one(connection, stream_name, seconds=1, max_rows=1)
    assert result['rows'] == 1
    assert result['end_reason'] == 'ROW_LIMIT'
    assert not result['full_stream_completed']
    assert store.count() == before


def test_isolated_offline_stream_stress_validates_parent_watchdog_before_spawn(
    tmp_path,
):
    from tools.atlas_pr161_isolated_snapshot_stream_stress import run_parent

    for options, reason in (
        ({'seconds': 40}, 'INVALID_STREAM_DEADLINE'),
        ({'max_rows': 2000001}, 'INVALID_STREAM_ROW_LIMIT'),
        ({'rss_limit_mib': 64}, 'INVALID_RSS_LIMIT'),
        ({'watchdog_seconds': 121}, 'INVALID_WATCHDOG_DEADLINE'),
    ):
        with pytest.raises(ValueError, match=reason):
            run_parent(tmp_path / 'nonexistent.sqlite3', **options)


def test_isolated_offline_stream_stress_has_no_broker_or_runtime_dependency():
    from tools.atlas_pr161_isolated_snapshot_stream_stress import _QUERIES

    assert set(_QUERIES) == {'bar', 'runtime', 'shadow'}
    assert all('capture_records' in sql for sql in _QUERIES.values())
    assert all('NOT INDEXED' in sql for sql in _QUERIES.values())


def test_isolated_snapshot_worker_launch_uses_importable_module_not_main(tmp_path):
    import subprocess
    import sys
    from tools.atlas_pr161_isolated_snapshot_stream_stress import (
        CHILD_MODULE, child_command,
    )

    cmd = child_command(tmp_path / 'offline.sqlite3', seconds=1, max_rows=10)
    assert cmd[:3] == [sys.executable, '-m', CHILD_MODULE]
    assert cmd[2] != '__main__'
    assert '--child' in cmd
    # Exercise the same -m entry point used for the worker, without opening
    # any capture file or needing a broker.
    result = subprocess.run(
        [sys.executable, '-m', CHILD_MODULE, '--help'],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0
    assert '--max-rows' in result.stdout


def test_actual_sidecar_start_stop_is_paper_only_and_releases_runtime(tmp_path):
    """Use real Warrior start/stop, with no broker callback or live account."""
    from app.strategies.warrior_momentum.desktop_sidecar import WarriorCaptureHealth

    sidecar = WarriorDesktopSidecar(
        enabled=True, environment='PAPER',
        storage_path=tmp_path / 'isolated-real-start-stop.sqlite3',
        account_context_source=lambda: None,
        paper_entry_submitter=lambda *args, **kwargs:
            pytest.fail('isolated startup attempted a broker ENTRY'),
        paper_exit_submitter=lambda *args, **kwargs:
            pytest.fail('isolated startup attempted a broker EXIT'),
        paper_position_quantity_source=lambda _symbol: 0,
    )
    try:
        sidecar.start('PAPER')
        assert sidecar.environment == 'PAPER'
        assert sidecar._health is WarriorCaptureHealth.RUNNING
        assert sidecar._store is not None
        assert sidecar._writer is not None
        assert sidecar._service is not None
        # Starting an offline capture with no account cannot authorize a
        # trading order even if the sidecar's internal observation lane runs.
        assert sidecar._paper_entry_submitter is not None
    finally:
        sidecar.stop()
    assert sidecar._health is WarriorCaptureHealth.STOPPED
    assert sidecar._writer is None
    assert sidecar._service is None


def test_real_sidecar_stop_interrupts_active_bar_recovery_and_releases_lock(
    tmp_path, monkeypatch,
):
    """STOP races the actual start() bar-recovery phase, not a manual lock."""
    from app.strategies.warrior_momentum.desktop_sidecar import WarriorCaptureHealth

    sidecar = WarriorDesktopSidecar(
        enabled=True, environment='PAPER',
        storage_path=tmp_path / 'actual-start-cancel.sqlite3',
        account_context_source=lambda: None,
        paper_entry_submitter=lambda *args, **kwargs:
            pytest.fail('cancelled startup submitted ENTRY'),
        paper_exit_submitter=lambda *args, **kwargs:
            pytest.fail('cancelled startup submitted EXIT'),
        paper_position_quantity_source=lambda _symbol: 0,
    )
    store = ForwardCaptureStore(sidecar.storage_path)
    store.append_batch(tuple(bar(i, sidecar.configuration_fingerprint)
                             for i in range(20)))
    entered = Event()
    release = Event()
    original = ForwardCaptureStore.records_for_bar_recovery

    def paused_bar_stream(self, *, cancelled=None):
        entered.set()
        if not release.wait(timeout=4):
            raise AssertionError('bar recovery was not released')
        yield from original(self, cancelled=cancelled)

    monkeypatch.setattr(
        ForwardCaptureStore, 'records_for_bar_recovery', paused_bar_stream,
    )
    startup_errors = []
    stop_errors = []

    def start_sidecar():
        try:
            sidecar.start('PAPER')
        except Exception as exc:
            startup_errors.append(type(exc).__name__)

    def stop_sidecar():
        try:
            sidecar.stop()
        except Exception as exc:
            stop_errors.append(type(exc).__name__)

    startup = Thread(target=start_sidecar, daemon=True)
    shutdown = Thread(target=stop_sidecar, daemon=True)
    startup.start()
    try:
        assert entered.wait(timeout=4), 'startup did not reach real bar recovery'
        shutdown.start()
        assert sidecar._bar_recovery_cancel.wait(timeout=4)
    finally:
        release.set()
        startup.join(timeout=7)
        if shutdown.ident is not None:
            shutdown.join(timeout=7)
    assert not startup.is_alive()
    assert not shutdown.is_alive()
    assert not startup_errors
    assert not stop_errors
    assert sidecar._health is WarriorCaptureHealth.STOPPED
    assert sidecar._writer is None
    assert sidecar._service is None


def test_paper_account_inventory_refuses_live_or_ambiguous_mode():
    from types import SimpleNamespace
    from app.configuration.models import TradingEnvironment
    from tools.atlas_pr161_paper_account_readonly_inventory import verify_paper_only

    safe = {
        'WEBULL_TRADING_ENVIRONMENT': 'PAPER',
        'LIVE_TRADING_ENABLED': 'false',
        'BROKER_INTEGRATION_MODE': 'PAPER',
    }
    config = SimpleNamespace(
        environment=TradingEnvironment.PAPER,
        live_trading_enabled=False,
        trading=SimpleNamespace(environment=TradingEnvironment.PAPER),
        broker_provider='webull',
    )
    verify_paper_only(safe, config)
    for changed, expected in (
        ({'WEBULL_TRADING_ENVIRONMENT': 'LIVE'}, 'EXPLICIT_PAPER'),
        ({'WEBULL_TRADING_ENVIRONMENT': ''}, 'EXPLICIT_PAPER'),
        ({'LIVE_TRADING_ENABLED': 'true'}, 'LIVE_TRADING_MUST'),
        ({'BROKER_INTEGRATION_MODE': 'LIVE_READ_ONLY'}, 'PAPER_BROKER'),
    ):
        environment = dict(safe, **changed)
        with pytest.raises(RuntimeError, match=expected):
            verify_paper_only(environment, config)
    config.trading.environment = TradingEnvironment.LIVE
    with pytest.raises(RuntimeError, match='TRADING_CONNECTION_NOT_PAPER'):
        verify_paper_only(safe, config)


def test_paper_account_inventory_flags_missing_stop_without_order_mutations():
    from types import SimpleNamespace
    from tools.atlas_pr161_paper_account_readonly_inventory import (
        summarize_paper_inventory,
    )

    position = SimpleNamespace(symbol='XYZ', quantity=Decimal('20'))
    working = SimpleNamespace(
        symbol='XYZ', quantity=Decimal('8'),
        filled_quantity=Decimal('0'),
        side=SimpleNamespace(value='SELL'),
        order_type=SimpleNamespace(value='LIMIT'),
        status=SimpleNamespace(value='ACKNOWLEDGED'),
    )
    outcome = summarize_paper_inventory((position,), (working,))
    assert outcome['symbols_with_flags'] == 1
    assert 'NO_WORKING_SELL_STOP' in outcome['symbols'][0]['flags']
    assert 'SELL_STOP_QUANTITY_INSUFFICIENT' in outcome['symbols'][0]['flags']
    assert outcome['broker_mutations_attempted'] is False
    assert outcome['exact_protection_reconciled'] is False


def test_paper_account_inventory_never_claims_exact_order_protection():
    from types import SimpleNamespace
    from tools.atlas_pr161_paper_account_readonly_inventory import (
        summarize_paper_inventory,
    )

    position = SimpleNamespace(symbol='XYZ', quantity=Decimal('20'))
    stop = SimpleNamespace(
        symbol='XYZ', quantity=Decimal('20'),
        filled_quantity=Decimal('0'),
        side=SimpleNamespace(value='SELL'),
        order_type=SimpleNamespace(value='STOP'),
        status=SimpleNamespace(value='ACKNOWLEDGED'),
    )
    outcome = summarize_paper_inventory((position,), (stop,))
    assert outcome['symbols_with_flags'] == 0
    assert outcome['order_ownership_verified'] is False
    assert outcome['exact_protection_reconciled'] is False


def test_paper_audit_loads_only_scoped_credentials_without_overriding_safety(
    tmp_path,
):
    from tools.atlas_pr161_paper_account_readonly_inventory import (
        load_explicit_paper_environment,
    )

    file = tmp_path / 'credentials.env'
    file.write_text(
        'WEBULL_TRADING_ACCOUNT_ID=test-paper-account\n'
        'WEBULL_TRADING_APP_KEY=test-paper-key\n'
        'WEBULL_TRADING_APP_SECRET=test-paper-secret\n'
        'WEBULL_TRADING_API_BASE_URL=https://example.invalid\n'
        'WEBULL_TRADING_STREAM_URL=wss://example.invalid/mqtt\n'
        'LIVE_TRADING_ENABLED=true\n'
        'WEBULL_TRADING_ENVIRONMENT=LIVE\n',
        encoding='utf-8',
    )
    original = {
        'WEBULL_TRADING_ENVIRONMENT': 'PAPER',
        'LIVE_TRADING_ENABLED': 'false',
        'BROKER_INTEGRATION_MODE': 'PAPER',
    }
    result = load_explicit_paper_environment(file, original)
    assert result['WEBULL_TRADING_ACCOUNT_ID'] == 'test-paper-account'
    assert result['WEBULL_TRADING_APP_KEY'] == 'test-paper-key'
    assert result['WEBULL_TRADING_APP_SECRET'] == 'test-paper-secret'
    assert result['WEBULL_TRADING_ENVIRONMENT'] == 'PAPER'
    assert result['LIVE_TRADING_ENABLED'] == 'false'
    assert original.get('WEBULL_TRADING_APP_SECRET') is None


def test_paper_audit_missing_scoped_credential_fails_without_secret_output(
    tmp_path,
):
    from tools.atlas_pr161_paper_account_readonly_inventory import (
        load_explicit_paper_environment,
        diagnostic_category,
    )

    file = tmp_path / 'incomplete.env'
    file.write_text('WEBULL_TRADING_APP_KEY=example-not-a-real-key\n')
    with pytest.raises(RuntimeError, match='SCOPED_PAPER_CREDENTIALS_MISSING'):
        load_explicit_paper_environment(file, {})
    assert diagnostic_category(RuntimeError('sensitive secret goes here')) == (
        'CONFIGURATION_OR_RUNTIME'
    )


def test_paper_audit_readonly_broker_contract_calls_no_mutations():
    from types import SimpleNamespace
    from tools.atlas_pr161_paper_account_readonly_inventory import audit_account

    calls = []
    class StubBroker:
        def connect(self):
            calls.append('connect')
        def get_positions(self):
            calls.append('get_positions')
            return ()
        def get_orders(self):
            calls.append('get_orders')
            return ()
        def disconnect(self):
            calls.append('disconnect')
        def submit_order(self, *_args):
            pytest.fail('broker mutated from read-only inventory')
        def cancel_order(self, *_args):
            pytest.fail('broker cancelled from read-only inventory')
        def replace_order(self, *_args):
            pytest.fail('broker replaced from read-only inventory')

    result = audit_account(SimpleNamespace(), broker_factory=lambda _: StubBroker())
    assert result['read_only_account_snapshot'] is True
    assert calls == ['connect', 'get_positions', 'get_orders', 'disconnect']


def test_sidecar_startup_watchdog_refuses_unbounded_parameters():
    from tools.atlas_pr161_sidecar_startup_watchdog import validate_limits

    for kwargs, expected in (
        ({'diagnostics': 250001}, 'INVALID_DIAGNOSTIC_COUNT'),
        ({'mixed_records': 200001}, 'INVALID_MIXED_COUNT'),
        ({'rss_limit_mib': 128}, 'INVALID_RSS_LIMIT'),
        ({'watchdog_seconds': 301}, 'INVALID_WATCHDOG'),
    ):
        params = dict(diagnostics=100, mixed_records=50,
                      rss_limit_mib=512, watchdog_seconds=30)
        params.update(kwargs)
        with pytest.raises(ValueError, match=expected):
            validate_limits(**params)


def test_sidecar_startup_watchdog_invokes_synthetic_worker_only():
    import sys
    from tools.atlas_pr161_sidecar_startup_watchdog import (
        WORKER_MODULE, worker_command,
    )

    command = worker_command(120000, 80000)
    assert command[:3] == [sys.executable, '-m', WORKER_MODULE]
    assert command[3:] == [
        '--diagnostics', '120000', '--mixed-records', '80000',
        '--payload-bytes', '512',
    ]
    assert 'operational_main' not in ' '.join(command)
    assert 'app.gui' not in ' '.join(command)


def test_startup_watchdog_cannot_pass_when_monitor_misses_worker_memory(
    monkeypatch,
):
    from tools import atlas_pr161_sidecar_startup_watchdog as module

    class FakeWorker:
        returncode = 0
        pid = 100
        def __init__(self):
            self.poll_calls = 0
        def poll(self):
            self.poll_calls += 1
            return None if self.poll_calls == 1 else 0
        def communicate(self, timeout=None):
            return (
                "STARTUP_SECONDS=1.2\nSTOP_SECONDS=0.1\n"
                "RESTORED_BARS=120\nRSS_PEAK_DELTA_BYTES=20971520\n"
                "BENCH_CLEANUP=PASS\nBENCH_STATUS=PASS\n", "",
            )

    class FakeMonitor:
        peak_process_count = 1
        seen = {100}
        def __init__(self, root_pid):
            assert root_pid == 100
        def snapshot(self):
            return 4 * 1048576, 1
        def terminate(self, child):
            pytest.fail('worker should not require forced termination')

    monkeypatch.setattr(module.subprocess, 'Popen', lambda *a, **k: FakeWorker())
    monkeypatch.setattr(module, 'WorkerProcessTree', FakeMonitor)
    monkeypatch.setattr(module.time, 'sleep', lambda _seconds: None)
    outcome = module.run(
        diagnostics=10, mixed_records=1, rss_limit_mib=512,
        watchdog_seconds=30,
    )
    assert outcome['status'] == 'BLOCKED'
    assert outcome['block_reason'] == 'RSS_MONITOR_MISMATCH'
    assert outcome['parent_monitor_covers_worker'] is False


def test_process_tree_discovers_real_venv_redirector_descendants():
    from tools.atlas_pr161_windows_worker_tree import descendant_ids

    parents = {
        100: 10,
        110: 100,
        120: 110,
        130: 120,
        140: 999,
    }
    assert descendant_ids(100, parents) == {100, 110, 120, 130}
    assert descendant_ids(140, parents) == {140}
    with pytest.raises(ValueError, match='INVALID_WORKER_PID'):
        descendant_ids(0, parents)


def test_process_tree_rss_sums_launcher_and_actual_worker(monkeypatch):
    from tools import atlas_pr161_windows_worker_tree as tree

    monkeypatch.setattr(tree, 'running_on_windows', lambda: True)
    monkeypatch.setattr(
        tree, 'windows_process_parent_map',
        lambda: {100: 1, 110: 100, 120: 110, 140: 999},
    )
    monkeypatch.setattr(
        tree, 'process_rss_bytes',
        lambda pid: {100: 4, 110: 32, 120: 2}[pid] * 1048576,
    )
    monitor = tree.WorkerProcessTree(100)
    observed, count = monitor.snapshot()
    assert observed == 38 * 1048576
    assert count == 3
    assert monitor.peak_process_count == 3
    assert monitor.seen == {100, 110, 120}


def test_process_tree_monitor_fails_closed_on_unreadable_descendant(monkeypatch):
    from tools import atlas_pr161_windows_worker_tree as tree

    monkeypatch.setattr(tree, 'running_on_windows', lambda: True)
    monkeypatch.setattr(tree, 'windows_process_parent_map', lambda: {100: 1, 110: 100})
    monkeypatch.setattr(
        tree, 'process_rss_bytes', lambda pid: 1000 if pid == 100 else None,
    )
    with pytest.raises(RuntimeError, match='WORKER_RSS_UNAVAILABLE'):
        tree.WorkerProcessTree(100).snapshot()


def test_real_database_preflight_is_stat_only_and_never_opens_sqlite(tmp_path, monkeypatch):
    from tools import atlas_pr161_real_db_startup_preflight as module

    original = tmp_path / 'original' / 'forward_capture.sqlite3'
    snapshot = tmp_path / 'snapshot' / 'forward_capture.sqlite3'
    original.parent.mkdir()
    snapshot.parent.mkdir()
    original.write_bytes(b'old-sqlite-placeholder')
    snapshot.write_bytes(b'isolated-snapshot-placeholder')
    (tmp_path / 'original' / 'forward_capture.sqlite3-wal').write_bytes(b'wal')
    before = (
        original.read_bytes(), snapshot.read_bytes(),
        (tmp_path / 'original' / 'forward_capture.sqlite3-wal').read_bytes(),
    )
    result = module.inspect(original, snapshot)
    assert result['original_database_opened'] is False
    assert result['offline_snapshot_opened'] is False
    assert result['database_modified'] is False
    assert result['atlas_started'] is False
    assert result['safe_to_start_full_atlas'] is False
    assert result['original_wal']['bytes'] == 3
    assert before == (
        original.read_bytes(), snapshot.read_bytes(),
        (tmp_path / 'original' / 'forward_capture.sqlite3-wal').read_bytes(),
    )


def test_real_database_preflight_refuses_original_snapshot_alias(tmp_path):
    from tools.atlas_pr161_real_db_startup_preflight import inspect

    file = tmp_path / 'forward_capture.sqlite3'
    file.write_bytes(b'not-an-operational-database')
    with pytest.raises(ValueError, match='ORIGINAL_AND_SNAPSHOT_MUST_DIFFER'):
        inspect(file, file)


def test_real_history_clone_refuses_original_as_snapshot(tmp_path):
    from tools.atlas_pr161_offline_clone_startup import validate_paths

    source = tmp_path / 'forward_capture.sqlite3'
    source.write_bytes(b'placeholder-not-sqlite')
    with pytest.raises(ValueError, match='ORIGINAL_AND_SNAPSHOT_MUST_DIFFER'):
        validate_paths(source, source)


def test_real_history_clone_requires_explicit_offline_forensic_source(tmp_path):
    from tools.atlas_pr161_offline_clone_startup import validate_paths

    source = tmp_path / 'original' / 'forward_capture.sqlite3'
    other = tmp_path / 'other' / 'forward_capture.sqlite3'
    source.parent.mkdir()
    other.parent.mkdir()
    source.write_bytes(b'placeholder-original')
    other.write_bytes(b'placeholder-other')
    with pytest.raises(ValueError, match='EXPLICIT_PR161_OFFLINE_SNAPSHOT_REQUIRED'):
        validate_paths(other, source)


def test_real_history_clone_copies_wal_and_never_mutates_source(tmp_path):
    from tools.atlas_pr161_offline_clone_startup import copy_snapshot

    source = tmp_path / 'pr161-offline-snapshot-test' / 'forward_capture.sqlite3'
    source.parent.mkdir()
    source.write_bytes(b'offline-db-bytes')
    wal = source.with_name(source.name + '-wal')
    wal.write_bytes(b'offline-wal-bytes')
    clone = tmp_path / 'atlas-pr161-offline-clone-test' / 'forward_capture.sqlite3'
    copy_snapshot(source, clone)
    assert clone.read_bytes() == b'offline-db-bytes'
    assert clone.with_name(clone.name + '-wal').read_bytes() == b'offline-wal-bytes'
    assert source.read_bytes() == b'offline-db-bytes'
    assert wal.read_bytes() == b'offline-wal-bytes'
    with pytest.raises(RuntimeError, match='CLONE_ALREADY_EXISTS'):
        copy_snapshot(source, clone)


def test_real_history_child_refuses_operational_path_before_open(tmp_path):
    from tools.atlas_pr161_offline_clone_startup import run_worker

    file = tmp_path / 'forward_capture.sqlite3'
    file.write_bytes(b'not-an-operational-sqlite')
    with pytest.raises(RuntimeError, match='DISPOSABLE_CLONE_PATH_REQUIRED'):
        run_worker(file)


def test_real_history_worker_reports_stop_exception_class_without_raw_message(
    tmp_path, monkeypatch, capsys,
):
    from app.strategies.warrior_momentum import desktop_sidecar
    from tools.atlas_pr161_offline_clone_startup import run_worker

    class FakeSidecar:
        def __init__(self, **kwargs):
            assert kwargs['paper_entry_submitter'] is None
            assert kwargs['paper_exit_submitter'] is None
            assert kwargs['order_flow_client'] is None
        def start(self, environment):
            assert environment == 'PAPER'
        def stop(self):
            raise TimeoutError('Do not reveal sensitive exception contents')

    monkeypatch.setattr(desktop_sidecar, 'WarriorDesktopSidecar', FakeSidecar)
    folder = tmp_path / 'atlas-pr161-offline-clone-isolated'
    folder.mkdir()
    clone = folder / 'forward_capture.sqlite3'
    clone.write_bytes(b'placeholder')
    assert run_worker(clone) == 1
    output = capsys.readouterr()
    assert 'REAL_SNAPSHOT_START_STATUS=PASS' in output.out
    assert 'REAL_SNAPSHOT_STOP_STATUS=FAILED' in output.out
    assert 'REAL_SNAPSHOT_STOP_ERROR_CLASS=TimeoutError' in output.out
    assert 'Do not reveal' not in output.out + output.err


def test_real_history_stop_pending_reports_only_bounded_worker_state(
    tmp_path, monkeypatch, capsys,
):
    from types import SimpleNamespace
    from app.strategies.warrior_momentum import desktop_sidecar
    from tools.atlas_pr161_offline_clone_startup import run_worker

    class StubReport:
        def metrics(self):
            return SimpleNamespace(
                busy=True, pending=False, stopped=False, requests=2,
                completed=0, failures=1, latest_generation=2,
                completed_generation=0, build_count=0,
                last_build_duration_milliseconds=0,
                last_records_materialized=0,
            )

    class FakeSidecar:
        def __init__(self, **kwargs):
            self._report_worker = StubReport()
        def start(self, environment):
            assert environment == "PAPER"
        def stop(self):
            raise TimeoutError("sensitive-report-identifier")

    monkeypatch.setattr(desktop_sidecar, "WarriorDesktopSidecar", FakeSidecar)
    folder = tmp_path / "atlas-pr161-offline-clone-metrics"
    folder.mkdir()
    clone = folder / "forward_capture.sqlite3"
    clone.write_bytes(b"placeholder")
    assert run_worker(clone) == 1
    output = capsys.readouterr().out
    assert "REAL_SNAPSHOT_REPORT_BUSY=True" in output
    assert "REAL_SNAPSHOT_REPORT_PENDING=False" in output
    assert "REAL_SNAPSHOT_REPORT_REQUESTS=2" in output
    assert "REAL_SNAPSHOT_REPORT_BUILD_COUNT=0" in output
    assert "sensitive-report-identifier" not in output


def test_offline_history_pending_stop_retries_same_worker_but_fails_first_stop_gate(
    tmp_path, monkeypatch, capsys,
):
    from app.strategies.warrior_momentum import desktop_sidecar
    from app.strategies.warrior_momentum.report_worker import ReportWorkerShutdownPending
    from tools.atlas_pr161_offline_clone_startup import run_worker

    calls = []
    class FakeSidecar:
        def __init__(self, **kwargs):
            self._report_worker = None
        def start(self, environment):
            assert environment == "PAPER"
        def stop(self):
            calls.append("stop")
            if len(calls) == 1:
                raise ReportWorkerShutdownPending("sensitive-report-identifier")

    monkeypatch.setattr(desktop_sidecar, "WarriorDesktopSidecar", FakeSidecar)
    folder = tmp_path / "atlas-pr161-offline-clone-retry"
    folder.mkdir()
    clone = folder / "forward_capture.sqlite3"
    clone.write_bytes(b"placeholder")
    assert run_worker(clone) == 1
    output = capsys.readouterr().out
    assert calls == ["stop", "stop"]
    assert "REAL_SNAPSHOT_STOP_STATUS=FAILED" in output
    assert "REAL_SNAPSHOT_STOP_RETRY_STATUS=PASS" in output
    assert "sensitive-report-identifier" not in output


def test_latest_report_timestamp_stream_matches_legacy_day_and_offset_semantics(tmp_path):
    from datetime import date
    from zoneinfo import ZoneInfo
    from app.strategies.warrior_momentum.forward_report import _eastern_day_utc_bounds

    eastern = ZoneInfo("America/New_York")
    day = date(2026, 11, 16)
    start, end = _eastern_day_utc_bounds(day)
    store = ForwardCaptureStore(tmp_path / "report-records.sqlite3")
    stamps = (
        start - timedelta(seconds=1),
        start,
        start + timedelta(hours=6),
        end - timedelta(seconds=1),
        end,
    )
    rows = tuple(
        CaptureRecord.create(
            CaptureRecordType.LATENCY_DIAGNOSTIC,
            "XYZ", stamp, {"index": index},
            identity_parts=("report-covering-index", str(index)),
        )
        for index, stamp in enumerate(stamps)
    )
    rows += (
        CaptureRecord.create(
            CaptureRecordType.DAILY_REPORT,
            "XYZ", end - timedelta(microseconds=1), {},
            identity_parts=("report-covering-index", "excluded"),
        ),
    )
    store.append_batch(rows)
    legacy = max(
        (item for item in store.record_timestamps_between(
            start_utc=start, end_utc=end,
            exclude_record_type=CaptureRecordType.DAILY_REPORT,
        ) if item.astimezone(eastern).date() == day),
        default=None,
    )
    assert store.latest_record_timestamp_for_eastern_day(
        start_utc=start, end_utc=end,
        eastern_date=day, eastern_timezone=eastern,
        exclude_record_type=CaptureRecordType.DAILY_REPORT,
    ) == legacy == end - timedelta(seconds=1)


def test_latest_report_timestamp_uses_covering_index_without_sequence_sort(tmp_path):
    from datetime import date
    from zoneinfo import ZoneInfo
    from app.strategies.warrior_momentum.forward_report import _eastern_day_utc_bounds

    eastern = ZoneInfo("America/New_York")
    day = date(2026, 11, 16)
    start, end = _eastern_day_utc_bounds(day)
    store = ForwardCaptureStore(tmp_path / "index-plan.sqlite3")
    assert store.latest_record_timestamp_for_eastern_day(
        start_utc=start, end_utc=end,
        eastern_date=day, eastern_timezone=eastern,
        exclude_record_type=CaptureRecordType.DAILY_REPORT,
    ) is None
    with store._connect() as connection:
        plan = tuple(
            item[3] for item in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT timestamp FROM capture_records INDEXED BY capture_type_time "
                "WHERE julianday(timestamp) >= julianday(?) - 1.0 / 86400 "
                "AND julianday(timestamp) < julianday(?) + 1.0 / 86400 "
                "AND record_type<>?",
                (start.isoformat(), end.isoformat(),
                 CaptureRecordType.DAILY_REPORT.value),
            )
        )
    assert any("COVERING INDEX capture_type_time" in item for item in plan)
    assert not any("TEMP B-TREE" in item for item in plan)


def test_report_timestamp_index_uses_type_and_timestamp_range(tmp_path):
    from datetime import date
    from zoneinfo import ZoneInfo
    from app.strategies.warrior_momentum.forward_report import _eastern_day_utc_bounds
    eastern = ZoneInfo("America/New_York")
    day = date(2026, 11, 16)
    start, end = _eastern_day_utc_bounds(day)
    store = ForwardCaptureStore(tmp_path / "range-report.sqlite3")
    with store._connect() as connection:
        details = [
            item[3] for item in connection.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT timestamp FROM capture_records INDEXED BY capture_type_time "
                "WHERE record_type=? AND timestamp>=? AND timestamp<?",
                (CaptureRecordType.LATENCY_DIAGNOSTIC.value,
                 (start - timedelta(days=2)).isoformat(),
                 (end + timedelta(days=2)).isoformat()),
            )
        ]
    assert any("COVERING INDEX capture_type_time" in item for item in details)
    assert any("timestamp>?" in item for item in details)
    assert not any("SCAN" in item or "TEMP B-TREE" in item for item in details)


def test_report_timestamp_offsets_across_day_boundary_match_legacy(tmp_path):
    from datetime import date, timezone
    from zoneinfo import ZoneInfo
    from app.strategies.warrior_momentum.forward_report import _eastern_day_utc_bounds
    eastern = ZoneInfo("America/New_York")
    day = date(2026, 11, 16)
    start, end = _eastern_day_utc_bounds(day)
    timestamps = (
        (start - timedelta(hours=10)).astimezone(timezone(timedelta(hours=14))),
        (start + timedelta(seconds=3)).astimezone(timezone(-timedelta(hours=12))),
        (end - timedelta(seconds=3)).astimezone(timezone(timedelta(hours=14))),
        (end + timedelta(hours=11)).astimezone(timezone(-timedelta(hours=12))),
        start,
        end,
    )
    store = ForwardCaptureStore(tmp_path / "offset-report.sqlite3")
    store.append_batch(tuple(
        CaptureRecord.create(
            CaptureRecordType.LATENCY_DIAGNOSTIC, "ABC", stamp,
            {"index": i}, identity_parts=("offset-report", str(i)),
        ) for i, stamp in enumerate(timestamps)
    ))
    legacy = max(
        (item for item in store.record_timestamps_between(
            start_utc=start, end_utc=end,
            exclude_record_type=CaptureRecordType.DAILY_REPORT,
        ) if item.astimezone(eastern).date() == day),
        default=None,
    )
    assert store.latest_record_timestamp_for_eastern_day(
        start_utc=start, end_utc=end, eastern_date=day,
        eastern_timezone=eastern,
        exclude_record_type=CaptureRecordType.DAILY_REPORT,
    ) == legacy == end - timedelta(seconds=3)


def test_desktop_isolation_preflight_identifies_real_startup_boundaries():
    from pathlib import Path
    from tools.atlas_pr161_desktop_isolation_preflight import (
        audit_source_boundaries,
    )

    root = Path(__file__).resolve().parents[2]
    result = audit_source_boundaries(root)
    assert result['status'] == 'REQUIRES_ISOLATION'
    assert result['safe_to_launch_operational_gui'] is False
    assert result['atlas_started'] is False
    assert result['broker_connected'] is False
    assert result['orders_mutated'] is False
    assert result['unknown_boundaries'] == []
    assert all(
        finding == 'PRESENT'
        for finding in result['source_boundaries'].values()
    )


def test_desktop_isolation_preflight_fails_closed_when_source_missing(tmp_path):
    from tools.atlas_pr161_desktop_isolation_preflight import (
        audit_source_boundaries,
    )

    outcome = audit_source_boundaries(tmp_path)
    assert outcome['safe_to_launch_operational_gui'] is False
    assert outcome['atlas_started'] is False
    assert len(outcome['unknown_boundaries']) > 0


def test_desktop_isolated_configuration_redirects_paths_and_disables_entries(tmp_path):
    from tools.atlas_pr161_desktop_isolated_config import (
        isolated_config, validate_isolation, SQLITE_PATH_KEYS, DISABLED_FLAGS,
    )
    env = isolated_config(tmp_path)
    result = validate_isolation(env, tmp_path)
    assert result['config_valid']
    assert result['all_entries_disabled']
    assert result['safe_to_launch_full_gui'] is False
    assert result['broker_credentials_present'] is False
    assert result['database_opened'] is False
    assert result['atlas_started'] is False
    assert len(SQLITE_PATH_KEYS) >= 7
    assert all(env[name] == 'false' for name in DISABLED_FLAGS)


def test_desktop_isolated_configuration_refuses_operational_paths_and_live(tmp_path):
    from tools.atlas_pr161_desktop_isolated_config import (
        isolated_config, validate_isolation,
    )
    config = isolated_config(tmp_path)
    config['WARRIOR_FORWARD_CAPTURE_PATH'] = str(
        tmp_path.parent / 'production' / 'forward_capture.sqlite3'
    )
    config['LIVE_TRADING_ENABLED'] = 'true'
    config['WEBULL_TRADING_API_KEY'] = 'never-print-this'
    result = validate_isolation(config, tmp_path)
    assert result['config_valid'] is False
    assert 'PATH_NOT_ISOLATED_WARRIOR_FORWARD_CAPTURE_PATH' in result['failures']
    assert 'UNSAFE_FLAG_LIVE_TRADING_ENABLED' in result['failures']
    assert 'CREDENTIAL_PRESENT' in result['failures']
    assert 'never-print-this' not in str(result)
    assert result['safe_to_launch_full_gui'] is False


def test_offline_network_guard_blocks_socket_connect_and_dns_without_network():
    import socket
    from tools.atlas_pr161_offline_network_guard import (
        OfflineNetworkDenied, deny_python_network,
    )

    original_connect = socket.socket.connect
    original_dns = socket.getaddrinfo
    with deny_python_network():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
            with pytest.raises(OfflineNetworkDenied, match="PR161_OFFLINE_NETWORK_DENIED"):
                conn.connect(("127.0.0.1", 1))
        with pytest.raises(OfflineNetworkDenied, match="PR161_OFFLINE_NETWORK_DENIED"):
            socket.getaddrinfo("example.invalid", 443)
        with pytest.raises(OfflineNetworkDenied, match="PR161_OFFLINE_NETWORK_DENIED"):
            socket.create_connection(("127.0.0.1", 1))
    assert socket.socket.connect is original_connect
    assert socket.getaddrinfo is original_dns


def test_offline_network_guard_restores_after_error():
    import socket
    from tools.atlas_pr161_offline_network_guard import (
        deny_python_network,
    )

    original_connect = socket.socket.connect
    with pytest.raises(RuntimeError, match="fixture"):
        with deny_python_network():
            raise RuntimeError("fixture")
    assert socket.socket.connect is original_connect


def test_offline_desktop_reject_only_dependencies_block_trading_service():
    from app.services.trading_service import TradingService
    from tools.atlas_pr161_reject_only_desktop_dependencies import (
        IsolatedDesktopDispatchDenied, reject_only_dependencies,
    )

    driver, placement, cancellation = reject_only_dependencies()
    trading = TradingService(placement, cancellation)
    with pytest.raises(IsolatedDesktopDispatchDenied, match="ORDER_PLACEMENT_DENIED"):
        trading.place_order(object())
    with pytest.raises(IsolatedDesktopDispatchDenied, match="ORDER_CANCELLATION_DENIED"):
        trading.cancel_order(object())
    with pytest.raises(IsolatedDesktopDispatchDenied, match="BROKER_RUNTIME_DENIED"):
        driver()
    assert placement.attempts == 1
    assert cancellation.attempts == 1
    assert driver.attempts == 1


def test_offline_reject_only_driver_is_used_by_injected_desktop_runtime():
    from app.composition.desktop_runtime import create_desktop_runtime_service
    from app.composition.runtime_mode import RuntimeMode
    from app.operations_core import OperationsBus
    from tools.atlas_pr161_reject_only_desktop_dependencies import (
        IsolatedDesktopDispatchDenied, RejectOnlyDriverFactory,
    )

    driver_factory = RejectOnlyDriverFactory()
    runtime = create_desktop_runtime_service(
        OperationsBus(), driver_factory=driver_factory,
        runtime_mode=RuntimeMode.PAPER,
    )
    try:
        with pytest.raises(IsolatedDesktopDispatchDenied, match="BROKER_RUNTIME_DENIED"):
            runtime.start()
        assert not runtime.is_active
        assert driver_factory.attempts == 1
    finally:
        runtime.close(timeout_seconds=1.0)


def test_isolated_gui_shell_scrubs_credentials_and_disables_live(monkeypatch):
    from tools.atlas_pr161_isolated_gui_shell import scrubbed_environment

    monkeypatch.setenv("WEBULL_API_KEY", "unprintable-secret")
    monkeypatch.setenv("ATLAS_DAILY_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("GROK_API_KEY", "unprintable-grok")
    monkeypatch.setenv("EXECUTION_DATABASE_PATH", "production-db")
    monkeypatch.setenv("CUSTOM_ACCESS_TOKEN", "unprintable-token")
    result = scrubbed_environment()
    assert result["WEBULL_TRADING_ENVIRONMENT"] == "PAPER"
    assert result["LIVE_TRADING_ENABLED"] == "false"
    assert result["GROK_MODE"] == "OFF"
    assert result["QT_QPA_PLATFORM"] == "offscreen"
    assert "WEBULL_API_KEY" not in result
    assert "ATLAS_DAILY_RESEARCH_ENABLED" not in result
    assert "GROK_API_KEY" not in result
    assert "EXECUTION_DATABASE_PATH" not in result
    assert "CUSTOM_ACCESS_TOKEN" not in result
    assert "unprintable" not in str(result)


def test_isolated_gui_shell_refuses_non_disposable_child_root(tmp_path):
    from tools.atlas_pr161_isolated_gui_shell import child

    with pytest.raises(ValueError, match="DISPOSABLE_QT_ROOT_REQUIRED"):
        child(tmp_path)


def test_isolated_gui_shell_source_never_invokes_desktop_composition():
    from pathlib import Path
    source = (
        Path(__file__).resolve().parents[2]
        / "tools" / "atlas_pr161_isolated_gui_shell.py"
    ).read_text(encoding="utf-8")
    assert "from app.gui.main_window import MainWindow" in source
    assert "driver_factory=driver" in source
    assert "settings=settings" in source
    assert "from app.gui.app import" not in source
    assert "from app.composition.desktop import" not in source
    assert "load_dotenv(" not in source
    assert "create_desktop_composition(" not in source


def test_isolated_gui_shell_supplies_no_order_execution_dependencies():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[2]
        / "tools" / "atlas_pr161_isolated_gui_shell.py"
    ).read_text(encoding="utf-8")
    # OrdersPage refuses partially supplied dependencies. The shell deliberately
    # provides neither, which renders its order-entry controls disabled.
    assert "trading_service=None," in source
    assert "order_command_factory=None," in source
    assert "if window.orders._trading_service is not None:" in source
    assert "if window.orders._order_command_factory is not None:" in source


def test_full_composition_isolation_child_requires_disposable_root(tmp_path):
    from tools.atlas_pr161_isolated_desktop_composition import worker
    with pytest.raises(ValueError, match="ISOLATED_ROOT_REQUIRED"):
        worker(tmp_path)


def test_full_composition_integration_uses_reject_only_and_no_paper_gateway():
    from pathlib import Path
    source = (
        Path(__file__).resolve().parents[2]
        / "tools" / "atlas_pr161_isolated_desktop_composition.py"
    ).read_text(encoding="utf-8")
    assert "placement_runtime=placement" in source
    assert "cancellation_runtime=cancellation" in source
    assert "driver_factory=driver" in source
    assert "if composition.paper_trading_commands is not None:" in source
    assert "if composition.autonomous_paper_bridge is not None:" in source
    assert "trading_service=None," in source
    assert "order_command_factory=None," in source
    assert "with deny_python_network():" in source
    assert "load_configuration(env=settings)" in source
    assert "create_desktop_composition(" in source
    assert "from app.gui.app import" not in source
    assert "load_dotenv(" not in source


def test_desktop_memory_observability_accepts_missing_paper_order_book():
    from types import SimpleNamespace
    from app.composition.desktop_observability import create_desktop_memory_observability

    captured = {}
    def factory(providers, **kwargs):
        captured.update(providers)
        return SimpleNamespace(enabled=False)

    owner = SimpleNamespace(memory_metrics=lambda: {"count": 3})
    projections = SimpleNamespace(
        **{key: owner for key in (
            "order_projection", "position_projection", "decision_projection",
            "health_projection", "watchlist_projection", "timeline_projection",
        )}
    )
    options = dict(
        memory_observability_enabled=False,
        memory_observability_path="disposable-unused.jsonl",
        memory_observability_interval_seconds=60.0,
        memory_tracemalloc_enabled=False,
        memory_tracemalloc_snapshot_interval_seconds=600.0,
        memory_gc_tracked_objects_enabled=False,
    )
    base = dict(
        operational_configuration=SimpleNamespace(**options),
        warrior_forward_sidecar=None,
        runtime_driver_metrics=lambda *args: {},
        trade_intelligence_observer=owner,
        adaptive_entry_research_observer=owner,
        crypto_research_runtime=owner,
        runtime_projections=projections,
        state_store=owner,
        bus=owner,
        observability_factory=factory,
    )
    create_desktop_memory_observability(**base, paper_order_book=None)
    assert captured["paper_order_book"]() == {}
    create_desktop_memory_observability(**base, paper_order_book=owner)
    assert captured["paper_order_book"]() == {"count": 3}


def test_composition_qt_cleanup_skips_deleted_window_without_wrapper_access():
    from tools.atlas_pr161_isolated_desktop_composition import (
        close_qt_window_if_valid,
    )

    class DeletedWrapper:
        def isVisible(self):
            raise AssertionError("DELETED_QT_WRAPPER_WAS_ACCESSED")
        def close(self):
            raise AssertionError("DELETED_QT_WRAPPER_WAS_CLOSED")

    close_qt_window_if_valid(DeletedWrapper(), lambda window: False)
    close_qt_window_if_valid(None, lambda window: False)


def test_composition_qt_cleanup_closes_only_live_visible_windows():
    from tools.atlas_pr161_isolated_desktop_composition import (
        close_qt_window_if_valid,
    )

    class Window:
        def __init__(self, visible):
            self.visible = visible
            self.closed = False
        def isVisible(self):
            return self.visible
        def close(self):
            self.closed = True

    visible = Window(True)
    hidden = Window(False)
    close_qt_window_if_valid(visible, lambda window: True)
    close_qt_window_if_valid(hidden, lambda window: True)
    assert visible.closed
    assert not hidden.closed


def test_isolated_composition_stderr_classifier_accepts_known_qt_warnings():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    output = classify_child_stderr(
        "This plugin does not support propagateSizeHints()\n"
        "This plugin does not support raise()\n"
    )
    assert output == {
        "stderr_line_count": 2,
        "qt_offscreen_warning_count": 2,
        "known_qt_font_warning_count": 0,
        "known_qt_font_directory_count": 0,
        "known_qt_font_explanation_count": 0,
        "unknown_stderr_line_count": 0,
        "unknown_stderr_categories": {},
        "unknown_stderr_signatures": [],
        "unknown_stderr_signatures_truncated": False,
    }


def test_isolated_composition_stderr_classifier_does_not_leak_unknown_text():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    output = classify_child_stderr("private/path/secret-token=unsafe\n")
    assert output["unknown_stderr_line_count"] == 1
    assert "private" not in str(output)
    assert "unsafe" not in str(output)


def test_isolated_composition_stderr_shape_reports_only_allowlisted_categories():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )

    source = (
        "This plugin does not support aNewCapability()\n"
        "qt.qpa.plugin: secret=NEVER_EMIT\n"
        "QObject:: unknown-private-object-id\n"
        "a/private/path/another-secret\n"
    )
    result = classify_child_stderr(source)
    assert result["unknown_stderr_line_count"] == 4
    assert result["unknown_stderr_categories"] == {
        "QT_PLUGIN_UNRECOGNIZED_CAPABILITY": 1,
        "QT_PLATFORM_DIAGNOSTIC": 1,
        "QT_OBJECT_LIFECYCLE_DIAGNOSTIC": 1,
        "UNCLASSIFIED": 1,
    }
    assert "NEVER_EMIT" not in str(result)
    assert "private" not in str(result)
    assert "secret" not in str(result)


def test_isolated_composition_stderr_signatures_are_bounded_and_secret_free():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )

    output = classify_child_stderr(
        "QFont::setFamily: SECRET_VALUE\\\\example-identifier\n"
        + "some-unrecognized-sensitive-info x" * 50 + "\n"
    )
    assert output["unknown_stderr_line_count"] == 2
    signatures = output["unknown_stderr_signatures"]
    assert signatures[0]["category"] == "QT_FONT_DIAGNOSTIC"
    assert signatures[1]["category"] == "UNCLASSIFIED"
    assert all(sig["length_band"] in {
        "UNDER_32", "32_TO_95", "96_TO_255", "256_PLUS"
    } for sig in signatures)
    assert "SECRET_VALUE" not in str(output)
    assert "example-identifier" not in str(output)
    assert "unrecognized-sensitive-info" not in str(output)


def test_isolated_composition_accepts_only_exact_qt_missing_font_pair():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    lines = (
        "QFontDatabase: Cannot find font directory "
        "C:\\\\user\\\\.venv\\\\Lib\\\\site-packages\\\\PySide6\\\\Qt\\\\lib\\\\fonts.\n"
        "Note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/) or switch to fontconfig.\n"
    )
    result = classify_child_stderr(lines)
    assert result["known_qt_font_warning_count"] == 2
    assert result["unknown_stderr_line_count"] == 0
    assert "user" not in str(result)
    assert "PySide6" not in str(result)


def test_isolated_composition_does_not_suppress_other_qt_font_errors():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    unexpected = (
        "QFontDatabase: Cannot find font directory C:\\\\private\\\\tokens.\n"
        "Note that Qt no longer ships fonts. Deploy some UNKNOWN code.\n"
        "QFontDatabase: error in font loader.\n"
    )
    result = classify_child_stderr(unexpected)
    assert result["known_qt_font_warning_count"] == 0
    assert result["unknown_stderr_line_count"] == 3
    assert "private" not in str(result)
    assert "UNKNOWN code" not in str(result)


def test_qt_font_explanation_requires_full_known_message():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    good = (
        "Note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/) or switch to fontconfig."
    )
    result = classify_child_stderr(good + "\n")
    assert result["known_qt_font_explanation_count"] == 1
    assert result["known_qt_font_directory_count"] == 0
    assert result["unknown_stderr_line_count"] == 0
    bad = classify_child_stderr(good + " extra warning\n")
    assert bad["known_qt_font_explanation_count"] == 0
    assert bad["unknown_stderr_line_count"] == 1


def test_unknown_qt_font_explanation_clues_are_booleans_only():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    message = (
        "Please note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/) or switch to fontconfig. "
        "PRIVATE_IDENTIFIER"
    )
    result = classify_child_stderr(message + "\n")
    assert result["unknown_stderr_line_count"] == 1
    assert result["known_qt_font_explanation_count"] == 0
    clues = result["unknown_stderr_signatures"][0]["qt_font_explanation_clues"]
    assert clues["starts_note_that"] is False
    assert clues["contains_no_longer_ships_fonts"] is True
    assert clues["contains_deploy_some"] is True
    assert clues["contains_dejavu_domain"] is True
    assert clues["contains_switch_to_fontconfig"] is True
    assert clues["ends_fontconfig_period"] is False
    assert all(type(value) is bool for value in clues.values())
    assert "PRIVATE_IDENTIFIER" not in str(result)


def test_qt_font_phrase_mismatch_reports_only_bounded_edit_structure():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    message = (
        "Note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/) or switch to fontconfig."
    )
    altered = message.replace("Deploy some", "Deploy some!")
    result = classify_child_stderr(altered + "\n")
    assert result["unknown_stderr_line_count"] == 1
    diff = result["unknown_stderr_signatures"][0]["qt_font_mismatch"]
    assert diff["matches_expected_exactly"] is False
    assert diff["relative_length"] == "LONGER"
    assert diff["changed_characters_band"] == "ONE"
    assert diff["change_operations"]["insert"] == 1
    assert all(k in {"insert", "delete", "replace"} for k in diff["change_operations"])
    assert "Deploy" not in str(result)
    assert "dejavu-fonts.github.io" not in str(result)


def test_qt_font_explanation_accepts_only_known_for_example_variant():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    expected = (
        "Note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/, for example) "
        "or switch to fontconfig."
    )
    result = classify_child_stderr(expected + "\n")
    assert result["known_qt_font_explanation_count"] == 1
    assert result["unknown_stderr_line_count"] == 0
    for injected in (" extra", " SECRET_TOKEN", " or connect to broker"):
        unexpected = classify_child_stderr(expected.replace("for example", "for example" + injected) + "\n")
        assert unexpected["known_qt_font_explanation_count"] == 0
        assert unexpected["unknown_stderr_line_count"] == 1
        assert injected.strip() not in str(unexpected)


def test_qt_font_source_exact_space_for_example_variant():
    from tools.atlas_pr161_isolated_desktop_composition import (
        classify_child_stderr,
    )
    source_wording = (
        "Note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/ for example) "
        "or switch to fontconfig."
    )
    result = classify_child_stderr(source_wording + "\n")
    assert result["known_qt_font_explanation_count"] == 1
    assert result["unknown_stderr_line_count"] == 0
    # Do not ignore any unrelated additional warning, even next to a known one.
    with_extra = classify_child_stderr(
        source_wording + "\n" + "unexpected-broker-warning\n"
    )
    assert with_extra["known_qt_font_explanation_count"] == 1
    assert with_extra["unknown_stderr_line_count"] == 1
    assert "unexpected-broker-warning" not in str(with_extra)


def test_operational_readiness_preflight_is_never_start_authority(tmp_path):
    from pathlib import Path
    from tools.atlas_pr161_operational_readiness_preflight import inspect
    source_root = Path(__file__).resolve().parents[2]
    result = inspect(source_root)
    assert result["source_boundaries_present"]
    assert result["source_boundaries_checked"] == 12
    assert result["safe_to_start_operational_atlas"] is False
    assert result["safe_to_merge_pr"] is False
    assert result["paper_entries_authorized"] is False
    assert result["real_paper_gateway_exercised"] is False
    assert result["production_capture_opened"] is False
    assert result["next_gate"] == "CONTROLLED_OFFLINE_PAPER_EXECUTION_AND_RECONCILIATION"


def test_operational_readiness_preflight_fails_closed_for_missing_sources(tmp_path):
    from tools.atlas_pr161_operational_readiness_preflight import inspect
    result = inspect(tmp_path)
    assert result["source_boundaries_present"] is False
    assert len(result["missing_boundary_ids"]) == 12
    assert result["safe_to_start_operational_atlas"] is False
    assert result["safe_to_merge_pr"] is False


def test_pr161_readiness_reports_paper_startup_order_mutation_risk():
    from pathlib import Path
    from tools.atlas_pr161_operational_readiness_preflight import inspect

    result = inspect(Path(__file__).resolve().parents[2])
    assert result["potential_startup_order_mutations"] == [
        "correlated_exit_cancellation",
        "startup_protection_reconciliation",
        "startup_quarantine_invocation",
        "working_buy_quarantine_cancellation",
    ]
    assert result["startup_order_mutation_gate"] == (
        "NOT_SAFE_TO_EXERCISE_WITH_REAL_ACCOUNT"
    )
    assert result["safe_to_start_operational_atlas"] is False
    assert result["paper_entries_authorized"] is False


def test_paper_startup_quarantine_reject_only_blocks_unqualified_buy():
    """Real quarantine policy, fake orders, no order book or broker gateway."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.equity_overhaul.admission import (
        QualifiedEquityTradingService, production_policy,
    )

    buy_request = SimpleNamespace(
        side=SimpleNamespace(value="BUY"), metadata={},
        strategy_lifecycle_id="WARRIOR_MOMENTUM_V1|TEST|initial",
        client_order_id="synthetic-buy",
    )
    sell_request = SimpleNamespace(
        side=SimpleNamespace(value="SELL"), metadata={},
        strategy_lifecycle_id="WARRIOR_MOMENTUM_V1|TEST|initial",
        client_order_id="synthetic-sell",
    )
    buy = SimpleNamespace(request=buy_request, order_id="synthetic-buy-order")
    sell = SimpleNamespace(request=sell_request, order_id="synthetic-sell-order")
    book = SimpleNamespace(open_orders=lambda: (buy, sell))

    def reject_cancel(_request):
        raise RuntimeError("ISOLATED_CANCEL_DENIED")

    underlying = Mock()
    underlying.cancel_order.side_effect = reject_cancel
    factory = Mock()
    factory.create_cancellation_request.return_value = object()
    service = QualifiedEquityTradingService(underlying, production_policy())
    assert service.quarantine_working_buys(book, factory) is False
    underlying.cancel_order.assert_called_once()
    underlying.place_order.assert_not_called()
    factory.create_cancellation_request.assert_called_once_with(
        "synthetic-buy-order", "synthetic-buy",
        source="equity-strategy-quarantine",
    )
    assert book.open_orders() == (buy, sell)


def test_paper_protection_reconciliation_without_campaign_never_dispatches():
    """Real protection method on a synthetic empty startup, no execution."""
    from unittest.mock import Mock
    from app.strategies.warrior_momentum.autonomous_paper import (
        AutonomousPaperExecutionBridge,
    )

    trading = Mock()
    commands = Mock()
    book = Mock()
    bridge = AutonomousPaperExecutionBridge(
        trading, commands, mode="PAPER", enabled=False, order_book=book,
    )
    assert bridge.reconcile_protection() == ()
    trading.cancel_order.assert_not_called()
    trading.place_order.assert_not_called()
    commands.create_cancellation_request.assert_not_called()
    commands.create_placement_request.assert_not_called()


def _synthetic_active_paper_protection_fixture(*, duplicate=False, stop_quantity=100, missing_stop=False, missing_structural_stop=False):
    """In-memory lifecycle; no database, gateway, or market data."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.paper_trading.order_models import OrderSide, OrderType
    from app.strategies.warrior_momentum.autonomous_paper import (
        AutonomousPaperExecutionBridge,
    )

    identity = "WARRIOR_MOMENTUM_V1|SYNTH|campaign"
    entry = SimpleNamespace(
        symbol="SYNTH", side=OrderSide.BUY, filled_quantity=Decimal("100"),
        created_at=NOW, order_id="synthetic-entry-order",
        request=SimpleNamespace(
            side=OrderSide.BUY, strategy_lifecycle_id=identity,
            structural_stop_price=(None if missing_structural_stop else Decimal("9")), metadata={},
        ),
    )
    def stop_order(name, quantity, minute):
        return SimpleNamespace(
            symbol="SYNTH", order_id=name,
            filled_quantity=Decimal("0"),
            remaining_quantity=Decimal(quantity),
            updated_at=NOW + timedelta(minutes=minute),
            request=SimpleNamespace(
                side=OrderSide.SELL, order_type=OrderType.STOP,
                strategy_lifecycle_id=identity,
                client_order_id="client-" + name,
                stop_price=Decimal("9"),
                metadata={},
            ),
        )

    stop1 = stop_order("stop-1", stop_quantity, 1)
    stops = (() if missing_stop else
             (stop1, stop_order("stop-2", stop_quantity, 2)) if duplicate else (stop1,))
    book = SimpleNamespace(
        history=lambda: (entry, *stops),
        open_orders_for_symbol=lambda _symbol: stops,
    )
    trading = Mock()
    trading.cancel_order.side_effect = RuntimeError("ISOLATED_CANCEL_DENIED")
    command_factory = Mock()
    command_factory.create_cancellation_request.return_value = object()
    amend = Mock(side_effect=RuntimeError("ISOLATED_AMEND_DENIED"))
    bridge = AutonomousPaperExecutionBridge(
        trading, command_factory, mode="PAPER", enabled=False,
        order_book=book, protection_amender=amend,
    )
    bridge._active_by_symbol["SYNTH"] = identity
    return bridge, trading, command_factory, amend, stops


def test_active_paper_duplicate_stops_rejected_cancel_keeps_position_unready():
    bridge, trading, commands, amender, stops = (
        _synthetic_active_paper_protection_fixture(duplicate=True)
    )
    assert bridge.reconcile_protection() == ()
    assert "SYNTH" in bridge._management_incomplete
    assert bridge._active_by_symbol["SYNTH"].endswith("|campaign")
    assert len(stops) == 2
    trading.cancel_order.assert_called_once()
    trading.place_order.assert_not_called()
    commands.create_placement_request.assert_not_called()
    amender.assert_not_called()


def test_active_paper_stop_quantity_mismatch_rejected_amend_does_not_cancel():
    bridge, trading, commands, amender, stops = (
        _synthetic_active_paper_protection_fixture(stop_quantity=25)
    )
    assert bridge.reconcile_protection() == ()
    assert "SYNTH" in bridge._management_incomplete
    assert stops[0].remaining_quantity == Decimal("25")
    amender.assert_called_once_with("stop-1", 100, Decimal("9"))
    trading.cancel_order.assert_not_called()
    trading.place_order.assert_not_called()
    commands.create_placement_request.assert_not_called()


def test_active_paper_matching_stop_reconciles_without_order_mutation():
    bridge, trading, commands, amender, stops = (
        _synthetic_active_paper_protection_fixture(stop_quantity=100)
    )
    assert bridge.reconcile_protection() == ("SYNTH",)
    assert "SYNTH" not in bridge._management_incomplete
    assert len(stops) == 1
    trading.cancel_order.assert_not_called()
    trading.place_order.assert_not_called()
    commands.create_cancellation_request.assert_not_called()
    commands.create_placement_request.assert_not_called()
    amender.assert_not_called()


def test_active_paper_missing_stop_and_missing_geometry_stays_incomplete():
    bridge, trading, commands, amender, stops = (
        _synthetic_active_paper_protection_fixture(
            missing_stop=True, missing_structural_stop=True,
        )
    )
    assert stops == ()
    assert bridge.reconcile_protection() == ()
    assert "SYNTH" in bridge._management_incomplete
    assert "SYNTH" in bridge._active_by_symbol
    trading.cancel_order.assert_not_called()
    trading.place_order.assert_not_called()
    commands.create_cancellation_request.assert_not_called()
    commands.create_placement_request.assert_not_called()
    amender.assert_not_called()



@pytest.mark.parametrize("context_matches", (False, True))
def test_recovered_management_incomplete_is_never_ready(context_matches):
    """Valid lifecycle evidence cannot mask an unresolved recovered STOP."""
    from unittest.mock import patch
    from app.strategies.warrior_momentum.autonomous_paper import (
        AutonomousManagementReadiness, AutonomousPaperExecutionBridge,
    )

    bridge, trading, commands, amender, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    bridge._recovered_symbols.add("SYNTH")
    identity = bridge._active_by_symbol["SYNTH"]
    bridge.management_context_source = (
        (lambda _symbol: identity) if context_matches else None
    )
    # The bridge is slotted, so patch the methods on its class rather than
    # attempting to set read-only attributes on the instance.
    with patch.object(
        AutonomousPaperExecutionBridge, "_execution_lifecycle",
        return_value=(identity, False),
    ), patch.object(
        AutonomousPaperExecutionBridge, "_authoritative_quantity",
        return_value=100,
    ):
        initially = bridge.management_readiness("SYNTH")
        assert initially in (
            AutonomousManagementReadiness.READY,
            AutonomousManagementReadiness.RECOVERED_READY,
        )
        bridge._management_incomplete.add("SYNTH")
        assert (
            bridge.management_readiness("SYNTH")
            is AutonomousManagementReadiness.RECONCILIATION_REQUIRED
        )
        trading.place_order.assert_not_called()
        trading.cancel_order.assert_not_called()
        commands.create_placement_request.assert_not_called()
        amender.assert_not_called()




@pytest.mark.parametrize("gateway_outcome", ("uncertain", "rejected", "exception"))
def test_direct_stop_dispatch_uses_durable_claim_across_restarts(
    tmp_path, gateway_outcome,
):
    """Non-recovery STOP paths cannot retry an already dispatched intent."""
    from types import SimpleNamespace
    from app.paper_gateway.durable_store import DurablePaperExecutionStore
    from app.order_placement import OrderPlacementDecision

    path = tmp_path / "direct-stop-intent.sqlite3"
    store = DurablePaperExecutionStore(
        path, account_id="synthetic-paper-only",
    )
    bridge, trading, commands, _, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    bridge.durable_store = store
    identity = bridge._active_by_symbol["SYNTH"]
    commands.create_placement_request.return_value = object()
    if gateway_outcome == "exception":
        trading.place_order.side_effect = RuntimeError("SYNTHETIC_ACK_LOST")
    else:
        trading.place_order.return_value = SimpleNamespace(
            success=False,
            decision=(
                OrderPlacementDecision.GATEWAY_FAILURE
                if gateway_outcome == "uncertain"
                else OrderPlacementDecision.ORDER_REJECTED
            ),
        )
    try:
        if gateway_outcome == "exception":
            with pytest.raises(RuntimeError, match="SYNTHETIC_ACK_LOST"):
                bridge._place_exit(
                    "SYNTH", 100, Decimal("9"), "STOP", identity,
                )
        else:
            outcome = bridge._place_exit(
                "SYNTH", 100, Decimal("9"), "STOP", identity,
            )
            assert not outcome.protection_active
        assert trading.place_order.call_count == 1
        assert len(store.protective_stop_intents()) == 1

        # Same-process retry cannot reach a gateway, including after
        # definitive local rejection: local outcome is not broker truth.
        retry = bridge._place_exit(
            "SYNTH", 100, Decimal("9"), "STOP", identity,
        )
        assert not retry.protection_active
        assert trading.place_order.call_count == 1

        store.close()
        reopened = DurablePaperExecutionStore(
            path, account_id="synthetic-paper-only",
        )
        try:
            another, fresh_trading, fresh_commands, _, _ = (
                _synthetic_active_paper_protection_fixture(missing_stop=True)
            )
            another.durable_store = reopened
            blocked = another._place_exit(
                "SYNTH", 100, Decimal("9"), "STOP", identity,
            )
            assert not blocked.protection_active
            fresh_trading.place_order.assert_not_called()
            fresh_commands.create_placement_request.assert_not_called()
            assert len(reopened.protective_stop_intents()) == 1
        finally:
            reopened.close()
    finally:
        store.close()



def test_missing_durable_store_blocks_recovered_stop_dispatch():
    """No durable claim means no gateway call even with valid STOP geometry."""
    bridge, trading, commands, amender, stops = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    assert stops == ()
    assert bridge.durable_store is None
    assert bridge.reconcile_protection() == ()
    assert bridge.reconcile_protection() == ()
    assert "SYNTH" in bridge._management_incomplete
    assert "SYNTH" in bridge._active_by_symbol
    trading.place_order.assert_not_called()
    trading.cancel_order.assert_not_called()
    commands.create_placement_request.assert_not_called()
    commands.create_cancellation_request.assert_not_called()
    amender.assert_not_called()




def test_protective_gateway_failure_is_not_classified_as_rejection():
    """The bridge preserves the uncertainty of a failed gateway ACK."""
    from types import SimpleNamespace
    from app.order_placement import OrderPlacementDecision
    from app.strategies.warrior_momentum.autonomous_paper import (
        PaperExitSubmissionFailureReason,
    )

    bridge, trading, commands, _, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    commands.create_placement_request.return_value = object()
    trading.place_order.return_value = SimpleNamespace(
        success=False, decision=OrderPlacementDecision.GATEWAY_FAILURE,
    )
    decision = bridge._place_exit(
        "SYNTH", 100, Decimal("9"), "STOP",
        "WARRIOR_MOMENTUM_V1|SYNTH|campaign",
    )
    assert decision.failure_reason is PaperExitSubmissionFailureReason.GATEWAY_ACK_UNCERTAIN
    assert decision.protection_active is False
    assert "SYNTH" in bridge._management_incomplete
    trading.place_order.assert_called_once()


def test_protective_explicit_rejection_is_distinct_from_uncertain_ack():
    from types import SimpleNamespace
    from app.order_placement import OrderPlacementDecision
    from app.strategies.warrior_momentum.autonomous_paper import (
        PaperExitSubmissionFailureReason,
    )

    bridge, trading, commands, _, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    commands.create_placement_request.return_value = object()
    trading.place_order.return_value = SimpleNamespace(
        success=False, decision=OrderPlacementDecision.ORDER_REJECTED,
    )
    decision = bridge._place_exit(
        "SYNTH", 100, Decimal("9"), "STOP",
        "WARRIOR_MOMENTUM_V1|SYNTH|campaign",
    )
    assert decision.failure_reason is PaperExitSubmissionFailureReason.GATEWAY_REJECTED
    assert decision.protection_active is False
    assert "SYNTH" in bridge._management_incomplete
    trading.place_order.assert_called_once()



def test_recovered_missing_stop_explicit_rejection_remains_unresolved(tmp_path):
    """Even a rejected fake dispatch cannot bypass its previously claimed intent."""
    from types import SimpleNamespace
    from app.paper_gateway.durable_store import DurablePaperExecutionStore
    from app.order_placement import OrderPlacementDecision

    store = DurablePaperExecutionStore(
        tmp_path / "explicit-rejection.sqlite3",
        account_id="synthetic-paper-only",
    )
    bridge, trading, commands, amender, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    bridge.durable_store = store
    commands.create_placement_request.return_value = object()
    trading.place_order.return_value = SimpleNamespace(
        success=False, decision=OrderPlacementDecision.ORDER_REJECTED,
    )
    try:
        assert bridge.reconcile_protection() == ()
        assert bridge.reconcile_protection() == ()
        trading.place_order.assert_called_once()
        assert "SYNTH" in bridge._management_incomplete
        trading.cancel_order.assert_not_called()
        amender.assert_not_called()
    finally:
        store.close()


def test_durable_protective_intent_claim_survives_store_restart(tmp_path):
    """Claims are scoped to active PAPER campaign and survive a new store."""
    from app.paper_gateway.durable_store import DurablePaperExecutionStore

    path = tmp_path / "isolated-paper-execution.sqlite3"
    first = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    try:
        assert first.claim_protective_stop_intent(
            lifecycle_id="synthetic|A|one", symbol="SYNTH",
        ) is True
        assert first.claim_protective_stop_intent(
            lifecycle_id="synthetic|A|one", symbol="SYNTH",
        ) is False
        assert first.claim_protective_stop_intent(
            lifecycle_id="synthetic|B|two", symbol="SYNTH",
        ) is True
    finally:
        first.close()
    restarted = DurablePaperExecutionStore(
        path, account_id="synthetic-paper-only",
    )
    try:
        assert restarted.claim_protective_stop_intent(
            lifecycle_id="synthetic|A|one", symbol="SYNTH",
        ) is False
        assert restarted.claim_protective_stop_intent(
            lifecycle_id="synthetic|B|two", symbol="SYNTH",
        ) is False
    finally:
        restarted.close()



def test_protective_stop_intent_inventory_is_read_only_and_restart_stable(tmp_path):
    from app.paper_gateway.durable_store import DurablePaperExecutionStore

    path = tmp_path / "inventory.sqlite3"
    first = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    try:
        assert first.protective_stop_intents() == ()
        assert first.claim_protective_stop_intent(
            lifecycle_id="synthetic|A|one", symbol="SYNTH",
        )
        before = first.protective_stop_intents()
        assert len(before) == 1
        assert before[0]["lifecycle_id"] == "synthetic|A|one"
        assert before[0]["symbol"] == "SYNTH"
        assert before[0]["role"] == "STOP"
        assert before[0]["campaign_id"] == first.active_campaign_id
        assert before[0]["claimed_at"]
        assert first.protective_stop_intents() == before
        assert not first.claim_protective_stop_intent(
            lifecycle_id="synthetic|A|one", symbol="SYNTH",
        )
    finally:
        first.close()
    restarted = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    try:
        assert restarted.protective_stop_intents() == before
        assert not restarted.claim_protective_stop_intent(
            lifecycle_id="synthetic|A|one", symbol="SYNTH",
        )
    finally:
        restarted.close()


def test_closed_store_refuses_protective_intent_inventory(tmp_path):
    import pytest
    from app.paper_gateway.durable_store import DurablePaperExecutionStore

    store = DurablePaperExecutionStore(
        tmp_path / "closed-inventory.sqlite3",
        account_id="synthetic-paper-only",
    )
    store.close()
    with pytest.raises(RuntimeError):
        store.protective_stop_intents()



def test_recovered_missing_stop_durable_intent_prevents_repeat_dispatch(tmp_path):
    """Retry after uncertain gateway ACK never invokes a second placement."""
    from types import SimpleNamespace
    from app.paper_gateway.durable_store import DurablePaperExecutionStore
    from app.order_placement import AcknowledgementState, OrderPlacementDecision

    path = tmp_path / "paper-intent.sqlite3"
    store = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    bridge, trading, commands, amender, stops = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    bridge.durable_store = store
    commands.create_placement_request.return_value = object()
    trading.place_order.return_value = SimpleNamespace(
        success=False, decision=OrderPlacementDecision.GATEWAY_FAILURE,
        acknowledgement_state=AcknowledgementState.FAILED,
    )
    try:
        assert bridge.reconcile_protection() == ()
        assert trading.place_order.call_count == 1
        assert bridge.reconcile_protection() == ()
        assert trading.place_order.call_count == 1
        assert "SYNTH" in bridge._management_incomplete
        assert bridge._active_by_symbol["SYNTH"].endswith("|campaign")
        store.close()
        restarted_store = DurablePaperExecutionStore(
            path, account_id="synthetic-paper-only",
        )
        try:
            restored, fresh_trading, fresh_commands, _, _ = (
                _synthetic_active_paper_protection_fixture(missing_stop=True)
            )
            restored.durable_store = restarted_store
            assert restored.reconcile_protection() == ()
            fresh_trading.place_order.assert_not_called()
            fresh_commands.create_placement_request.assert_not_called()
            assert "SYNTH" in restored._management_incomplete
        finally:
            restarted_store.close()
    finally:
        store.close()



def test_missing_stop_gateway_exception_retains_claim_and_continues(tmp_path):
    """A lost gateway response must not crash recovery or cause a retry."""
    from app.paper_gateway.durable_store import DurablePaperExecutionStore

    path = tmp_path / "uncertain-stop.sqlite3"
    store = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    bridge, trading, commands, amender, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    bridge.durable_store = store
    commands.create_placement_request.return_value = object()
    trading.place_order.side_effect = RuntimeError("SYNTHETIC_LOST_ACK")
    try:
        assert bridge.reconcile_protection() == ()
        assert bridge.reconcile_protection() == ()
        trading.place_order.assert_called_once()
        assert "SYNTH" in bridge._management_incomplete
        assert "SYNTH" in bridge._active_by_symbol
        trading.cancel_order.assert_not_called()
        amender.assert_not_called()
    finally:
        store.close()
    reopened = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    fresh, fresh_trading, fresh_commands, _, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    fresh.durable_store = reopened
    try:
        assert fresh.reconcile_protection() == ()
        fresh_trading.place_order.assert_not_called()
        fresh_commands.create_placement_request.assert_not_called()
        assert "SYNTH" in fresh._management_incomplete
    finally:
        reopened.close()


def test_concurrent_stop_intent_claim_allows_only_one_winner(tmp_path):
    """Independent store connections serialize claims across recovery workers."""
    from concurrent.futures import ThreadPoolExecutor
    from app.paper_gateway.durable_store import DurablePaperExecutionStore

    path = tmp_path / "concurrent-stop.sqlite3"
    first = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    second = DurablePaperExecutionStore(path, account_id="synthetic-paper-only")
    try:
        def claim(store):
            return store.claim_protective_stop_intent(
                lifecycle_id="WARRIOR_MOMENTUM_V1|SYNTH|campaign",
                symbol="SYNTH",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_result = pool.submit(claim, first)
            second_result = pool.submit(claim, second)
            results = (first_result.result(), second_result.result())
        assert sorted(results) == [False, True]
        assert claim(first) is False
        assert claim(second) is False
    finally:
        first.close()
        second.close()



def test_recovered_missing_stop_closed_store_fails_without_dispatch(tmp_path):
    from app.paper_gateway.durable_store import DurablePaperExecutionStore
    store = DurablePaperExecutionStore(
        tmp_path / "closed.sqlite3", account_id="synthetic-paper-only",
    )
    store.close()
    bridge, trading, commands, amender, _ = (
        _synthetic_active_paper_protection_fixture(missing_stop=True)
    )
    bridge.durable_store = store
    assert bridge.reconcile_protection() == ()
    assert "SYNTH" in bridge._management_incomplete
    trading.place_order.assert_not_called()
    commands.create_placement_request.assert_not_called()
    amender.assert_not_called()
