from __future__ import annotations

from afk_investigator import rules

RUN_ID = "run-2026-001"
SOURCE_STATES = [{"source": "gateway", "status": "answered_with_match"}]
COMBINED_SOURCE_STATES = [
    {"source": "gateway", "status": "answered_with_match"},
    {"source": "awx", "status": "answered_with_match"},
]


def run_outcome(value, state="established"):
    return {
        "evidence_id": "ev-gw-run",
        "source": "gateway",
        "source_link": "https://gateway.example.invalid/api/v1/afk/runs/{}".format(
            RUN_ID
        ),
        "identity": {"afk_run_id": RUN_ID, "execution_id": None},
        "observed_at": "2026-12-18T03:37:00Z",
        "fact_kind": "run_outcome",
        "fact_state": state,
        "fact_value": value,
    }


def execution_status(value="succeeded", source="gateway"):
    if source == "awx":
        evidence_id = "ev-awx-job-job-101"
        source_link = "https://awx.example.invalid/api/v2/jobs/job-101/"
    else:
        evidence_id = "ev-gw-execution-exec-1"
        source_link = (
            "https://gateway.example.invalid/api/v1/afk/executions/runs/"
            "{}#execution-exec-1".format(RUN_ID)
        )
    return {
        "evidence_id": evidence_id,
        "source": source,
        "source_link": source_link,
        "identity": {"afk_run_id": RUN_ID, "execution_id": "exec-1"},
        "observed_at": "2026-12-18T03:37:00Z",
        "fact_kind": "execution_status",
        "fact_state": "established",
        "fact_value": value,
    }


def test_merged_run_outcome_with_succeeded_execution_is_clean_success():
    evidence = [run_outcome("merged"), execution_status("succeeded")]
    decision = rules.evaluate(evidence, [], SOURCE_STATES, [])
    assert decision["category"] == "no_failure_detected"
    assert decision["recommended_action"] == "no_action"
    assert decision["rule_id"] == "no_failure.clean"
    assert rules.derive_failure_stage(evidence, [], SOURCE_STATES, []) == {
        "status": "established",
        "value": "none",
        "evidence_ids": ["ev-gw-execution-exec-1", "ev-gw-run"],
    }


def test_abandoned_run_outcome_is_failure_at_afk_run():
    evidence = [run_outcome("abandoned"), execution_status("succeeded")]
    decision = rules.evaluate(evidence, [], SOURCE_STATES, [])
    assert decision["category"] == "failure_detected"
    assert decision["recommended_action"] == "inspect_failure"
    assert decision["basis_evidence_ids"] == ["ev-gw-run"]
    assert rules.derive_failure_stage(evidence, [], SOURCE_STATES, []) == {
        "status": "established",
        "value": "afk_run",
        "evidence_ids": ["ev-gw-run"],
    }


def test_open_run_outcome_is_execution_in_progress():
    evidence = [run_outcome("open"), execution_status("succeeded")]
    decision = rules.evaluate(evidence, [], SOURCE_STATES, [])
    assert decision["category"] == "execution_in_progress"
    assert decision["recommended_action"] == "monitor_execution"
    assert decision["rule_id"] == "execution.in_progress"
    assert decision["basis_evidence_ids"] == ["ev-gw-run"]


def test_closed_run_outcome_fails_closed_to_manual_review():
    evidence = [run_outcome("closed"), execution_status("succeeded")]
    decision = rules.evaluate(evidence, [], SOURCE_STATES, [])
    assert decision["category"] == "unknown"
    assert decision["recommended_action"] == "manual_review"
    assert decision["rule_id"] == "unknown.fail_closed"


def test_missing_run_outcome_is_explicitly_unresolved():
    evidence = [run_outcome(None, state="not_established"), execution_status()]
    decision = rules.evaluate(evidence, [], SOURCE_STATES, [])
    assert decision["category"] == "unknown"
    assert decision["recommended_action"] == "manual_review"
    assert decision["rule_id"] == "evidence.unresolved"
    assert decision["basis_evidence_ids"] == ["ev-gw-run"]
    assert rules.derive_failure_stage(evidence, [], SOURCE_STATES, [])["status"] == "unknown"


def test_gateway_running_with_awx_pending_is_execution_in_progress():
    evidence = [
        execution_status("running", source="gateway"),
        execution_status("pending", source="awx"),
    ]
    decision = rules.evaluate(evidence, [], COMBINED_SOURCE_STATES, [])
    assert decision["category"] == "execution_in_progress"
    assert decision["recommended_action"] == "monitor_execution"
    assert decision["rule_id"] == "execution.in_progress"
    assert decision["basis_evidence_ids"] == [
        "ev-awx-job-job-101",
        "ev-gw-execution-exec-1",
    ]


def test_gateway_failed_with_awx_timed_out_is_execution_timed_out():
    evidence = [
        execution_status("failed", source="gateway"),
        execution_status("timed_out", source="awx"),
    ]
    decision = rules.evaluate(evidence, [], COMBINED_SOURCE_STATES, [])
    assert decision["category"] == "execution_timed_out"
    assert decision["recommended_action"] == "inspect_timeout"
    assert decision["rule_id"] == "execution.timed_out"
    assert decision["basis_evidence_ids"] == [
        "ev-awx-job-job-101",
        "ev-gw-execution-exec-1",
    ]
    assert rules.derive_failure_stage(evidence, [], COMBINED_SOURCE_STATES, []) == {
        "status": "established",
        "value": "execution",
        "evidence_ids": [
            "ev-awx-job-job-101",
            "ev-gw-execution-exec-1",
        ],
    }


def test_incompatible_gateway_and_awx_execution_statuses_still_conflict():
    for gateway_value, awx_value in (
        ("succeeded", "failed"),
        ("succeeded", "timed_out"),
        ("running", "failed"),
        ("cancelled", "timed_out"),
    ):
        evidence = [
            execution_status(gateway_value, source="gateway"),
            execution_status(awx_value, source="awx"),
        ]
        decision = rules.evaluate(evidence, [], COMBINED_SOURCE_STATES, [])
        assert decision["category"] == "conflicting_evidence"
        assert decision["recommended_action"] == "manual_review"
        assert decision["rule_id"] == "conflict.fail_closed"
        assert decision["basis_evidence_ids"] == [
            "ev-awx-job-job-101",
            "ev-gw-execution-exec-1",
        ]


def test_single_source_execution_statuses_are_unchanged():
    failed = rules.evaluate([execution_status("failed")], [], SOURCE_STATES, [])
    assert failed["category"] == "failure_detected"
    assert failed["rule_id"] == "failure.detected"
    timed_out = rules.evaluate([execution_status("timed_out")], [], SOURCE_STATES, [])
    assert timed_out["category"] == "execution_timed_out"
    assert timed_out["rule_id"] == "execution.timed_out"
