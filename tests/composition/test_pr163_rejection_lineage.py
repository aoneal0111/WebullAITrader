"""Offline fixtures for rejection-observation lineage, without a runtime."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tools.atlas_pr163_rejection_lineage import review

AT = "2026-12-29T14:31:00+00:00"
BASE = dict(authority="OBSERVATION_ONLY", result="REFUSED",
            final_reason="ORDER_REJECTED", order_constructed=True,
            submission_attempted=True, placement_decision="ORDER_REJECTED")


class TestRejectionLineage(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "atlas-pr163-controlled-paper-fixture"
        (self.root / "db").mkdir(parents=True)
        (self.root / "test-session.json").write_text(json.dumps(dict(
            scope="FRESH_LOCAL_SIMULATOR_ONLY", state="CLOSED",
            broker_order_mutations_authorized=False)), encoding="utf-8")
        (self.root / "controlled-session-summary.json").write_text(json.dumps(dict(
            scope="CONTROLLED_LOCAL_PAPER_END_EVIDENCE_V1", process_close="CLEAN",
            broker_order_mutations_authorized=False)), encoding="utf-8")
        self.ledger = self.root / "db" / "paper-execution.sqlite3"
        with sqlite3.connect(self.ledger) as db:
            db.execute("CREATE TABLE metadata(key TEXT,value TEXT)")
            db.execute("INSERT INTO metadata VALUES ('environment','PAPER')")
            db.execute("CREATE TABLE orders(payload TEXT)")
            db.execute("CREATE TABLE events(sequence INTEGER PRIMARY KEY,event_type TEXT,payload TEXT)")
        self.capture = self.root / "db" / "forward-capture.sqlite3"
        with sqlite3.connect(self.capture) as db:
            db.execute("CREATE TABLE capture_records(record_type,symbol,timestamp,payload_json)")

    def add(self, lifecycle, symbol="TEST", **updates):
        payload = dict(BASE, lifecycle=lifecycle)
        payload.update(updates)
        with sqlite3.connect(self.capture) as db:
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
                       ("EXECUTION_GATE_DECISION", symbol, AT, json.dumps(payload)))

    def event(self, sequence, lifecycle, symbol="TEST", **updates):
        event = dict(sequence=sequence, event_type="ORDER_REJECTED", timestamp=AT,
                     symbol=symbol, message="TEST_REASON", fill=None,
                     order=dict(order_id=f"client-{sequence}", symbol=symbol, side="BUY",
                                quantity="10", status="REJECTED", filled_quantity="0",
                                lifecycle_id=lifecycle))
        event["order"].update(updates)
        with sqlite3.connect(self.ledger) as db:
            db.execute("INSERT INTO events VALUES (?,?,?)",
                       (sequence, "ORDER_REJECTED", json.dumps(event)))

    def test_repeat_observations_are_not_independent_orders(self):
        self.add("first")
        self.add("first")
        self.add("second")
        self.add(None)
        self.event(1, "first")
        before = {p: p.read_bytes() for p in (self.capture, self.ledger)}
        r = review(self.root)
        self.assertEqual(r["rejection_observations"], 4)
        self.assertEqual(r["distinct_recorded_lifecycles"], 2)
        self.assertEqual(r["observations_missing_identity"], 1)
        self.assertEqual(r["boundary_statuses"], {"NEGATIVE_ACKNOWLEDGMENT_RECORDED": 4})
        self.assertEqual(r["lifecycle_evidence_statuses"], {
            "SAME_LIFECYCLE_DURABLE_REJECTION_RECORDED": 1,
            "NO_SAME_LIFECYCLE_DURABLE_REJECTION_RECORDED": 1})
        self.assertEqual(r["lifecycle_examples"][0]["observation_count"], 2)
        self.assertFalse(r["execution_authorized"])
        for p, data in before.items():
            self.assertEqual(p.read_bytes(), data)

    def test_symbol_and_lifecycle_are_both_required(self):
        self.add("first")
        self.event(1, "first", symbol="OTHER")
        r = review(self.root)
        self.assertEqual(r["lifecycle_evidence_statuses"],
                         {"NO_SAME_LIFECYCLE_DURABLE_REJECTION_RECORDED": 1})

    def test_invalid_or_truncated_durable_evidence_is_not_proof_of_absence(self):
        self.add("first")
        self.event(1, "other", filled_quantity="1")
        r = review(self.root)
        self.assertFalse(r["durable_gateway_evidence_complete"])
        self.assertEqual(r["lifecycle_evidence_statuses"],
                         {"DURABLE_REJECTION_EVIDENCE_INCOMPLETE": 1})

    def test_missing_or_inconsistent_boundary_is_not_confirmed(self):
        self.add("first", order_constructed=False)
        with sqlite3.connect(self.capture) as db:
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
                       ("EXECUTION_GATE_DECISION", "TEST", AT,
                        json.dumps(dict(final_reason="ORDER_REJECTED", lifecycle="legacy"))))
            db.execute("INSERT INTO capture_records VALUES (?,?,?,?)",
                       ("EXECUTION_GATE_DECISION", "TEST", AT, "not-json"))
        r = review(self.root)
        self.assertEqual(r["status"], "PARTIAL_CAPTURE_INVALID")
        self.assertEqual(r["boundary_statuses"], {"BOUNDARY_FIELDS_INCONSISTENT": 1,
                                                 "BOUNDARY_FIELDS_UNRECORDED": 1})

    def test_active_session_refused(self):
        (self.root / "test-session.json").write_text(json.dumps(dict(
            scope="FRESH_LOCAL_SIMULATOR_ONLY", state="ACTIVE",
            broker_order_mutations_authorized=False)), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "CLEAN_CONTROLLED"):
            review(self.root)

    def test_capped_event_samples_not_complete(self):
        self.add("first")
        for n in range(1, 130):
            self.event(n, "other")
        r = review(self.root)
        self.assertEqual(r["durable_gateway_event_count"], 129)
        self.assertFalse(r["durable_gateway_evidence_complete"])
        self.assertEqual(r["lifecycle_evidence_statuses"],
                         {"DURABLE_REJECTION_EVIDENCE_INCOMPLETE": 1})
