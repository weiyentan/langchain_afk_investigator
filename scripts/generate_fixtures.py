#!/usr/bin/env python3
"""Regenerate the static contract fixtures from deterministic rule evaluation."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from afk_investigator import rules  # noqa: E402

RUN_ID = "run-2026-001"
NOW = "2026-12-18T03:37:00Z"


def evidence(
    evidence_id,
    source,
    kind,
    value,
    execution_id=None,
    state="established",
    link=None,
):
    return {
        "evidence_id": evidence_id,
        "source": source,
        "source_link": link
        or "https://{}.example.invalid/evidence/{}".format(source, evidence_id),
        "identity": {"afk_run_id": RUN_ID, "execution_id": execution_id},
        "observed_at": NOW,
        "fact_kind": kind,
        "fact_state": state,
        "fact_value": value,
    }


def binding(binding_id, execution_id, job_id, evidence_ids):
    return {
        "binding_id": binding_id,
        "afk_run_id": RUN_ID,
        "execution_id": execution_id,
        "job_id": job_id,
        "session_id": None,
        "status": "established",
        "source": "awx",
        "source_link": "https://awx.example.invalid/api/v2/jobs/{}/".format(job_id),
        "evidence_ids": list(evidence_ids),
    }


def source_state(source, status):
    return {"source": source, "status": status}


def both_match():
    return [
        source_state("gateway", "answered_with_match"),
        source_state("awx", "answered_with_match"),
    ]


def response(evidence_items, bindings, source_states, uncertainties, explanation=None, include_explanation=False):
    document = {
        "schema_version": "1.0",
        "afk_run_id": RUN_ID,
        "evidence": evidence_items,
        "execution_bindings": bindings,
        "failure_stage": rules.derive_failure_stage(
            evidence=evidence_items,
            execution_bindings=bindings,
            source_states=source_states,
            uncertainties=uncertainties,
        ),
        "decision": rules.evaluate(
            evidence=evidence_items,
            execution_bindings=bindings,
            source_states=source_states,
            uncertainties=uncertainties,
        ),
        "source_states": source_states,
        "uncertainties": uncertainties,
    }
    if include_explanation:
        document["explanation"] = explanation
    return document


def build_documents():
    healthy = response(
        [
            evidence(
                "ev-gw-run",
                "gateway",
                "run_status",
                "succeeded",
                link="https://gateway.example.invalid/api/v1/afk-runs/{}".format(RUN_ID),
            ),
            evidence(
                "ev-awx-exec-1",
                "awx",
                "execution_status",
                "succeeded",
                execution_id="exec-1",
                link="https://awx.example.invalid/api/v2/jobs/101/",
            ),
        ],
        [binding("binding-1", "exec-1", "job-101", ["ev-awx-exec-1"])],
        both_match(),
        [],
    )

    failure = response(
        [
            evidence(
                "ev-gw-run",
                "gateway",
                "run_status",
                "succeeded",
                link="https://gateway.example.invalid/api/v1/afk-runs/{}".format(RUN_ID),
            ),
            evidence(
                "ev-awx-exec-1",
                "awx",
                "execution_status",
                "failed",
                execution_id="exec-1",
                link="https://awx.example.invalid/api/v2/jobs/101/",
            ),
            evidence(
                "ev-awx-exec-2",
                "awx",
                "execution_status",
                "succeeded",
                execution_id="exec-2",
                link="https://awx.example.invalid/api/v2/jobs/102/",
            ),
        ],
        [
            binding("binding-1", "exec-1", "job-101", ["ev-awx-exec-1"]),
            binding("binding-2", "exec-2", "job-102", ["ev-awx-exec-2"]),
        ],
        both_match(),
        [],
    )

    timed_out = response(
        [
            evidence(
                "ev-awx-exec-1",
                "awx",
                "execution_status",
                "timed_out",
                execution_id="exec-1",
                link="https://awx.example.invalid/api/v2/jobs/201/",
            )
        ],
        [binding("binding-1", "exec-1", "job-201", ["ev-awx-exec-1"])],
        [
            source_state("gateway", "answered_no_match"),
            source_state("awx", "answered_with_match"),
        ],
        [],
    )

    in_progress = response(
        [
            evidence(
                "ev-gw-run",
                "gateway",
                "run_status",
                "running",
                link="https://gateway.example.invalid/api/v1/afk-runs/{}".format(RUN_ID),
            ),
            evidence(
                "ev-awx-exec-1",
                "awx",
                "execution_status",
                "running",
                execution_id="exec-1",
                link="https://awx.example.invalid/api/v2/jobs/301/",
            ),
        ],
        [binding("binding-1", "exec-1", "job-301", ["ev-awx-exec-1"])],
        both_match(),
        [],
    )

    source_failed = response(
        [
            evidence(
                "ev-gw-run",
                "gateway",
                "run_status",
                "succeeded",
                link="https://gateway.example.invalid/api/v1/afk-runs/{}".format(RUN_ID),
            )
        ],
        [],
        [
            source_state("gateway", "answered_with_match"),
            source_state("awx", "timed_out"),
        ],
        [],
    )

    no_match = response(
        [
            evidence(
                "ev-gw-run",
                "gateway",
                "run_status",
                "succeeded",
                link="https://gateway.example.invalid/api/v1/afk-runs/{}".format(RUN_ID),
            )
        ],
        [],
        [
            source_state("gateway", "answered_with_match"),
            source_state("awx", "answered_no_match"),
        ],
        [],
    )

    conflicting = response(
        [
            evidence(
                "ev-gw-exec-1",
                "gateway",
                "execution_status",
                "failed",
                execution_id="exec-1",
            ),
            evidence(
                "ev-awx-exec-1",
                "awx",
                "execution_status",
                "succeeded",
                execution_id="exec-1",
                link="https://awx.example.invalid/api/v2/jobs/401/",
            ),
        ],
        [binding("binding-1", "exec-1", "job-401", ["ev-awx-exec-1"])],
        both_match(),
        [
            {
                "topic": "execution_outcome",
                "state": "conflicting",
                "evidence_ids": ["ev-awx-exec-1", "ev-gw-exec-1"],
                "detail": "Gateway and AWX disagree about execution status.",
            }
        ],
    )

    not_established = response(
        [
            evidence(
                "ev-awx-exec-1",
                "awx",
                "execution_status",
                None,
                execution_id="exec-1",
                state="not_established",
                link="https://awx.example.invalid/api/v2/jobs/501/",
            )
        ],
        [binding("binding-1", "exec-1", "job-501", ["ev-awx-exec-1"])],
        both_match(),
        [
            {
                "topic": "execution_outcome",
                "state": "not_established",
                "evidence_ids": ["ev-awx-exec-1"],
                "detail": "AWX job exists but its outcome is not established.",
            }
        ],
    )

    empty_unknown = response([], [], [], [])

    with_explanation = copy.deepcopy(failure)
    with_explanation["explanation"] = {
        "text": (
            "Advisory explanation only: one execution failed and a later recovery "
            "execution succeeded. No AFK or AWX action has been authorized."
        ),
        "provider": "example-provider",
        "model": "example-model",
    }

    with_explanation_failure = copy.deepcopy(failure)
    with_explanation_failure["explanation"] = {
        "text": (
            "Explanation unavailable: The explanation provider returned an error "
            "response. Deterministic evidence and advisory decision are unchanged."
        ),
        "status": "failed",
        "provider": "example-provider",
        "model": "example-model",
        "failure": {
            "code": "provider_error",
            "detail": "The explanation provider returned an error response.",
        },
    }

    summary_ok_response = copy.deepcopy(healthy)
    summary_ok_response["schema_version"] = "1.1"
    summary_ok_response["summary"] = {
        "version": "1",
        "status": "ok",
        "findings": [
            {
                "text": "Gateway and AWX report a successful execution.",
                "evidence_ids": ["ev-gw-run", "ev-awx-exec-1"],
            }
        ],
        "hypotheses": [
            {
                "text": "No additional failure hypothesis is indicated by the evidence.",
                "confirmed": False,
            }
        ],
        "next_checks": [
            {"text": "Review the linked Gateway run and AWX job source links."}
        ],
    }
    summary_unavailable_response = copy.deepcopy(failure)
    summary_unavailable_response["schema_version"] = "1.1"
    summary_unavailable_response["summary"] = {
        "version": "1",
        "status": "unavailable",
        "findings": [],
        "hypotheses": [],
        "next_checks": [],
        "failure": {
            "code": "not_configured",
            "detail": "The investigation model is not configured.",
        },
    }

    request_minimal = {"afk_run_id": RUN_ID}
    error_invalid_request = {
        "schema_version": "1.0",
        "error": {
            "code": "invalid_request",
            "kind": "rejection",
            "message": "Request must contain only a non-empty afk_run_id string.",
            "details": [{"field": "afk_run_id", "issue": "required"}],
        },
    }

    valid_documents = {
        "request_minimal.json": request_minimal,
        "response_no_failure_detected.json": healthy,
        "response_failure_detected.json": failure,
        "response_execution_timed_out.json": timed_out,
        "response_execution_in_progress.json": in_progress,
        "response_insufficient_source_failed.json": source_failed,
        "response_insufficient_no_match.json": no_match,
        "response_conflicting_evidence.json": conflicting,
        "response_unknown_not_established.json": not_established,
        "response_unknown_empty.json": empty_unknown,
        "response_with_explanation.json": with_explanation,
        "response_with_explanation_failure.json": with_explanation_failure,
        "response_summary_1_1.json": summary_ok_response,
        "response_summary_unavailable_1_1.json": summary_unavailable_response,
        "error_invalid_request.json": error_invalid_request,
    }

    invalid_extra_request = {"afk_run_id": RUN_ID, "extra": "not allowed"}

    invalid_extra_response = copy.deepcopy(healthy)
    invalid_extra_response["unexpected"] = True

    invalid_authorizes = copy.deepcopy(failure)
    invalid_authorizes["decision"]["authorizes_action"] = True

    invalid_source_state = copy.deepcopy(healthy)
    invalid_source_state["source_states"][0]["status"] = "mystery"

    invalid_conflicting_as_healthy = copy.deepcopy(conflicting)
    invalid_conflicting_as_healthy["decision"] = {
        "category": "no_failure_detected",
        "recommended_action": "no_action",
        "advisory_only": True,
        "authorizes_action": False,
        "rule_id": "no_failure.clean",
        "basis_evidence_ids": ["ev-gw-exec-1"],
    }
    invalid_conflicting_as_healthy["failure_stage"] = {
        "status": "established",
        "value": "none",
        "evidence_ids": ["ev-gw-exec-1"],
    }

    invalid_wrong_run_identity = copy.deepcopy(healthy)
    invalid_wrong_run_identity["evidence"][0]["identity"]["afk_run_id"] = "run-other"

    invalid_error_missing_code = {
        "schema_version": "1.0",
        "error": {"kind": "rejection", "message": "Missing code."},
    }

    invalid_summary_unknown_citation = copy.deepcopy(summary_ok_response)
    invalid_summary_unknown_citation["summary"]["findings"][0]["evidence_ids"] = [
        "ev-ghost"
    ]

    invalid_summary_confirmed_hypothesis = copy.deepcopy(summary_ok_response)
    invalid_summary_confirmed_hypothesis["summary"]["hypotheses"][0]["confirmed"] = True

    invalid_documents = {
        "request_extra_property.json": invalid_extra_request,
        "response_extra_property.json": invalid_extra_response,
        "response_authorizes_action.json": invalid_authorizes,
        "response_unknown_source_state.json": invalid_source_state,
        "response_conflicting_as_healthy.json": invalid_conflicting_as_healthy,
        "response_wrong_run_identity.json": invalid_wrong_run_identity,
        "response_summary_unknown_citation.json": invalid_summary_unknown_citation,
        "response_summary_confirmed_hypothesis.json": invalid_summary_confirmed_hypothesis,
        "error_missing_code.json": invalid_error_missing_code,
    }
    return valid_documents, invalid_documents


def write_documents(directory, documents):
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in sorted(documents.items()):
        path = directory / name
        path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        print("wrote {}".format(path.relative_to(ROOT)))


def main():
    valid_documents, invalid_documents = build_documents()
    write_documents(ROOT / "fixtures" / "valid", valid_documents)
    write_documents(ROOT / "fixtures" / "invalid", invalid_documents)


if __name__ == "__main__":
    main()
