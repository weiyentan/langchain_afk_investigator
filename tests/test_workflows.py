from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pr-container.yml"


def _load_workflow() -> Dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _triggers(data: Dict[str, Any]) -> Any:
    if "on" in data:
        return data["on"]
    return data.get(True)


def _job_steps(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    for job in data["jobs"].values():
        steps.extend(job.get("steps", []))
    return steps


def _run_text(data: Dict[str, Any]) -> str:
    return "\n".join(
        str(step.get("run", "")) for step in _job_steps(data) if "run" in step
    )


def test_pr_container_workflow_triggers_on_pull_request_only():
    data = _load_workflow()
    triggers = _triggers(data)
    assert isinstance(triggers, dict)
    assert "pull_request" in triggers
    assert "pull_request_target" not in triggers
    assert "push" not in triggers


def test_pr_container_workflow_has_least_privilege_permissions_and_no_secrets():
    data = _load_workflow()
    assert data.get("permissions") == {"contents": "read"}
    for job in data["jobs"].values():
        assert "permissions" not in job

    text = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"\bsecrets\s*\.", text) is None
    assert "github.token" not in text
    assert "personal" not in text.lower()
    assert "PAT" not in text


def test_pr_container_workflow_never_logs_in_pushes_or_publishes_images():
    text = WORKFLOW.read_text(encoding="utf-8")
    lowered = text.lower()

    forbidden = (
        "docker/login-action",
        "docker/build-push-action",
        "ghcr.io",
        "docker push",
        "docker image push",
        "docker manifest",
        "skopeo",
        "crane push",
        "packages: write",
        "packages:write",
        "registry login",
        "docker login",
    )
    for token in forbidden:
        assert token not in lowered, token
    assert "pull_request_target" not in lowered


def test_pr_container_workflow_builds_from_pr_head_and_runs_tests_then_smoke():
    data = _load_workflow()
    steps = _job_steps(data)

    checkout_steps = [
        step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 1
    checkout = checkout_steps[0]
    assert checkout.get("with", {}).get("ref") == (
        "${{ github.event.pull_request.head.sha }}"
    )
    assert checkout.get("with", {}).get("persist-credentials") is False

    setup_steps = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]
    assert len(setup_steps) == 1
    assert str(setup_steps[0].get("with", {}).get("python-version")) == "3.11"

    run = _run_text(data)
    assert "python -m pytest -q" in run
    assert re.search(
        r"docker build\b[^\n]*--file Dockerfile[^\n]*--tag afk-investigator:ci\b",
        run,
    )
    assert re.search(
        r"(?:bash\s+)?scripts/container-smoke\.sh\s+afk-investigator:ci\b", run
    )

    test_index = next(
        index
        for index, step in enumerate(steps)
        if "python -m pytest -q" in str(step.get("run", ""))
    )
    build_index = next(
        index
        for index, step in enumerate(steps)
        if "docker build" in str(step.get("run", ""))
    )
    smoke_index = next(
        index
        for index, step in enumerate(steps)
        if "scripts/container-smoke.sh" in str(step.get("run", ""))
    )
    assert test_index < build_index < smoke_index

    for step in steps:
        assert step.get("continue-on-error") is not True
        assert "if" not in step


def test_pr_container_workflow_only_uses_neutral_local_image_tag():
    data = _load_workflow()
    run = _run_text(data)
    tags: List[str] = []
    for match in re.finditer(r"docker build\b([^\n]*)", run):
        command = match.group(1)
        for tag_match in re.finditer(r"(?:--tag|-t)\s+(\S+)", command):
            tags.append(tag_match.group(1).strip("'\""))
    assert tags == ["afk-investigator:ci"]

    combined = run.lower()
    for forbidden in (
        "latest",
        "ghcr.io",
        "docker push",
        "docker login",
        "semver",
        "github.sha",
        "github.event.pull_request.number",
    ):
        assert forbidden not in combined, forbidden
    assert re.search(r":[0-9]+\.[0-9]+\.[0-9]+", combined) is None
    assert re.search(r"afk-investigator:pr[-_]?\d*", combined) is None
    assert "afk-investigator:main" not in combined
    assert "afk-investigator:sha-" not in combined
