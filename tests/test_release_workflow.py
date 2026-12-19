from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
VALIDATE_SCRIPT = ROOT / "scripts" / "validate_release_tag.py"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release-container.yml"
PR_WORKFLOW = ROOT / ".github" / "workflows" / "pr-container.yml"
MAIN_WORKFLOW = ROOT / ".github" / "workflows" / "main-container.yml"
REUSABLE_WORKFLOW = ROOT / ".github" / "workflows" / "container-build-test.yml"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _make_repo_with_main(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    init = subprocess.run(
        ["git", "init", "-q", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert init.returncode == 0, init.stderr
    _git(repo, "config", "user.name", "Release Test")
    _git(repo, "config", "user.email", "release-test@example.invalid")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")

    def commit(message: str) -> str:
        history = repo / "history.txt"
        with history.open("a", encoding="utf-8") as handle:
            handle.write(message + "\n")
        _git(repo, "add", "history.txt")
        _git(repo, "commit", "-q", "-m", message)
        return _git(repo, "rev-parse", "HEAD")

    ancestor_sha = commit("base")
    main_sha = commit("main tip")
    _git(repo, "update-ref", "refs/remotes/origin/main", main_sha)
    return repo, ancestor_sha, main_sha


def _run_validate_cli(
    repo: Path,
    tag: str,
    sha: str,
    main_ref: str = "origin/main",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("GITHUB_REF_NAME", None)
    env.pop("GITHUB_SHA", None)
    return subprocess.run(
        [
            sys.executable,
            str(VALIDATE_SCRIPT),
            "--repo",
            str(repo),
            "--tag",
            tag,
            "--sha",
            sha,
            "--main-ref",
            main_ref,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _load_validation_module() -> ModuleType:
    assert VALIDATE_SCRIPT.is_file()
    spec = importlib.util.spec_from_file_location(
        "validate_release_tag", VALIDATE_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("tag", ["v0.0.0", "v1.2.3", "v10.20.30"])
def test_stable_semver_tags_are_accepted(tag):
    module = _load_validation_module()
    module.validate_tag(tag)


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "v",
        "v1.2",
        "v1.2.3.4",
        "1.2.3",
        "v01.2.3",
        "v1.02.3",
        "v1.2.03",
        "v1.2.x",
        "v1.2.3-rc.1",
        "v1.2.3-beta",
        "v1.2.3+build",
        "V1.2.3",
        "v1.2.3 ",
    ],
)
def test_malformed_and_pre_release_semver_tags_are_rejected(tag):
    module = _load_validation_module()
    with pytest.raises(ValueError) as exc_info:
        module.validate_tag(tag)
    message = str(exc_info.value)
    assert "stable" in message.lower()
    assert "vMAJOR.MINOR.PATCH" in message


def test_release_tag_on_main_ancestor_and_tip_passes(tmp_path):
    repo, ancestor_sha, main_sha = _make_repo_with_main(tmp_path)
    for sha in (ancestor_sha, main_sha):
        result = _run_validate_cli(repo, "v1.2.3", sha)
        output = result.stdout + result.stderr
        assert result.returncode == 0, output
        assert "v1.2.3" in result.stdout
        assert "reachable from origin/main" in result.stdout


def test_release_tag_on_unmerged_branch_commit_fails(tmp_path):
    repo, _, main_sha = _make_repo_with_main(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature", main_sha)
    (repo / "feature.txt").write_text("not merged\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-q", "-m", "unmerged feature commit")
    feature_sha = _git(repo, "rev-parse", "HEAD")

    result = _run_validate_cli(repo, "v1.2.3", feature_sha)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "not reachable from origin/main" in output
    assert feature_sha in output
    assert "v1.2.3" in output


def test_release_tag_on_unreachable_commit_fails(tmp_path):
    repo, _, _ = _make_repo_with_main(tmp_path)
    missing_sha = "f" * 40

    result = _run_validate_cli(repo, "v1.2.3", missing_sha)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "not a valid commit" in output
    assert "unreachable" in output.lower()
    assert missing_sha in output


def test_release_cli_rejects_malformed_tag_before_git_checks(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            str(VALIDATE_SCRIPT),
            "--tag",
            "v1.2.3-rc.1",
            "--sha",
            "a" * 40,
            "--main-ref",
            "origin/main",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Malformed release tag" in output
    assert "vMAJOR.MINOR.PATCH" in output
    assert "not a valid commit" not in output.lower()


def _load_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _triggers(data: dict) -> dict:
    if "on" in data:
        return data["on"]
    return data.get(True)


def _needs(job: dict) -> list:
    needs = job.get("needs", [])
    if isinstance(needs, str):
        return [needs]
    return list(needs)


def _run_text(job: dict) -> str:
    return "\n".join(
        str(step.get("run", ""))
        for step in job.get("steps", [])
        if "run" in step
    )


def _install_fake_promote_docker(tmp_path: Path) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()
    calls_path = tmp_path / "docker-calls.txt"
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "${FAKE_DOCKER_CALLS:?}"
registry="${FAKE_REGISTRY_DIR:?}"
if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "inspect" ]]; then
  shift 3
  format=""
  ref=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --format) format="$2"; shift 2 ;;
      --format=*) format="${1#*=}"; shift ;;
      *) ref="$1"; shift ;;
    esac
  done
  if [[ "$ref" == *":latest" ]]; then
    if [[ ! -f "$registry/latest" ]]; then
      echo "ERROR: ${ref}: not found" >&2
      exit 1
    fi
    if [[ "$format" == *"json .Image"* ]]; then
      cat "$registry/latest.image.json"
    else
      cat "$registry/latest"
    fi
  else
    if [[ "$format" == *"json .Image"* ]]; then
      cat "$registry/versioned.image.json"
    else
      cat "$registry/versioned"
    fi
  fi
  exit 0
fi
if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "create" ]]; then
  prefer_index=true
  source=""
  shift 3
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -t|--tag) shift 2 ;;
      --prefer-index=true) prefer_index=true; shift ;;
      --prefer-index=false) prefer_index=false; shift ;;
      *) source="$1"; shift ;;
    esac
  done
  source="${source#*@}"
  if [[ "$prefer_index" == "true" ]]; then
    printf '%s' "${FAKE_WRAPPED_DIGEST:?}" > "$registry/latest"
  else
    printf '%s' "$source" > "$registry/latest"
  fi
  if [[ -f "$registry/versioned.image.json" ]]; then
    cp "$registry/versioned.image.json" "$registry/latest.image.json"
  fi
  exit 0
fi
echo "unexpected docker invocation: $*" >&2
exit 1
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    return bin_dir, registry_dir, calls_path


def _write_image_version(registry_dir: Path, name: str, version: str | None) -> None:
    labels = {}
    if version is not None:
        labels["org.opencontainers.image.version"] = version
    payload = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": labels},
    }
    (registry_dir / f"{name}.image.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def _run_promote_shell(
    tmp_path: Path,
    *,
    version_tag: str,
    latest_digest: str | None = None,
    latest_version: str | None = None,
    source_digest: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    data = _load_yaml(RELEASE_WORKFLOW)
    run = _run_text(data["jobs"]["promote-latest"])
    source_digest = source_digest or "sha256:" + "a" * 64
    bin_dir, registry_dir, calls_path = _install_fake_promote_docker(tmp_path)
    (registry_dir / "versioned").write_text(source_digest, encoding="utf-8")
    _write_image_version(registry_dir, "versioned", version_tag)
    if latest_digest is not None:
        (registry_dir / "latest").write_text(latest_digest, encoding="utf-8")
        _write_image_version(registry_dir, "latest", latest_version)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "SOURCE_DIGEST": source_digest,
            "VERSION_TAG": version_tag,
            "IMAGE_REPOSITORY": "ghcr.io/example/app",
            "FAKE_REGISTRY_DIR": str(registry_dir),
            "FAKE_DOCKER_CALLS": str(calls_path),
            "FAKE_WRAPPED_DIGEST": "sha256:" + "b" * 64,
        }
    )
    result = subprocess.run(
        ["bash", "-c", run],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return result, registry_dir, calls_path


def _create_calls(calls_path: Path) -> list[str]:
    return [
        line
        for line in calls_path.read_text(encoding="utf-8").splitlines()
        if "imagetools create" in line
    ]


def test_release_workflow_triggers_on_all_tag_pushes_only():
    data = _load_yaml(RELEASE_WORKFLOW)
    triggers = _triggers(data)
    assert set(triggers) == {"push"}
    push = triggers["push"]
    assert isinstance(push, dict)
    assert push.get("tags") == ["**"]
    assert "branches" not in push
    for forbidden in (
        "pull_request",
        "pull_request_target",
        "release",
        "workflow_dispatch",
        "schedule",
    ):
        assert forbidden not in triggers

    concurrency = data.get("concurrency")
    assert isinstance(concurrency, dict)
    assert "github.repository" in str(concurrency.get("group", ""))
    assert "github.ref_name" in str(concurrency.get("group", ""))
    assert concurrency.get("cancel-in-progress") is False


def test_release_validate_job_checks_stable_tag_and_main_ancestry():
    data = _load_yaml(RELEASE_WORKFLOW)
    job = data["jobs"]["validate"]
    assert job.get("permissions") == {"contents": "read"}
    assert _needs(job) == []
    assert "if" not in job

    steps = job.get("steps", [])
    for step in steps:
        assert step.get("continue-on-error") is not True
        assert "if" not in step

    checkouts = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkouts) == 1
    with_ = checkouts[0].get("with", {})
    assert with_.get("fetch-depth") == 0
    assert with_.get("persist-credentials") is False

    run = _run_text(job)
    assert "git fetch" in run
    assert "origin" in run
    assert "main" in run
    assert "scripts/validate_release_tag.py" in run
    assert "git show origin/main:scripts/validate_release_tag.py" in run
    assert "python3 scripts/validate_release_tag.py" not in run
    assert "set -euo pipefail" in run
    assert "--main-ref origin/main" in run
    assert "|| true" not in run
    job_text = yaml.safe_dump(job)
    assert "${{ github.ref_name }}" in job_text
    assert "${{ github.sha }}" in job_text


def test_release_validate_job_runs_validator_from_trusted_origin_main():
    data = _load_yaml(RELEASE_WORKFLOW)
    run = _run_text(data["jobs"]["validate"])

    extraction = re.search(
        r"git show origin/main:scripts/validate_release_tag\.py\s*>"
        r"\s*(\S+)",
        run,
    )
    assert extraction is not None
    trusted_path = extraction.group(1).strip("\"'")
    assert trusted_path
    assert re.search(
        r"if\s+\[\[\s*!\s+-s\s+[\"']?"
        + re.escape(trusted_path)
        + r"[\"']?\s*\]\]",
        run,
    )
    assert "trusted release validator is missing or empty" in run

    python_invocation = re.search(
        r"python3\s+[\"']?" + re.escape(trusted_path) + r"[\"']?(?:\s|$)",
        run,
    )
    assert python_invocation is not None
    assert "python3 scripts/validate_release_tag.py" not in run
    assert "--repo ." in run
    assert '--tag "$RELEASE_TAG"' in run
    assert '--sha "$RELEASE_SHA"' in run
    assert "--main-ref origin/main" in run
    assert "set -euo pipefail" in run
    assert "|| true" not in run


def test_release_build_job_reuses_shared_workflow_for_versioned_image_only():
    data = _load_yaml(RELEASE_WORKFLOW)
    job = data["jobs"]["build-test-publish"]
    assert _needs(job) == ["validate"]
    assert job.get("uses") == "./.github/workflows/container-build-test.yml"
    assert job.get("permissions") == {
        "contents": "read",
        "packages": "write",
    }
    assert "steps" not in job
    assert "run" not in job
    assert "secrets" not in job

    with_ = job.get("with", {})
    assert with_.get("ref") == "${{ github.sha }}"
    assert with_.get("revision") == "${{ github.sha }}"
    assert with_.get("publish") is True
    assert with_.get("version") == "${{ github.ref_name }}"
    assert with_.get("tags") == (
        "ghcr.io/${{ github.repository }}:${{ github.ref_name }}"
    )
    assert "latest" not in yaml.safe_dump(job).lower()


def test_release_promote_job_moves_latest_to_exact_release_digest():
    data = _load_yaml(RELEASE_WORKFLOW)
    job = data["jobs"]["promote-latest"]
    assert _needs(job) == ["build-test-publish"]
    assert job.get("permissions") == {"packages": "write"}
    assert "if" not in job

    steps = job.get("steps", [])
    for step in steps:
        assert step.get("continue-on-error") is not True
        assert "if" not in step

    logins = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("docker/login-action@")
    ]
    assert len(logins) == 1
    assert logins[0]["with"] == {
        "registry": "ghcr.io",
        "username": "${{ github.actor }}",
        "password": "${{ github.token }}",
    }
    assert any(
        str(step.get("uses", "")).startswith("docker/setup-buildx-action@")
        for step in steps
    )

    run = _run_text(job)
    assert re.search(
        r"docker\s+buildx\s+imagetools\s+create\s+-t\s+\"?\$latest_image\"?"
        r"\s+--prefer-index=false\s+\"?\$source_image\"?",
        run,
    )
    assert "-t \"$latest_image\"" in run
    assert "--prefer-index=false" in run
    assert "imagetools create" in run
    assert "@${digest}" in run or "@$digest" in run or "@${{" in run
    assert "latest_digest" in run
    assert "versioned_digest" in run
    assert "set -euo pipefail" in run

    job_text = yaml.safe_dump(job)
    assert "needs.build-test-publish.outputs.digest" in job_text
    assert "github.token" in job_text
    assert "github.actor" in job_text
    assert "latest" in job_text.lower()


def test_release_promote_preserves_source_digest_for_single_platform_image(
    tmp_path,
):
    source_digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v1.2.3",
        source_digest=source_digest,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (registry_dir / "latest").read_text(
        encoding="utf-8"
    ) == source_digest
    assert source_digest in result.stdout

    create_calls = _create_calls(calls_path)
    assert len(create_calls) == 1
    assert "--prefer-index=false" in create_calls[0]
    assert f"@{source_digest}" in create_calls[0]


def test_release_promote_job_serializes_latest_promotion_across_release_tags():
    data = _load_yaml(RELEASE_WORKFLOW)
    job = data["jobs"]["promote-latest"]
    concurrency = job.get("concurrency")
    assert isinstance(concurrency, dict)
    group = str(concurrency.get("group", ""))
    assert "github.repository" in group
    assert "github.ref_name" not in group
    assert "github.sha" not in group
    assert concurrency.get("cancel-in-progress") is False

    workflow_concurrency = data.get("concurrency")
    assert isinstance(workflow_concurrency, dict)
    assert "github.ref_name" in str(workflow_concurrency.get("group", ""))
    assert workflow_concurrency.get("cancel-in-progress") is False


def test_release_promotion_first_release_with_absent_latest_succeeds(tmp_path):
    source_digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v0.1.0",
        source_digest=source_digest,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (registry_dir / "latest").read_text(
        encoding="utf-8"
    ) == source_digest
    assert len(_create_calls(calls_path)) == 1


def test_release_promotion_moves_latest_forward_to_newer_version(tmp_path):
    old_digest = "sha256:" + "c" * 64
    new_digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v1.10.0",
        source_digest=new_digest,
        latest_digest=old_digest,
        latest_version="v1.9.0",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (registry_dir / "latest").read_text(
        encoding="utf-8"
    ) == new_digest
    assert len(_create_calls(calls_path)) == 1


def test_release_promotion_refuses_older_version_than_existing_latest(tmp_path):
    newer_digest = "sha256:" + "c" * 64
    older_digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v1.9.0",
        source_digest=older_digest,
        latest_digest=newer_digest,
        latest_version="v2.0.0",
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "newer than" in output
    assert "v2.0.0" in output
    assert "v1.9.0" in output
    assert (registry_dir / "latest").read_text(
        encoding="utf-8"
    ) == newer_digest
    assert _create_calls(calls_path) == []


def test_release_promotion_rerun_same_digest_is_idempotent(tmp_path):
    digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v1.2.3",
        source_digest=digest,
        latest_digest=digest,
        latest_version="v1.2.3",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (registry_dir / "latest").read_text(encoding="utf-8") == digest
    assert _create_calls(calls_path) == []


def test_release_promotion_equal_version_label_is_allowed(tmp_path):
    old_digest = "sha256:" + "c" * 64
    new_digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v1.2.3",
        source_digest=new_digest,
        latest_digest=old_digest,
        latest_version="v1.2.3",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (registry_dir / "latest").read_text(
        encoding="utf-8"
    ) == new_digest
    assert len(_create_calls(calls_path)) == 1


def test_release_promotion_refuses_existing_latest_without_version_label(
    tmp_path,
):
    old_digest = "sha256:" + "c" * 64
    new_digest = "sha256:" + "a" * 64
    result, registry_dir, calls_path = _run_promote_shell(
        tmp_path,
        version_tag="v1.2.3",
        source_digest=new_digest,
        latest_digest=old_digest,
        latest_version=None,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "org.opencontainers.image.version" in output
    assert (registry_dir / "latest").read_text(
        encoding="utf-8"
    ) == old_digest
    assert _create_calls(calls_path) == []


def test_release_workflow_has_least_privilege_and_builtin_token_only():
    data = _load_yaml(RELEASE_WORKFLOW)
    assert data.get("permissions") == {"contents": "read"}
    assert data["jobs"]["validate"]["permissions"] == {"contents": "read"}
    assert data["jobs"]["build-test-publish"]["permissions"] == {
        "contents": "read",
        "packages": "write",
    }
    assert data["jobs"]["promote-latest"]["permissions"] == {
        "packages": "write"
    }

    text = _text(RELEASE_WORKFLOW)
    lowered = text.lower()
    assert re.search(r"\bsecrets\s*[.:]", text) is None
    assert "secrets: inherit" not in lowered
    assert "personal" not in lowered
    assert re.search(r"\bPAT\b", text) is None
    assert "${{ github.token }}" in text
    assert "${{ github.actor }}" in text
    for forbidden in (
        "id-token",
        "write-all",
        "contents: write",
        "actions: write",
        "attestations: write",
        "security-events: write",
        "pull_request_target",
        "GH_TOKEN",
        "OPENAI_API_KEY",
        "AFK_GATEWAY_TOKEN",
        "AFK_AWX_TOKEN",
        "AFK_EXPLANATION_API_KEY",
    ):
        assert forbidden not in lowered
    for step in data["jobs"]["promote-latest"].get("steps", []):
        assert "secrets" not in step.get("with", {})


def test_latest_appears_only_in_release_promote_job_and_never_elsewhere():
    release_text = _text(RELEASE_WORKFLOW)
    marker = "  promote-latest:"
    assert marker in release_text
    before_promote = release_text.split(marker, 1)[0]
    assert "latest" not in before_promote.lower()

    data = _load_yaml(RELEASE_WORKFLOW)
    for job_id, job in data["jobs"].items():
        if job_id == "promote-latest":
            assert "latest" in _run_text(job).lower()
        else:
            assert "latest" not in yaml.safe_dump(job).lower()

    for path in (PR_WORKFLOW, MAIN_WORKFLOW, REUSABLE_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        assert "latest" not in lowered
        assert "release-container" not in lowered
        assert re.search(r":[0-9]+\.[0-9]+\.[0-9]+", lowered) is None


def test_validate_release_tag_script_is_executable_valid_python():
    assert os.access(VALIDATE_SCRIPT, os.X_OK)
    source = VALIDATE_SCRIPT.read_text(encoding="utf-8")
    assert source.startswith("#!/usr/bin/env python3\n")
    compile(source, str(VALIDATE_SCRIPT), "exec")
