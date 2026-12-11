"""Source-level regression of GUI-close diagnostic boundaries.

This intentionally does not construct QApplication or open a PAPER database.
"""
from __future__ import annotations

import ast
from pathlib import Path


def test_gui_close_phase_markers_have_bounded_emission_and_contained_logging() -> None:
    source = (
        Path(__file__).resolve().parents[1] / "app" / "gui" / "main_window.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    close = functions["closeEvent"]
    log = functions["_log_gui_close_phase"]
    calls = [
        node.args[0].value
        for node in ast.walk(close)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_log_gui_close_phase"
        and node.args
        and isinstance(node.args[0], ast.Constant)
    ]
    assert sorted(calls) == sorted(
        ["received", "waiting_for_asset_task", "waiting_for_runtime", "accepted"]
    )
    assert any(isinstance(node, ast.Try) for node in ast.walk(log))
    assert all(
        source.count('close_wait_logged.add("'+name+'")') == 1
        for name in ("asset_task", "runtime")
    )


def test_gui_close_received_checkpoint_is_logged_once() -> None:
    source = (Path(__file__).resolve().parents[1] / "app" / "gui" / "main_window.py").read_text(encoding="utf-8")
    assert source.count('close_wait_logged.add("received")') == 1
    assert source.count('_log_gui_close_phase("received")') == 1
