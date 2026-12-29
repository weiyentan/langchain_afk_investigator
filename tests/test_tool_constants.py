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
    assert tool_constants.MAX_DIAGNOSTIC_TOOL_CALL_COUNT == 4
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


def test_summary_diagnostic_tool_call_counts_are_bounded_and_safe() -> None:
    event = diagnostics.build_diagnostic_event(
        correlation_id="a" * 32,
        operation="summary",
        provider="openrouter",
        outcome="failed",
        failure_category="tool_call_rejected",
        rejection_reason="over_budget",
        tool_name="cluster_overview",
        tool_call_count=3,
        tool_calls_requested=4,
        tool_calls_accepted=3,
        tool_calls_rejected=1,
        awx_inspection_launches_executed=3,
        tool_names=[
            "cluster_overview",
            "fetch_awx_jobs",
            "cluster_overview",
            "opencode_runner",
            "opencode_runner\nsecret",
        ],
        rejection_reasons=["over_budget", "made_up", "over_budget"],
    )
    assert event is not None
    assert event["tool_calls_requested"] == 4
    assert event["tool_calls_accepted"] == 3
    assert event["tool_calls_rejected"] == 1
    assert event["awx_inspection_launches_executed"] == 3
    assert event["tool_names"] == ["cluster_overview", "opencode_runner"]
    assert event["rejection_reasons"] == ["over_budget"]

    explanation = diagnostics.build_diagnostic_event(
        correlation_id="b" * 32,
        operation="explanation",
        provider="openrouter",
        outcome="success",
        tool_calls_requested=1,
        tool_names=["cluster_overview"],
        rejection_reasons=["over_budget"],
    )
    assert explanation is not None
    assert "tool_calls_requested" not in explanation
    assert "tool_names" not in explanation
    assert "rejection_reasons" not in explanation

    for invalid_count in (5, -1, True, False, "1", 1.0):
        unsafe = diagnostics.build_diagnostic_event(
            correlation_id="c" * 32,
            operation="summary",
            provider="openrouter",
            outcome="failed",
            failure_category="tool_call_rejected",
            rejection_reason="over_budget",
            tool_calls_requested=invalid_count,
            tool_calls_accepted=invalid_count,
            tool_calls_rejected=invalid_count,
            awx_inspection_launches_executed=invalid_count,
            tool_names=["fetch_awx_jobs", "opencode_runner; rm -rf /"],
            rejection_reasons=["made_up", "over_budget\nsecret"],
        )
        assert unsafe is not None
        assert unsafe["tool_calls_requested"] is None
        assert unsafe["tool_calls_accepted"] is None
        assert unsafe["tool_calls_rejected"] is None
        assert unsafe["awx_inspection_launches_executed"] is None
        assert unsafe["tool_names"] == []
        assert unsafe["rejection_reasons"] == []

    non_list = diagnostics.build_diagnostic_event(
        correlation_id="d" * 32,
        operation="summary",
        provider="openrouter",
        outcome="success",
        tool_names="cluster_overview",
        rejection_reasons="over_budget",
    )
    assert non_list is not None
    assert non_list["tool_names"] is None
    assert non_list["rejection_reasons"] is None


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
    assert (
        diagnostics.MAX_DIAGNOSTIC_TOOL_CALL_COUNT
        == graph.MAX_DIAGNOSTIC_TOOL_CALL_COUNT
        == tool_constants.MAX_DIAGNOSTIC_TOOL_CALL_COUNT
        == 4
    )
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
