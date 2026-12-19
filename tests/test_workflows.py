from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
PR_WORKFLOW = WORKFLOWS / "pr-container.yml"
REUSABLE_WORKFLOW = WORKFLOWS / "container-build-test.yml"
MAIN_WORKFLOW = WORKFLOWS / "main-container.yml"
RELEASE_WORKFLOW = WORKFLOWS / "release-container.yml"


def _load(path: Path) -> Dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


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


def _step_index(steps: List[Dict[str, Any]], predicate) -> int:
    return next(index for index, step in enumerate(steps) if predicate(step))


def test_pr_container_workflow_triggers_on_pull_request_only():
    data = _load(PR_WORKFLOW)
    triggers = _triggers(data)
    assert isinstance(triggers, dict)
    assert "pull_request" in triggers
    assert "pull_request_target" not in triggers
    assert "push" not in triggers
    assert "release" not in triggers


def test_pr_container_workflow_has_least_privilege_permissions_and_no_secrets():
    data = _load(PR_WORKFLOW)
    assert data.get("permissions") == {"contents": "read"}
    for job in data["jobs"].values():
        assert "permissions" not in job

    text = _text(PR_WORKFLOW)
    assert re.search(r"\bsecrets\s*[.:]", text) is None
    assert "github.token" not in text
    assert "personal" not in text.lower()
    assert re.search(r"\bPAT\b", text) is None


def test_pr_container_workflow_never_logs_in_pushes_or_publishes_images():
    text = _text(PR_WORKFLOW)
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
        "latest",
        "semver",
    )
    for token in forbidden:
        assert token not in lowered, token
    assert "pull_request_target" not in lowered


def test_pr_container_workflow_reuses_shared_definition_with_publish_disabled():
    data = _load(PR_WORKFLOW)
    jobs = data["jobs"]
    assert len(jobs) == 1
    job = next(iter(jobs.values()))
    assert job.get("uses") == "./.github/workflows/container-build-test.yml"
    assert "steps" not in job
    assert "run" not in job
    assert "secrets" not in job
    assert "permissions" not in job

    with_ = job.get("with", {})
    assert with_.get("ref") == "${{ github.event.pull_request.head.sha }}"
    assert with_.get("revision") == "${{ github.event.pull_request.head.sha }}"
    assert with_.get("publish") is False
    assert "tags" not in with_

    text = _text(PR_WORKFLOW)
    assert "afk-investigator:pr" not in text
    assert "github.sha" not in text


def test_reusable_workflow_declares_callable_inputs_and_outputs():
    data = _load(REUSABLE_WORKFLOW)
    triggers = _triggers(data)
    assert isinstance(triggers, dict)
    assert set(triggers) == {"workflow_call"}

    call = triggers["workflow_call"]
    inputs = call["inputs"]
    assert inputs["publish"]["type"] == "boolean"
    assert inputs["publish"]["default"] is False
    assert inputs["tags"]["type"] == "string"
    assert inputs["tags"]["default"] == ""
    assert inputs["ref"]["type"] == "string"
    assert inputs["ref"]["default"] == "${{ github.sha }}"
    assert inputs["revision"]["type"] == "string"
    assert inputs["revision"]["default"] == "${{ github.sha }}"
    assert inputs["version"]["type"] == "string"
    assert inputs["version"]["default"] == ""

    outputs = call["outputs"]
    assert "digest" in outputs
    assert "image_tags" in outputs
    assert "jobs." in str(outputs["digest"]["value"])
    assert "outputs.digest" in str(outputs["digest"]["value"])
    assert "outputs.image_tags" in str(outputs["image_tags"]["value"])

    jobs = data["jobs"]
    assert len(jobs) == 1
    job = next(iter(jobs.values()))
    assert job["outputs"]["digest"] == "${{ steps.publish.outputs.digest }}"
    assert job["outputs"]["image_tags"] == "${{ steps.guard.outputs.push_tags }}"
    assert "permissions" not in data


def test_reusable_workflow_runs_tests_build_and_smoke_before_guarded_publish():
    data = _load(REUSABLE_WORKFLOW)
    steps = _job_steps(data)

    checkout_steps = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 1
    checkout = checkout_steps[0]
    assert checkout.get("with", {}).get("ref") == "${{ inputs.ref }}"
    assert checkout.get("with", {}).get("persist-credentials") is False

    setup_steps = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]
    assert len(setup_steps) == 1
    assert str(setup_steps[0].get("with", {}).get("python-version")) == "3.11"

    job = next(iter(data["jobs"].values()))
    env = job.get("env", {})
    assert env.get("IMAGE_REVISION") == "${{ inputs.revision }}"
    assert env.get("IMAGE_VERSION") == "${{ inputs.version }}"
    assert "github.repository" in str(env.get("IMAGE_SOURCE", ""))

    run = _run_text(data)
    assert "python -m pytest -q" in run
    assert re.search(
        r"docker build\b[^\n]*--file Dockerfile[^\n]*--tag afk-investigator:ci\b",
        run,
    )
    assert len(re.findall(r"docker build\b", run)) == 1
    assert "org.opencontainers.image.revision" in run
    assert "org.opencontainers.image.source" in run
    assert re.search(
        r"(?:bash\s+)?scripts/container-smoke\.sh\s+afk-investigator:ci\b", run
    )
    assert "scripts/container-publish-guard.sh" in run
    workflow_text = _text(REUSABLE_WORKFLOW)
    assert "docker/build-push-action" not in workflow_text
    assert "docker/setup-buildx-action" not in workflow_text

    test_index = _step_index(
        steps, lambda step: "python -m pytest -q" in str(step.get("run", ""))
    )
    build_index = _step_index(
        steps, lambda step: "docker build" in str(step.get("run", ""))
    )
    smoke_index = _step_index(
        steps,
        lambda step: "scripts/container-smoke.sh" in str(step.get("run", "")),
    )
    login_index = _step_index(
        steps,
        lambda step: str(step.get("uses", "")).startswith("docker/login-action@"),
    )
    guard_index = _step_index(
        steps,
        lambda step: "scripts/container-publish-guard.sh"
        in str(step.get("run", "")),
    )
    publish_index = _step_index(steps, lambda step: step.get("id") == "publish")
    assert (
        test_index
        < build_index
        < smoke_index
        < login_index
        < guard_index
        < publish_index
    )

    for step in steps:
        assert step.get("continue-on-error") is not True
    for step in steps[:login_index]:
        assert "if" not in step

    login = steps[login_index]
    guard = steps[guard_index]
    publish = steps[publish_index]
    assert "${{ inputs.publish }}" in str(login["if"])
    assert "${{ inputs.publish }}" in str(guard["if"])
    assert "inputs.publish" in str(publish["if"])
    assert "steps.guard.outputs.push_tags != ''" in str(publish["if"])
    assert guard.get("id") == "guard"
    assert publish.get("id") == "publish"
    assert "uses" not in publish
    publish_env = publish.get("env", {})
    assert publish_env.get("PUSH_TAGS") == (
        "${{ steps.guard.outputs.push_tags }}"
    )

    publish_run = str(publish.get("run", ""))
    assert "set -euo pipefail" in publish_run
    assert "afk-investigator:ci" in publish_run
    assert "docker tag" in publish_run
    assert "docker push" in publish_run
    assert "docker build" not in publish_run
    assert "docker/build-push-action" not in yaml.safe_dump(publish)
    assert "docker image inspect" in publish_run
    assert "{{.Id}}" in publish_run
    assert "org.opencontainers.image.revision" in publish_run
    assert "GITHUB_OUTPUT" in publish_run
    assert "digest=" in publish_run
    assert "sha256:" in publish_run

    build_step = next(
        step for step in steps if "docker build" in str(step.get("run", ""))
    )
    build_run = str(build_step.get("run", ""))
    assert "org.opencontainers.image.revision=${IMAGE_REVISION}" in build_run
    assert "org.opencontainers.image.source=${IMAGE_SOURCE}" in build_run
    assert "org.opencontainers.image.version=${IMAGE_VERSION}" in build_run

    for step in steps[login_index:]:
        if "if" in step:
            assert "inputs.publish" in str(step["if"])


def test_reusable_workflow_uses_builtin_short_lived_token_and_no_persisted_secrets():
    data = _load(REUSABLE_WORKFLOW)
    text = _text(REUSABLE_WORKFLOW)
    assert re.search(r"\bsecrets\s*[.:]", text) is None
    assert "secrets: inherit" not in text.lower()
    assert "personal" not in text.lower()
    assert re.search(r"\bPAT\b", text) is None

    steps = _job_steps(data)
    login = next(
        step
        for step in steps
        if str(step.get("uses", "")).startswith("docker/login-action@")
    )
    assert login["with"] == {
        "registry": "ghcr.io",
        "username": "${{ github.actor }}",
        "password": "${{ github.token }}",
    }

    publish = next(step for step in steps if step.get("id") == "publish")
    assert "uses" not in publish
    publish_dump = yaml.safe_dump(publish)
    assert "build-args" not in publish_dump
    assert "secrets" not in publish_dump.lower()
    assert "docker/build-push-action" not in text

    for forbidden in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "AFK_GATEWAY_TOKEN",
        "AFK_GATEWAY_BASE_URL",
        "AFK_AWX_TOKEN",
        "AFK_EXPLANATION_API_KEY",
    ):
        assert forbidden not in text


def test_reusable_workflow_has_no_hardcoded_release_or_pr_tags():
    data = _load(REUSABLE_WORKFLOW)
    text = _text(REUSABLE_WORKFLOW)
    lowered = text.lower()
    assert "latest" not in lowered
    assert "semver" not in lowered
    assert "pull_request" not in lowered
    assert "afk-investigator:pr" not in lowered
    assert "afk-investigator:main" not in lowered
    assert re.search(r":[0-9]+\.[0-9]+\.[0-9]+", lowered) is None

    run = _run_text(data)
    tags: List[str] = []
    for match in re.finditer(r"docker build\b([^\n]*)", run):
        command = match.group(1)
        for tag_match in re.finditer(r"(?:--tag|-t)\s+(\S+)", command):
            tags.append(tag_match.group(1).strip("'\""))
    assert tags == ["afk-investigator:ci"]


def test_main_container_workflow_triggers_on_push_to_main_only():
    data = _load(MAIN_WORKFLOW)
    triggers = _triggers(data)
    assert isinstance(triggers, dict)
    assert set(triggers) == {"push"}
    push = triggers["push"]
    assert push["branches"] == ["main"]
    assert "tags" not in push
    for forbidden in (
        "pull_request",
        "pull_request_target",
        "release",
        "workflow_dispatch",
        "schedule",
    ):
        assert forbidden not in triggers


def test_main_container_workflow_has_least_privilege_builtin_token_permissions():
    data = _load(MAIN_WORKFLOW)
    assert data.get("permissions") == {"contents": "read", "packages": "write"}
    for job in data["jobs"].values():
        assert "permissions" not in job

    text = _text(MAIN_WORKFLOW)
    assert re.search(r"\bsecrets\s*[.:]", text) is None
    assert "secrets: inherit" not in text.lower()
    assert "personal" not in text.lower()
    assert re.search(r"\bPAT\b", text) is None
    for forbidden in (
        "id-token",
        "actions: write",
        "contents: write",
        "attestations: write",
        "security-events: write",
    ):
        assert forbidden not in text.lower()


def test_main_container_workflow_publishes_full_sha_tag_via_reusable_workflow():
    data = _load(MAIN_WORKFLOW)
    jobs = data["jobs"]
    assert len(jobs) == 1
    job = next(iter(jobs.values()))
    assert job.get("uses") == "./.github/workflows/container-build-test.yml"
    assert "steps" not in job
    assert "run" not in job
    assert "secrets" not in job

    with_ = job.get("with", {})
    assert with_.get("publish") is True
    assert with_.get("ref") == "${{ github.sha }}"
    assert with_.get("revision") == "${{ github.sha }}"
    assert with_.get("tags") == (
        "ghcr.io/${{ github.repository }}:${{ github.sha }}"
    )

    tags = str(with_.get("tags"))
    assert "latest" not in tags.lower()
    assert "@" not in tags
    assert "github.sha[" not in tags
    assert "substr" not in tags.lower()
    assert "short" not in tags.lower()
    assert re.search(r":[0-9a-f]{7,39}\b", tags) is None


def test_main_container_workflow_never_publishes_latest_semver_or_pr_tags():
    data = _load(MAIN_WORKFLOW)
    text = _text(MAIN_WORKFLOW)
    lowered = text.lower()
    assert "latest" not in lowered
    assert "semver" not in lowered
    assert "pull_request" not in lowered
    assert "pr-" not in lowered
    assert "afk-investigator:main" not in lowered
    assert ":main" not in lowered
    assert re.search(r":[0-9]+\.[0-9]+\.[0-9]+", lowered) is None
    assert "docker push" not in lowered
    assert "docker login" not in lowered
    assert "docker/login-action" not in lowered
    assert "docker/build-push-action" not in lowered
    assert "ghcr.io/${{ github.repository }}:${{ github.sha }}" in text

    with_ = next(iter(data["jobs"].values())).get("with", {})
    assert with_.get("ref") == "${{ github.sha }}"
    assert with_.get("revision") == "${{ github.sha }}"
    assert with_.get("publish") is True


def test_main_container_workflow_serializes_retries_per_commit_without_cancelling():
    data = _load(MAIN_WORKFLOW)
    concurrency = data.get("concurrency")
    assert isinstance(concurrency, dict)
    group = str(concurrency.get("group", ""))
    assert "${{ github.sha }}" in group
    assert "github.repository" in group or "github.ref" in group
    assert concurrency.get("cancel-in-progress") is False
    assert "cancel-in-progress" in concurrency


def test_external_actions_are_pinned_to_full_commit_shas():
    sha_pin = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    for path in (REUSABLE_WORKFLOW, RELEASE_WORKFLOW):
        data = _load(path)
        external_uses = [
            str(step["uses"])
            for step in _job_steps(data)
            if str(step.get("uses", "")).startswith(("actions/", "docker/"))
        ]
        assert external_uses, path.name
        for uses in external_uses:
            assert sha_pin.match(uses), (path.name, uses)
