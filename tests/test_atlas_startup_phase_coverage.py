"""Regression coverage for payload-free desktop startup checkpoint boundaries.

This test parses source rather than starting a PAPER runtime or accessing
broker/network/SQLite state.
"""
from __future__ import annotations

import ast
from pathlib import Path


def test_desktop_startup_checkpoints_cover_recovery_boundaries() -> None:
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "composition" / "desktop.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    phases = [
        call.args[1].value
        for call in sorted(ast.walk(tree), key=lambda node: node.lineno if hasattr(node, "lineno") else -1)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "_composition_startup_phase"
        and len(call.args) == 2
        and isinstance(call.args[1], ast.Constant)
        and isinstance(call.args[1].value, str)
    ]
    required = (
        "state_store_created",
        "intelligence_composition_created",
        "projection_composition_created",
        "market_services_created",
        "paper_gateway_create_started",
        "paper_gateway_created",
        "paper_order_projection_restored",
        "paper_order_history_loaded",
        "position_reconciliation_completed",
        "working_buy_quarantine_started",
        "working_buy_quarantine_completed",
        "protection_reconciliation_completed",
        "paper_strategy_wiring_completed",
        "taxonomy_recovery_started",
        "taxonomy_recovery_completed",
        "warrior_sidecar_construction_started",
        "warrior_sidecar_constructed",
        "native_only_execution_bound",
        "warrior_lifecycle_restore_started",
        "warrior_lifecycle_restore_completed",
        "optional_research_created",
        "memory_observability_created",
        "symbol_intelligence_bundle_created",
        "desktop_runtime_finalized",
    )
    assert all(phases.count(label) == 1 for label in required)
    # AST nodes are explicitly sorted by source line before checking order.
    # Fail if any recovery boundaries are inverted.
    indices = [phases.index(label) for label in required]
    assert indices == sorted(indices)
