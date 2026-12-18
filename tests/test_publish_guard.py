from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = ROOT / "scripts" / "container-publish-guard.sh"

REVISION = "a" * 40
OTHER_REVISION = "b" * 40


def _existing(revision: str | None = REVISION, labels: dict | None = None) -> Dict[str, object]:
    if labels is None:
        labels = {}
        if revision is not None:
            labels = {"org.opencontainers.image.revision": revision}
    image = {"config": {"Labels": labels}}
    return {"stdout": json.dumps(image), "exit": 0}


def _absent() -> Dict[str, object]:
    return {
        "stderr": "ERROR: ghcr.io/example/app:missing: not found",
        "exit": 1,
    }


def _install_fake_docker(
    tmp_path: Path, responses: Dict[str, Dict[str, object]]
) -> Tuple[Path, Path, Dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker.log"
    output_file = tmp_path / "github-output"

    cases: List[str] = []
    for tag, response in responses.items():
        lines = [f"  {shlex.quote(tag)})"]
        if response.get("stdout"):
            lines.append(
                f"    printf '%s' {shlex.quote(str(response['stdout']))}"
            )
        if response.get("stderr"):
            lines.append(
                f"    printf '%s\\n' {shlex.quote(str(response['stderr']))} >&2"
            )
        lines.append(f"    exit {int(response.get('exit', 0))}")
        lines.append("    ;;")
        cases.append("\n".join(lines))

    script = (
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
        'ref="${@: -1}"\n'
        'case "$ref" in\n'
        + "\n".join(cases)
        + "\n"
        "  *) printf 'unexpected docker call: %s\\n' \"$*\" >&2; exit 97 ;;\n"
        "esac\n"
    )
    docker = bin_dir / "docker"
    docker.write_text(script, encoding="utf-8")
    docker.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["DOCKER_LOG"] = str(docker_log)
    env["GITHUB_OUTPUT"] = str(output_file)
    return docker_log, output_file, env


def _parse_outputs(path: Path) -> Dict[str, str]:
    if not path.exists():
        return {}
    lines = path.read_text(encoding="utf-8").splitlines()
    outputs: Dict[str, str] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        if "<<" in line:
            key, delimiter = line.split("<<", 1)
            index += 1
            values: List[str] = []
            while index < len(lines) and lines[index] != delimiter:
                values.append(lines[index])
                index += 1
            outputs[key] = "\n".join(values)
        elif "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
        index += 1
    return outputs


def _run_guard(
    tmp_path: Path,
    tags: List[str],
    responses: Dict[str, Dict[str, object]],
    revision: str = REVISION,
) -> Tuple[subprocess.CompletedProcess[str], Path, Path]:
    docker_log, output_file, env = _install_fake_docker(tmp_path, responses)
    result = subprocess.run(
        ["bash", str(GUARD_SCRIPT), "--revision", revision, *tags],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return result, docker_log, output_file


def test_publish_guard_publishes_absent_tag(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, docker_log, output_file = _run_guard(tmp_path, [tag], {tag: _absent()})

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""
    calls = docker_log.read_text(encoding="utf-8")
    assert "imagetools inspect" in calls
    assert tag in calls


def test_publish_guard_skips_tag_already_at_same_revision(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(tmp_path, [tag], {tag: _existing(REVISION)})

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "false"
    assert outputs["push_tags"] == ""
    assert outputs["skip_tags"] == tag
    assert "skipping" in result.stdout.lower()


def test_publish_guard_refuses_tag_from_different_revision(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: _existing(OTHER_REVISION)}
    )

    assert result.returncode != 0
    assert "refusing to overwrite" in result.stderr.lower()
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")


def test_publish_guard_publishes_nothing_when_any_tag_conflicts(tmp_path):
    new_tag = f"ghcr.io/example/app:new-{REVISION}"
    conflict_tag = f"ghcr.io/example/app:existing-{REVISION}"
    result, docker_log, output_file = _run_guard(
        tmp_path,
        [new_tag, conflict_tag],
        {
            new_tag: _absent(),
            conflict_tag: _existing(OTHER_REVISION),
        },
    )

    assert result.returncode != 0
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert outputs.get("push_tags", "") == ""
    assert new_tag not in outputs.get("push_tags", "")
    assert conflict_tag not in outputs.get("push_tags", "")
    calls = docker_log.read_text(encoding="utf-8")
    assert new_tag in calls
    assert conflict_tag in calls


def test_publish_guard_publishes_only_absent_tags_in_mixed_batch(tmp_path):
    new_tag = f"ghcr.io/example/app:new-{REVISION}"
    existing_tag = f"ghcr.io/example/app:existing-{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path,
        [new_tag, existing_tag],
        {
            new_tag: _absent(),
            existing_tag: _existing(REVISION),
        },
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == new_tag
    assert outputs["skip_tags"] == existing_tag


def test_publish_guard_refuses_existing_tag_without_revision_label(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: _existing(labels={})}
    )

    assert result.returncode != 0
    assert "revision" in result.stderr.lower()
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"


def test_publish_guard_fails_closed_on_unexpected_inspect_error(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path,
        [tag],
        {
            tag: {
                "stderr": "ERROR: failed to resolve reference: 503 Service Unavailable",
                "exit": 1,
            }
        },
    )

    assert result.returncode != 0
    assert "503" in result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: failed to resolve reference: 403 Forbidden",
        "ERROR: failed to resolve reference: denied",
        "ERROR: failed to resolve reference: unauthorized",
        "ERROR: failed to resolve reference: authentication required",
        "ERROR: failed to resolve reference: dial tcp 10.0.0.1:443: i/o timeout",
        "ERROR: upstream returned 404 page not found",
        "ERROR: failed to resolve reference: HTTP 404 Not Found",
    ],
)
def test_publish_guard_fails_closed_on_non_absence_inspect_errors(tmp_path, stderr):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, docker_log, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode != 0
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")
    assert "imagetools inspect" in docker_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: unauthorized: manifest unknown",
        "ERROR: denied: not found",
        "ERROR: forbidden: no such manifest",
        "ERROR: authentication required: manifest unknown",
        "ERROR: permission denied: not found",
        "ERROR: token expired: not found",
        "ERROR: token has expired: not found",
        "ERROR: failed to authenticate: manifest unknown",
        "ERROR: authorization failed: not found",
        "ERROR: failed to resolve reference: 403 Forbidden: manifest unknown",
        "ERROR: failed to resolve reference: 401 Unauthorized: not found",
        "ERROR: failed to authenticate. manifest unknown",
        "ERROR: token has expired. manifest unknown",
        "ERROR: unauthorized. no such manifest",
        "ERROR: auth failed: not found",
        "ERROR: AUTH FAILED: not found",
        "ERROR: auth failure: not found",
        "ERROR: auth error: not found",
        "ERROR: auth failed: manifest unknown",
        "ERROR: authentication failed: not found",
        "ERROR: authentication failure: not found",
        "ERROR: authentication error: not found",
        "ERROR: authorization failure: not found",
        "ERROR: wrong credentials: not found",
        "ERROR: wrong credential: not found",
        "ERROR: wrong credentials: manifest unknown",
        "ERROR: bad credentials: not found",
        "ERROR: invalid credentials: not found",
        "ERROR: invalid credential: not found",
        "ERROR: credential failure: not found",
        "ERROR: credential error: not found",
        "ERROR: credential invalid: not found",
        "ERROR: credential expired: not found",
        "ERROR: credentials expired: not found",
    ],
)
def test_publish_guard_fails_closed_on_mixed_auth_and_absence_errors(tmp_path, stderr):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode != 0
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR:unauthorized: not found",
        "ERROR:403: not found",
        "ERROR:denied: manifest unknown",
        "ERROR:failed: not found",
        "ERROR: failed to resolve reference: not found",
    ],
)
def test_publish_guard_fails_closed_on_unlabeled_or_generic_not_found_errors(
    tmp_path, stderr
):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode != 0
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: failed.to manifest unknown",
        "ERROR: tls.error: manifest unknown",
        "ERROR: error.invalid: manifest unknown",
    ],
)
def test_publish_guard_fails_closed_on_dotted_token_pseudo_image_refs(
    tmp_path, stderr
):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, docker_log, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode != 0
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")
    assert "imagetools inspect" in docker_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: ghcr.io/example/token-service:abc: not found",
        "ERROR: ghcr.io/example/app:401: manifest unknown",
        "ERROR: ghcr.io/example/app:403: not found",
        "ERROR: ghcr.io/example/credential-helper:def: no such manifest",
        "ERROR: ghcr.io/example/401-service:abc: not found",
        "ERROR: 401.example/app:abc: not found",
        "ERROR: unauthorized.example/app:abc: manifest unknown",
        "ERROR: auth-service:latest manifest unknown",
        "ERROR: auth-service:latest: not found",
        "ERROR: ghcr.io/example/auth-service:latest manifest unknown",
        "ERROR: ghcr.io/example/auth-service:latest: not found",
        "ERROR: authentication-service:latest manifest unknown",
        "ERROR: ghcr.io/example/authentication-service:latest: not found",
        "ERROR: auth-failed:latest: not found",
        "ERROR: localhost:5000/app:tag: not found",
        "ERROR: registry.example:5000/team/app:1.0: not found",
    ],
)
def test_publish_guard_publishes_absent_errors_with_auth_like_image_refs(
    tmp_path, stderr
):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: ghcr.io/example/app:missing: manifest unknown",
        "ERROR: ghcr.io/example/app:missing: no such manifest",
    ],
)
def test_publish_guard_publishes_explicit_absent_manifest_errors(tmp_path, stderr):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: manifest unknown",
        "ERROR: no such manifest",
        "ERROR: manifest unknown\nERROR: no such manifest",
        "ERROR: ghcr.io/example/app:missing: not found",
        "ERROR: localhost:5000/app:tag: manifest unknown",
        "ERROR: registry.example:5000/team/app:1.0: manifest unknown",
        "ERROR: localhost:5000/app:tag: no such manifest",
        "ERROR: registry.example:5000/team/app:1.0: not found",
    ],
)
def test_publish_guard_publishes_strict_absence_only_errors(tmp_path, stderr):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: 503 Service Unavailable: manifest unknown",
        "ERROR: manifest unknown\nERROR: 503 Service Unavailable",
        "ERROR: 404 Not Found\nERROR: manifest unknown",
        "ERROR: ghcr.io/example/app:tag: not found\nERROR: 503 Service Unavailable",
        "ERROR: failed to get credentials: manifest unknown",
    ],
)
def test_publish_guard_fails_closed_on_mixed_transient_or_credential_and_absence_errors(
    tmp_path, stderr
):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode != 0
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")


def test_publish_guard_script_is_executable_valid_bash_and_checks_oci_revision():
    assert os.access(GUARD_SCRIPT, os.X_OK)
    syntax = subprocess.run(
        ["bash", "-n", str(GUARD_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr
    text = GUARD_SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert "org.opencontainers.image.revision" in text
    assert "imagetools inspect" in text
