from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from afk_investigator import rules
from afk_investigator.service import (
    InvalidInvestigationRequest,
    validate_request_payload,
)
from afk_investigator.validate import (
    ContractValidationError,
    validate_document,
    validation_errors,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
FIXTURE_DIR = REPO_ROOT / "fixtures"
VALID_DIR = FIXTURE_DIR / "valid"
INVALID_DIR = FIXTURE_DIR / "invalid"
RUN_ID = "run-2026-001"
NOW = "2026-12-18T03:37:00Z"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def ev(
    evidence_id,
    source="awx",
    kind="execution_status",
    value="failed",
    execution_id="exec-1",
    state="established",
    run_id=RUN_ID,
):
    return {
        "evidence_id": evidence_id,
        "source": source,
        "source_link": "https://{}.example.invalid/evidence/{}".format(source, evidence_id),
        "identity": {"afk_run_id": run_id, "execution_id": execution_id},
        "observed_at": NOW,
        "fact_kind": kind,
        "fact_state": state,
        "fact_value": value,
    }


def source(source, status):
    return {"source": source, "status": status}


def binding(
    binding_id="binding-1",
    execution_id="exec-1",
    job_id="job-101",
    session_id=None,
    status="established",
    evidence_ids=("ev-awx-1",),
    run_id=RUN_ID,
):
    return {
        "binding_id": binding_id,
        "afk_run_id": run_id,
        "execution_id": execution_id,
        "job_id": job_id,
        "session_id": session_id,
        "status": status,
        "source": "awx",
        "source_link": "https://awx.example.invalid/api/v2/jobs/{}/".format(job_id),
        "evidence_ids": list(evidence_ids),
    }


def uncertainty(topic="execution_outcome", state="unknown", evidence_ids=(), detail=None):
    item = {
        "topic": topic,
        "state": state,
        "evidence_ids": list(evidence_ids),
    }
    if detail is not None:
        item["detail"] = detail
    return item


def make_response(
    evidence,
    bindings,
    source_states,
    uncertainties,
    explanation=None,
    include_explanation=False,
):
    response = {
        "schema_version": "1.0",
        "afk_run_id": RUN_ID,
        "evidence": evidence,
        "execution_bindings": bindings,
        "failure_stage": rules.derive_failure_stage(
            evidence=evidence,
            execution_bindings=bindings,
            source_states=source_states,
            uncertainties=uncertainties,
        ),
        "decision": rules.evaluate(
            evidence=evidence,
            execution_bindings=bindings,
            source_states=source_states,
            uncertainties=uncertainties,
        ),
        "source_states": source_states,
        "uncertainties": uncertainties,
    }
    if include_explanation:
        response["explanation"] = explanation
    return response


def both_match():
    return [
        source("gateway", "answered_with_match"),
        source("awx", "answered_with_match"),
    ]


def test_request_contract_accepts_minimal_and_rejects_extra():
    validate_document({"afk_run_id": "run-1"}, kind="request")

    with pytest.raises(ContractValidationError):
        validate_document({"afk_run_id": "run-1", "extra": True}, kind="request")


def test_established_failed_execution_maps_to_failure_detected():
    decision = rules.evaluate(
        evidence=[ev("ev-awx-1", kind="execution_status", value="failed")],
        execution_bindings=[],
        source_states=both_match(),
        uncertainties=[],
    )

    assert decision["category"] == "failure_detected"
    assert decision["recommended_action"] == "inspect_failure"
    assert decision["advisory_only"] is True
    assert decision["authorizes_action"] is False


def test_request_rejects_missing_malformed_and_extra_input():
    for payload in [
        {},
        {"afk_run_id": ""},
        {"afk_run_id": "   "},
        {"afk_run_id": "run 1"},
        {"afk_run_id": 123},
        {"afk_run_id": "run-1", "extra": True},
    ]:
        assert validation_errors(payload, kind="request"), payload

    assert validation_errors({"afk_run_id": "run-1"}, kind="request") == []


def test_request_rejects_whitespace_including_trailing_newline():
    assert validation_errors({"afk_run_id": "run-1"}, kind="request") == []
    assert validate_request_payload({"afk_run_id": "run-1"}) == "run-1"
    for value in ("abc\n", "abc ", " abc", "\tabc", "run\nid", "   "):
        payload = {"afk_run_id": value}
        assert validation_errors(payload, kind="request"), repr(value)
        assert validation_errors(payload), repr(value)
        with pytest.raises(ContractValidationError):
            validate_document(payload)
        with pytest.raises(InvalidInvestigationRequest):
            validate_request_payload(payload)


def test_rule_table_covers_every_supported_category_and_action():
    pairs = {(rule.category, rule.recommended_action) for rule in rules.RULE_TABLE}
    for category, action in rules.CATEGORY_ACTIONS.items():
        assert (category, action) in pairs
    assert {category for category, _ in pairs} == set(rules.DECISION_CATEGORIES)
    assert {action for _, action in pairs} == set(rules.RECOMMENDED_ACTIONS)


def test_every_decision_category_and_action_is_reachable():
    scenarios = {
        "no_failure_detected": rules.evaluate(
            evidence=[
                ev("ev-gw-run", source="gateway", kind="run_status", value="succeeded", execution_id=None),
                ev("ev-awx-1", kind="execution_status", value="succeeded"),
            ],
            execution_bindings=[binding()],
            source_states=both_match(),
            uncertainties=[],
        ),
        "failure_detected": rules.evaluate(
            evidence=[ev("ev-awx-1", kind="execution_status", value="failed")],
            execution_bindings=[binding()],
            source_states=both_match(),
            uncertainties=[],
        ),
        "execution_timed_out": rules.evaluate(
            evidence=[ev("ev-awx-1", kind="execution_status", value="timed_out")],
            execution_bindings=[binding()],
            source_states=both_match(),
            uncertainties=[],
        ),
        "execution_in_progress": rules.evaluate(
            evidence=[ev("ev-awx-1", kind="execution_status", value="running")],
            execution_bindings=[binding()],
            source_states=both_match(),
            uncertainties=[],
        ),
        "insufficient_evidence": rules.evaluate(
            evidence=[ev("ev-gw-run", source="gateway", kind="run_status", value="succeeded", execution_id=None)],
            execution_bindings=[],
            source_states=[source("gateway", "answered_with_match"), source("awx", "timed_out")],
            uncertainties=[],
        ),
        "conflicting_evidence": rules.evaluate(
            evidence=[
                ev("ev-gw-1", source="gateway", kind="execution_status", value="failed"),
                ev("ev-awx-1", source="awx", kind="execution_status", value="succeeded"),
            ],
            execution_bindings=[],
            source_states=both_match(),
            uncertainties=[],
        ),
        "unknown": rules.evaluate(
            evidence=[ev("ev-awx-1", kind="execution_status", value=None, state="not_established")],
            execution_bindings=[],
            source_states=both_match(),
            uncertainties=[uncertainty(state="not_established", evidence_ids=["ev-awx-1"])],
        ),
    }

    for expected_category, decision in scenarios.items():
        assert decision["category"] == expected_category
        assert decision["recommended_action"] == rules.CATEGORY_ACTIONS[expected_category]
        assert decision["advisory_only"] is True
        assert decision["authorizes_action"] is False
        assert decision["rule_id"] in rules.RULE_IDS

    reached_categories = {decision["category"] for decision in scenarios.values()}
    reached_actions = {decision["recommended_action"] for decision in scenarios.values()}
    assert reached_categories == set(rules.DECISION_CATEGORIES)
    assert reached_actions == set(rules.RECOMMENDED_ACTIONS)


def test_conflicting_and_ambiguous_evidence_fail_closed():
    conflict = rules.evaluate(
        evidence=[
            ev("ev-gw-1", source="gateway", kind="execution_status", value="failed"),
            ev("ev-awx-1", source="awx", kind="execution_status", value="succeeded"),
        ],
        execution_bindings=[],
        source_states=both_match(),
        uncertainties=[],
    )
    assert conflict["category"] == "conflicting_evidence"
    assert conflict["recommended_action"] == "manual_review"
    assert conflict["basis_evidence_ids"] == ["ev-awx-1", "ev-gw-1"]

    ambiguous_uncertainty = rules.evaluate(
        evidence=[ev("ev-awx-1", kind="execution_status", value="succeeded")],
        execution_bindings=[],
        source_states=both_match(),
        uncertainties=[uncertainty(state="ambiguous", evidence_ids=["ev-awx-1"])],
    )
    assert ambiguous_uncertainty["category"] == "conflicting_evidence"
    assert ambiguous_uncertainty["recommended_action"] == "manual_review"

    ambiguous_fact = rules.evaluate(
        evidence=[ev("ev-awx-1", kind="execution_status", value=None, state="ambiguous")],
        execution_bindings=[],
        source_states=both_match(),
        uncertainties=[],
    )
    assert ambiguous_fact["category"] == "conflicting_evidence"

    conflicting_bindings = rules.evaluate(
        evidence=[
            ev("ev-awx-1", kind="execution_status", value="succeeded"),
            ev("ev-awx-2", kind="execution_status", value="succeeded"),
        ],
        execution_bindings=[
            binding("binding-1", job_id="job-1", evidence_ids=["ev-awx-1"]),
            binding("binding-2", job_id="job-2", evidence_ids=["ev-awx-2"]),
        ],
        source_states=both_match(),
        uncertainties=[],
    )
    assert conflicting_bindings["category"] == "conflicting_evidence"
    assert conflicting_bindings["basis_evidence_ids"] == ["ev-awx-1", "ev-awx-2"]

    conflicting_stages = rules.evaluate(
        evidence=[
            ev("ev-awx-1", kind="failure_stage", value="gateway"),
            ev("ev-awx-2", kind="failure_stage", value="awx", execution_id="exec-2"),
        ],
        execution_bindings=[],
        source_states=both_match(),
        uncertainties=[],
    )
    assert conflicting_stages["category"] == "conflicting_evidence"
    assert conflicting_stages["recommended_action"] == "manual_review"


def test_source_failure_no_match_and_not_established_are_distinct():
    no_match = load_json(VALID_DIR / "response_insufficient_no_match.json")
    assert {state["source"]: state["status"] for state in no_match["source_states"]} == {
        "gateway": "answered_with_match",
        "awx": "answered_no_match",
    }
    assert no_match["decision"]["category"] == "insufficient_evidence"
    assert no_match["decision"]["recommended_action"] == "collect_missing_evidence"

    source_failed = load_json(VALID_DIR / "response_insufficient_source_failed.json")
    assert {state["source"]: state["status"] for state in source_failed["source_states"]} == {
        "gateway": "answered_with_match",
        "awx": "timed_out",
    }
    assert source_failed["decision"]["category"] == "insufficient_evidence"
    assert source_failed["decision"]["recommended_action"] == "collect_missing_evidence"

    for failure_status in ("unavailable", "failed", "timed_out"):
        decision = rules.evaluate(
            evidence=[],
            execution_bindings=[],
            source_states=[source("awx", failure_status)],
            uncertainties=[],
        )
        assert decision["category"] == "insufficient_evidence"
        assert decision["recommended_action"] == "collect_missing_evidence"

    not_established = load_json(VALID_DIR / "response_unknown_not_established.json")
    assert not_established["evidence"][0]["fact_state"] == "not_established"
    assert not_established["evidence"][0]["fact_value"] is None
    assert not_established["uncertainties"][0]["state"] == "not_established"
    assert not_established["decision"]["category"] == "unknown"
    assert not_established["decision"]["recommended_action"] == "manual_review"

    for fact_state in ("unknown", "not_established"):
        decision = rules.evaluate(
            evidence=[ev("ev-awx-1", value=None, state=fact_state)],
            execution_bindings=[],
            source_states=both_match(),
            uncertainties=[],
        )
        assert decision["category"] == "unknown"
        assert decision["recommended_action"] == "manual_review"


def test_unsupported_evidence_fails_closed_to_unknown():
    unsupported_kind = ev("ev-bad-1", kind="mystery_kind", value="whatever")
    decision = rules.evaluate(
        evidence=[unsupported_kind],
        execution_bindings=[],
        source_states=both_match(),
        uncertainties=[],
    )
    assert decision["category"] == "unknown"
    assert decision["recommended_action"] == "manual_review"
    assert decision["rule_id"] == "unsupported.fail_closed"
    assert decision["basis_evidence_ids"] == ["ev-bad-1"]

    empty = rules.evaluate(
        evidence=[],
        execution_bindings=[],
        source_states=[],
        uncertainties=[],
    )
    assert empty["category"] == "unknown"
    assert empty["recommended_action"] == "manual_review"
    assert empty["rule_id"] == "unknown.fail_closed"


def test_failure_stage_derivation_marks_unknown_when_not_established():
    def stage(evidence, bindings, sources, uncertainties):
        return rules.derive_failure_stage(
            evidence=evidence,
            execution_bindings=bindings,
            source_states=sources,
            uncertainties=uncertainties,
        )

    explicit = stage([ev("ev-awx-1", kind="failure_stage", value="gateway")], [], both_match(), [])
    assert explicit == {
        "status": "established",
        "value": "gateway",
        "evidence_ids": ["ev-awx-1"],
    }

    failed_exec = stage([ev("ev-awx-1", value="failed")], [], both_match(), [])
    assert failed_exec["status"] == "established"
    assert failed_exec["value"] == "execution"
    assert failed_exec["evidence_ids"] == ["ev-awx-1"]

    failed_run = stage(
        [ev("ev-gw-1", source="gateway", kind="run_status", value="failed", execution_id=None)],
        [],
        both_match(),
        [],
    )
    assert failed_run["status"] == "established"
    assert failed_run["value"] == "afk_run"

    healthy = stage(
        [
            ev("ev-gw-1", source="gateway", kind="run_status", value="succeeded", execution_id=None),
            ev("ev-awx-1", value="succeeded"),
        ],
        [],
        both_match(),
        [],
    )
    assert healthy["status"] == "established"
    assert healthy["value"] == "none"
    assert healthy["evidence_ids"] == ["ev-awx-1", "ev-gw-1"]

    in_progress = stage([ev("ev-awx-1", value="running")], [], both_match(), [])
    assert in_progress == {"status": "unknown", "value": None, "evidence_ids": []}

    conflict = stage(
        [
            ev("ev-gw-1", source="gateway", value="failed", execution_id=None),
            ev("ev-awx-1", value="succeeded"),
        ],
        [],
        both_match(),
        [],
    )
    assert conflict == {"status": "unknown", "value": None, "evidence_ids": []}

    empty = stage([], [], [], [])
    assert empty == {"status": "unknown", "value": None, "evidence_ids": []}


def test_same_evidence_always_yields_same_result_regardless_of_order():
    evidence = [
        ev("ev-gw-run", source="gateway", kind="run_status", value="succeeded", execution_id=None),
        ev("ev-awx-1", kind="execution_status", value="failed"),
        ev("ev-awx-2", kind="execution_status", value="succeeded", execution_id="exec-2"),
    ]
    bindings = [
        binding("binding-1", execution_id="exec-1", job_id="job-101", evidence_ids=["ev-awx-1"]),
        binding("binding-2", execution_id="exec-2", job_id="job-102", evidence_ids=["ev-awx-2"]),
    ]
    sources = both_match()
    uncertainties = []

    baseline = rules.evaluate(evidence, bindings, sources, uncertainties)
    baseline_stage = rules.derive_failure_stage(evidence, bindings, sources, uncertainties)
    assert baseline["category"] == "failure_detected"
    assert baseline["basis_evidence_ids"] == ["ev-awx-1"]

    for _ in range(5):
        assert rules.evaluate(evidence, bindings, sources, uncertainties) == baseline
        assert rules.derive_failure_stage(evidence, bindings, sources, uncertainties) == baseline_stage

    reversed_decision = rules.evaluate(
        list(reversed(evidence)),
        list(reversed(bindings)),
        list(reversed(sources)),
        list(reversed(uncertainties)),
    )
    assert reversed_decision == baseline
    assert rules.derive_failure_stage(
        list(reversed(evidence)),
        list(reversed(bindings)),
        list(reversed(sources)),
        list(reversed(uncertainties)),
    ) == baseline_stage


def test_explanation_slot_is_optional_and_cannot_change_deterministic_fields():
    deterministic_keys = [
        "schema_version",
        "afk_run_id",
        "evidence",
        "execution_bindings",
        "failure_stage",
        "decision",
        "source_states",
        "uncertainties",
    ]
    without_explanation = load_json(VALID_DIR / "response_failure_detected.json")
    with_explanation = load_json(VALID_DIR / "response_with_explanation.json")
    assert "explanation" not in without_explanation
    assert isinstance(with_explanation["explanation"], dict)

    for key in deterministic_keys:
        assert with_explanation[key] == without_explanation[key]

    validate_document(without_explanation)
    validate_document(with_explanation)

    misleading = copy.deepcopy(with_explanation)
    misleading["explanation"]["text"] = (
        "No failure occurred and the run succeeded; taking an action is authorized."
    )
    assert validate_document(misleading) == "response"
    for key in deterministic_keys:
        assert misleading[key] == without_explanation[key]

    with_null = copy.deepcopy(without_explanation)
    with_null["explanation"] = None
    validate_document(with_null)

    with_invalid_explanation = copy.deepcopy(without_explanation)
    with_invalid_explanation["explanation"] = {"text": "x", "unexpected": True}
    with pytest.raises(ContractValidationError):
        validate_document(with_invalid_explanation)


def test_legacy_run_status_evidence_remains_accepted():
    healthy = make_response(
        [
            ev("ev-gw-run", source="gateway", kind="run_status", value="succeeded", execution_id=None),
            ev("ev-awx-1", kind="execution_status", value="succeeded"),
        ],
        [binding()],
        both_match(),
        [],
    )
    assert validate_document(healthy) == "response"
    assert healthy["decision"]["category"] == "no_failure_detected"
    assert healthy["failure_stage"]["value"] == "none"

    failed = make_response(
        [ev("ev-gw-run", source="gateway", kind="run_status", value="failed", execution_id=None)],
        [],
        both_match(),
        [],
    )
    assert validate_document(failed) == "response"
    assert failed["decision"]["category"] == "failure_detected"
    assert failed["failure_stage"]["value"] == "afk_run"

    current = load_json(VALID_DIR / "response_summary_1_1.json")
    legacy_current = copy.deepcopy(current)
    run_evidence = legacy_current["evidence"][0]
    run_evidence["fact_kind"] = "run_status"
    run_evidence["fact_value"] = "succeeded"
    assert validate_document(legacy_current) == "response"
    assert legacy_current["decision"]["category"] == "no_failure_detected"


def _load_fixture_generator():
    import importlib.util

    script = REPO_ROOT / "scripts" / "generate_fixtures.py"
    spec = importlib.util.spec_from_file_location("generate_fixtures", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fixture_generator_is_current_and_uses_run_outcome():
    generator = _load_fixture_generator()
    valid_documents, invalid_documents = generator.build_documents()
    for directory, documents in (
        (VALID_DIR, valid_documents),
        (INVALID_DIR, invalid_documents),
    ):
        for name, expected in documents.items():
            assert load_json(directory / name) == expected, name

    response_documents = [
        load_json(path)
        for directory in (VALID_DIR, INVALID_DIR)
        for path in sorted(directory.glob("response_*.json"))
    ]
    fact_kinds = {
        item["fact_kind"]
        for document in response_documents
        for item in document.get("evidence", [])
    }
    assert "run_outcome" in fact_kinds
    assert "run_status" not in fact_kinds


def test_all_valid_fixtures_validate_and_cover_categories_and_actions():
    valid_files = sorted(VALID_DIR.glob("*.json"))
    assert valid_files

    response_categories = set()
    response_actions = set()
    for path in valid_files:
        document = load_json(path)
        assert validation_errors(document) == [], path
        kind = validate_document(document)
        if path.name.startswith("request_"):
            assert kind == "request"
        elif path.name.startswith("error_"):
            assert kind == "error"
        else:
            assert kind == "response"
            response_categories.add(document["decision"]["category"])
            response_actions.add(document["decision"]["recommended_action"])
            assert document["decision"]["advisory_only"] is True
            assert document["decision"]["authorizes_action"] is False

    assert response_categories == set(rules.DECISION_CATEGORIES)
    assert response_actions == set(rules.RECOMMENDED_ACTIONS)


def test_invalid_fixtures_are_rejected():
    invalid_files = sorted(INVALID_DIR.glob("*.json"))
    assert invalid_files

    for path in invalid_files:
        document = load_json(path)
        errors = validation_errors(document)
        assert errors, path
        with pytest.raises(ContractValidationError):
            validate_document(document)

    conflicting_as_healthy = load_json(INVALID_DIR / "response_conflicting_as_healthy.json")
    errors = validation_errors(conflicting_as_healthy)
    assert any("deterministic rule evaluation" in error for error in errors)
    assert any("failure_stage does not match" in error for error in errors)


def test_semantic_identity_reference_and_duplicate_checks():
    healthy = load_json(VALID_DIR / "response_no_failure_detected.json")

    wrong_identity = copy.deepcopy(healthy)
    wrong_identity["evidence"][0]["identity"]["afk_run_id"] = "run-other"
    assert any(
        "does not match response afk_run_id" in error
        for error in validation_errors(wrong_identity)
    )

    wrong_binding_identity = copy.deepcopy(healthy)
    wrong_binding_identity["execution_bindings"][0]["afk_run_id"] = "run-other"
    assert any(
        "does not match response afk_run_id" in error
        for error in validation_errors(wrong_binding_identity)
    )

    dangling_decision_ref = copy.deepcopy(healthy)
    dangling_decision_ref["decision"]["basis_evidence_ids"].append("ev-ghost")
    assert any("unknown evidence_id" in error for error in validation_errors(dangling_decision_ref))

    dangling_uncertainty_ref = copy.deepcopy(healthy)
    dangling_uncertainty_ref["uncertainties"].append(
        uncertainty(topic="evidence", state="unknown", evidence_ids=["ev-ghost"])
    )
    assert any("unknown evidence_id" in error for error in validation_errors(dangling_uncertainty_ref))

    duplicate_sources = copy.deepcopy(healthy)
    duplicate_sources["source_states"].append({"source": "gateway", "status": "answered_no_match"})
    assert any("duplicates source" in error for error in validation_errors(duplicate_sources))


def test_error_rejection_schema():
    error_document = load_json(VALID_DIR / "error_invalid_request.json")
    assert validate_document(error_document) == "error"

    bad_kind = copy.deepcopy(error_document)
    bad_kind["error"]["kind"] = "unexpected"
    assert validation_errors(bad_kind)

    missing_message = copy.deepcopy(error_document)
    del missing_message["error"]["message"]
    assert validation_errors(missing_message)

    extra_field = copy.deepcopy(error_document)
    extra_field["traceback"] = "secret internal detail"
    assert validation_errors(extra_field)


def _run_cli(*args):
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(SRC_DIR) if not existing else str(SRC_DIR) + os.pathsep + existing
    return subprocess.run(
        [sys.executable, "-m", "afk_investigator.validate", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_validation_cli_accepts_valid_fixtures_and_exits_nonzero_on_invalid():
    valid_files = sorted(VALID_DIR.glob("*.json"))
    valid_run = _run_cli(*[str(path) for path in valid_files])
    assert valid_run.returncode == 0, valid_run.stdout + valid_run.stderr
    assert valid_run.stdout.count("OK ") == len(valid_files)

    invalid_files = sorted(INVALID_DIR.glob("*.json"))
    invalid_run = _run_cli(*[str(path) for path in invalid_files])
    assert invalid_run.returncode != 0
    assert invalid_run.stdout.count("INVALID ") == len(invalid_files)
    assert "deterministic rule evaluation" in invalid_run.stdout

    directory_run = _run_cli(str(VALID_DIR))
    assert directory_run.returncode == 0, directory_run.stdout + directory_run.stderr
    directory_invalid_run = _run_cli(str(INVALID_DIR))
    assert directory_invalid_run.returncode != 0
