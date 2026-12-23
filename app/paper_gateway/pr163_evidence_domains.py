"""PR163 read-only evidence-domain boundary for internal simulated PAPER orders.

Webull sandbox trading and Atlas's simulator have different account identities.
Never query simulator order IDs at the brokerage or infer that its historical
balances are broker positions. This diagnostic only classifies provenance.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

INTERNAL_PAPER_ACCOUNT = "paper-account"


def inspect_paper_evidence_domain_readonly(
    *, database_path: str | Path, broker_account_id: str | None = None,
) -> dict[str, object]:
    result = {
        "mode": "PR163_PAPER_EVIDENCE_DOMAIN_QUERY_ONLY",
        "classification": "UNVERIFIED",
        "internal_simulator_account_verified": False,
        "webull_account_binding_verified": False,
        "broker_order_lookup_applicable_to_simulator": False,
        "historical_simulator_records_resolved": False,
        "stop_claim_history_reconstructed": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
    }
    if (not isinstance(database_path, (str, Path))
        or broker_account_id is not None
        and (type(broker_account_id) is not str or not broker_account_id.strip())):
        return {**result, "issues": ("SCOPE_INVALID",)}
    path = Path(database_path)
    if not path.is_file() or path.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        return {**result, "issues": ("PAPER_STORE_MISSING",)}
    try:
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as conn:
            conn.execute("PRAGMA query_only=ON")
            fields = {r[1] for r in conn.execute("PRAGMA table_info(metadata)")}
            if not {"key", "value"} <= fields:
                return {**result, "issues": ("PAPER_STORE_SCHEMA_UNVERIFIED",)}
            metadata = dict(conn.execute(
                "SELECT key,value FROM metadata WHERE key IN "
                "('schema_version','environment','account_id','active_campaign_id')"
            ))
        if (metadata.get("schema_version") != "1"
            or metadata.get("environment") != "PAPER"
            or not metadata.get("active_campaign_id")
            or not metadata.get("account_id")):
            return {**result, "issues": ("PAPER_STORE_IDENTITY_UNVERIFIED",)}
        if metadata["account_id"] == INTERNAL_PAPER_ACCOUNT:
            return {
                **result,
                "classification": "ATLAS_INTERNAL_PAPER_SIMULATOR",
                "internal_simulator_account_verified": True,
                "issues": ("SIMULATOR_HISTORICAL_RECORDS_REQUIRE_LOCAL_DISPOSITION",),
            }
        if (broker_account_id is not None and metadata["account_id"] == broker_account_id):
            return {
                **result,
                "classification": "BROKER_ACCOUNT_ID_MATCH_NOT_ATTESTATION",
                "webull_account_binding_verified": True,
                "issues": ("ACCOUNT_ID_MATCH_NOT_BROKER_ATTESTATION",),
            }
        return {**result, "issues": ("UNKNOWN_PAPER_ACCOUNT_PROVENANCE",)}
    except (sqlite3.Error, OSError, ValueError):
        return {**result, "issues": ("PAPER_STORE_READ_FAILED",)}
