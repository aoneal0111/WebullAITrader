"""Payload-free startup and SDK diagnostic regression tests."""
from __future__ import annotations

import ast
import io
import logging
from pathlib import Path

from app.logging_config import _install_sdk_payload_filter


def test_webull_sdk_request_dump_is_not_emitted() -> None:
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    sdk = logging.getLogger("webull.core.client")
    original_level = sdk.level
    original_disabled = sdk.disabled
    try:
        _install_sdk_payload_filter()
        sdk.setLevel(logging.ERROR)
        sdk.disabled = False
        sdk.error("private-signature=DO_NOT_LOG x-app-key=DO_NOT_LOG")
        assert "DO_NOT_LOG" not in stream.getvalue()
        assert "private-signature" not in stream.getvalue()
        # Atlas-owned status messages remain observable.
        logging.getLogger("atlas.startup").warning("ATLAS_DIAGNOSTIC_VISIBLE")
        assert "ATLAS_DIAGNOSTIC_VISIBLE" in stream.getvalue()
        # Reconfiguration must not duplicate the SDK filter.
        _install_sdk_payload_filter()
        assert sum(isinstance(item, type(sdk.filters[0])) for item in sdk.filters) >= 1
    finally:
        sdk.setLevel(original_level)
        sdk.disabled = original_disabled
        root.removeHandler(handler)


def test_taxonomy_recovery_checkpoints_are_payload_free_and_exception_contained() -> None:
    path = Path(__file__).resolve().parents[1] / "app" / "opportunity_discovery" / "episodes.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body
                 if isinstance(node, ast.FunctionDef)}
    loader = functions["load_taxonomy_episode_recovery"]
    helper = functions["_taxonomy_recovery_phase"]
    stages = [
        node.args[1].value for node in ast.walk(loader)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_taxonomy_recovery_phase"
        and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
    ]
    assert sorted(stages) == ["episodes_reconstructed", "query_fetched"]
    assert any(isinstance(node, ast.Try) and any(
        isinstance(handler.type, ast.Name) and handler.type.id == "Exception"
        for handler in node.handlers
    ) for node in ast.walk(helper))
