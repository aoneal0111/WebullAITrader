"""Source-only GUI construction timing coverage; no Qt window or broker startup."""
from __future__ import annotations

import ast
from pathlib import Path


def test_gui_construction_phase_boundaries_cover_initialization_order() -> None:
    path = Path(__file__).resolve().parents[1] / "app" / "gui" / "main_window.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    window = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                  and node.name == "MainWindow")
    constructor = next(node for node in window.body
                       if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    checkpoints = [
        (node.lineno, node.args[1].value)
        for node in ast.walk(constructor)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_gui_construction_phase"
        and len(node.args) == 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ]
    actual = [name for _, name in sorted(checkpoints)]
    assert actual == [
        "build_completed",
        "layout_restored",
        "presentation_created",
        "stylesheet_applied",
        "initial_state_rendered",
        "initial_warrior_rendered",
        "construction_completed",
    ]


def test_widget_build_subphases_are_monotonic_and_complete() -> None:
    path = Path(__file__).resolve().parents[1] / "app" / "gui" / "main_window.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    window = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                  and node.name == "MainWindow")
    build = next(node for node in window.body
                 if isinstance(node, ast.FunctionDef) and node.name == "_build")
    phases = [
        (node.lineno, node.args[1].value)
        for node in ast.walk(build)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_gui_construction_phase"
        and len(node.args) == 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ]
    assert [value for _, value in sorted(phases)] == [
        "build_sidebar_created",
        "build_asset_navigation_created",
        "build_dashboard_created",
        "build_secondary_pages_created",
        "build_controls_wired",
    ]


def test_gui_construction_logging_cannot_change_startup() -> None:
    path = Path(__file__).resolve().parents[1] / "app" / "gui" / "main_window.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    helper = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == "_gui_construction_phase")
    assert any(isinstance(node, ast.Try) and
               any(isinstance(handler.type, ast.Name)
                   and handler.type.id == "Exception" for handler in node.handlers)
               for node in ast.walk(helper))
    assert not any(isinstance(node, (ast.Raise, ast.With, ast.Await))
                   for node in ast.walk(helper))
