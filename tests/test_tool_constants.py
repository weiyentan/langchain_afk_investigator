from __future__ import annotations

import ast
import inspect as stdlib_inspect
from pathlib import Path
from typing import Literal, get_type_hints

from afk_investigator import diagnostics, graph, inspection, tool_constants

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "afk_investigator"
TOOL_NAME_CONSTANTS = (
    "CLUSTER_OVERVIEW_TOOL_NAME",
    "OPENCODE_ACTIVITY_TOOL_NAME",
    "OPENCODE_RUNNER_TOOL_NAME",
    "FASTAPI_GATEWAY_TOOL_NAME",
)


def _imported_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            segments = node.module.split(".") if node.module else []
            targets.update(segments)
            if node.module is None or (
                not node.level and segments and segments[0] == "afk_investigator"
            ):
                for alias in node.names:
                    targets.update(alias.name.split("."))
    return targets


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                roots.add(node.module.split(".")[0])
            else:
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
    return roots


def test_tool_constants_expose_allowlisted_names_reasons_and_budget() -> None:
    assert tool_constants.CLUSTER_OVERVIEW_TOOL_NAME == "cluster_overview"
    assert tool_constants.OPENCODE_ACTIVITY_TOOL_NAME == "opencode_activity"
    assert tool_constants.OPENCODE_RUNNER_TOOL_NAME == "opencode_runner"
    assert tool_constants.FASTAPI_GATEWAY_TOOL_NAME == "fastapi_gateway"
    assert tool_constants.MAX_SUPPLEMENTAL_CALLS == 3
    assert tool_constants.ALLOWED_TOOL_NAMES == frozenset(
        {
            "cluster_overview",
            "fastapi_gateway",
            "opencode_activity",
            "opencode_runner",
        }
    )
    assert tool_constants.TOOL_CALL_REJECTION_REASONS == frozenset(
        {
            "malformed",
            "unknown_tool",
            "unavailable_tool",
            "invalid_arguments",
            "over_budget",
        }
    )


def test_safe_tool_name_accepts_only_allowlisted_strings() -> None:
    for name in (
        "cluster_overview",
        "fastapi_gateway",
        "opencode_activity",
        "opencode_runner",
    ):
        assert tool_constants.safe_tool_name(name) == name

    for bad in (
        None,
        1,
        True,
        ["opencode_runner"],
        {"name": "opencode_runner"},
        "fetch_awx_jobs",
        "opencode_runner\n",
        " opencode_runner",
        "opencode_runner ",
        "opencode_runner\x00",
        "OPENCODE_RUNNER",
        "cluster_overview; rm -rf /",
    ):
        assert tool_constants.safe_tool_name(bad) is None


def test_diagnostics_does_not_import_inspection_awx_gateway_or_httpx() -> None:
    targets = _imported_targets(SOURCE_ROOT / "diagnostics.py")
    assert targets.isdisjoint({"inspection", "awx", "gateway", "httpx"})


def test_tool_constants_is_dependency_free() -> None:
    assert _import_roots(SOURCE_ROOT / "tool_constants.py") <= {
        "__future__",
        "typing",
    }


def test_shared_constants_and_sanitizer_are_consistent() -> None:
    # Regression guard for the review finding: deliberately lock the shared
    # constant re-exports and removal of the duplicate `_safe_tool_name`
    # sanitizers.
    assert (
        diagnostics.SAFE_TOOL_NAMES
        == graph.ALLOWED_TOOL_NAMES
        == tool_constants.ALLOWED_TOOL_NAMES
    )
    assert diagnostics.SAFE_TOOL_NAMES is tool_constants.ALLOWED_TOOL_NAMES
    assert graph.ALLOWED_TOOL_NAMES is tool_constants.ALLOWED_TOOL_NAMES
    assert (
        diagnostics.TOOL_CALL_REJECTION_REASONS
        == tool_constants.TOOL_CALL_REJECTION_REASONS
    )
    assert graph.MAX_TOOL_CALLS == inspection.MAX_SUPPLEMENTAL_CALLS == 3
    assert diagnostics.safe_tool_name is tool_constants.safe_tool_name
    assert graph.safe_tool_name is tool_constants.safe_tool_name
    assert not hasattr(diagnostics, "_safe_tool_name")
    assert not hasattr(graph, "_safe_tool_name")
    for name in TOOL_NAME_CONSTANTS:
        assert getattr(inspection, name) == getattr(tool_constants, name)
    assert inspection.OPENCODE_TEMPLATE_ID == inspection.OPENCODE_ACTIVITY_TEMPLATE_ID


def test_error_envelope_scope_annotation_is_literal() -> None:
    method = inspection.AwxInspectionAdapter._error_envelope
    hints = get_type_hints(method)
    assert hints["scope"] == Literal["job", "events"]
    parameter = stdlib_inspect.signature(method).parameters["scope"]
    assert parameter.default == "events"
