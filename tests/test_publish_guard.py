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


def _absent(tag: str) -> Dict[str, object]:
    return {
        "stderr": f"ERROR: {tag}: not found",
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
        "if [[ \"$*\" == *\"imagetools inspect\"* ]]; then\n"
        "  for arg in \"$@\"; do\n"
        "    case \"$arg\" in\n"
        "      --platform|--platform=*)\n"
        "        printf 'unknown flag: --platform\\n' >&2\n"
        "        exit 125\n"
        "        ;;\n"
        "    esac\n"
        "  done\n"
        "fi\n"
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
    result, docker_log, output_file = _run_guard(tmp_path, [tag], {tag: _absent(tag)})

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


def test_publish_guard_inspects_absent_tag_with_installed_buildx(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, docker_log, output_file = _run_guard(
        tmp_path, [tag], {tag: _absent(tag)}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""
    calls = docker_log.read_text(encoding="utf-8")
    assert "imagetools inspect" in calls
    assert "--platform" not in calls


def test_publish_guard_skips_same_revision_tag_with_installed_buildx(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, docker_log, output_file = _run_guard(
        tmp_path, [tag], {tag: _existing(REVISION)}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "false"
    assert outputs["push_tags"] == ""
    assert outputs["skip_tags"] == tag
    assert "--platform" not in docker_log.read_text(encoding="utf-8")


def test_publish_guard_inspect_invocation_omits_unsupported_platform_flag(tmp_path):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, docker_log, _ = _run_guard(tmp_path, [tag], {tag: _absent(tag)})

    assert result.returncode == 0, result.stderr
    calls = docker_log.read_text(encoding="utf-8")
    assert "buildx imagetools inspect" in calls
    assert "--format {{json .Image}}" in calls
    assert "--platform" not in calls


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
            new_tag: _absent(new_tag),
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
            new_tag: _absent(new_tag),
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
    "tag, stderr",
    [
        (
            "ghcr.io/example/token-service:abc",
            "ERROR: ghcr.io/example/token-service:abc: not found",
        ),
        (
            "ghcr.io/example/app:401",
            "ERROR: ghcr.io/example/app:401: manifest unknown",
        ),
        (
            "ghcr.io/example/app:403",
            "ERROR: ghcr.io/example/app:403: not found",
        ),
        (
            "ghcr.io/example/credential-helper:def",
            "ERROR: ghcr.io/example/credential-helper:def: no such manifest",
        ),
        (
            "ghcr.io/example/401-service:abc",
            "ERROR: ghcr.io/example/401-service:abc: not found",
        ),
        ("401.example/app:abc", "ERROR: 401.example/app:abc: not found"),
        (
            "unauthorized.example/app:abc",
            "ERROR: unauthorized.example/app:abc: manifest unknown",
        ),
        (
            "auth-service:latest",
            "ERROR: auth-service:latest manifest unknown",
        ),
        ("auth-service:latest", "ERROR: auth-service:latest: not found"),
        (
            "ghcr.io/example/auth-service:latest",
            "ERROR: ghcr.io/example/auth-service:latest manifest unknown",
        ),
        (
            "ghcr.io/example/auth-service:latest",
            "ERROR: ghcr.io/example/auth-service:latest: not found",
        ),
        (
            "authentication-service:latest",
            "ERROR: authentication-service:latest manifest unknown",
        ),
        (
            "ghcr.io/example/authentication-service:latest",
            "ERROR: ghcr.io/example/authentication-service:latest: not found",
        ),
        (
            "auth-failed:latest",
            "ERROR: auth-failed:latest: not found",
        ),
        (
            "localhost:5000/app:tag",
            "ERROR: localhost:5000/app:tag: not found",
        ),
        (
            "registry.example:5000/team/app:1.0",
            "ERROR: registry.example:5000/team/app:1.0: not found",
        ),
        (
            "unauthorized:latest",
            "ERROR: unauthorized:latest: not found",
        ),
        (
            "denied:latest",
            "ERROR: denied:latest: not found",
        ),
        (
            "unauthorized:latest",
            "ERROR: unauthorized:latest: manifest unknown",
        ),
        (
            "denied:latest",
            "ERROR: denied:latest: no such manifest",
        ),
    ],
)
def test_publish_guard_publishes_absent_errors_with_auth_like_image_refs(
    tmp_path, tag, stderr
):
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""


@pytest.mark.parametrize("message", ["manifest unknown", "no such manifest"])
def test_publish_guard_publishes_explicit_absent_manifest_errors(tmp_path, message):
    tag = f"ghcr.io/example/app:{REVISION}"
    stderr = f"ERROR: {tag}: {message}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag
    assert outputs["skip_tags"] == ""


@pytest.mark.parametrize(
    "tag, stderr",
    [
        (
            f"ghcr.io/example/app:{REVISION}",
            "ERROR: manifest unknown",
        ),
        (
            f"ghcr.io/example/app:{REVISION}",
            "ERROR: no such manifest",
        ),
        (
            f"ghcr.io/example/app:{REVISION}",
            "ERROR: manifest unknown\nERROR: no such manifest",
        ),
        (
            "ghcr.io/example/app:missing",
            "ERROR: ghcr.io/example/app:missing: not found",
        ),
        (
            "localhost:5000/app:tag",
            "ERROR: localhost:5000/app:tag: manifest unknown",
        ),
        (
            "registry.example:5000/team/app:1.0",
            "ERROR: registry.example:5000/team/app:1.0: manifest unknown",
        ),
        (
            "localhost:5000/app:tag",
            "ERROR: localhost:5000/app:tag: no such manifest",
        ),
        (
            "registry.example:5000/team/app:1.0",
            "ERROR: registry.example:5000/team/app:1.0: not found",
        ),
    ],
)
def test_publish_guard_publishes_strict_absence_only_errors(tmp_path, tag, stderr):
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


@pytest.mark.parametrize(
    "tag, stderr",
    [
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/other/repo:tag: not found",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/other/repo:tag: manifest unknown",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/example/app:other: not found",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/example/app:other: manifest unknown",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/example/app:other: no such manifest",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: registry.example:5000/team/app:tag: not found",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/example/app:tag-extra: not found",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: ghcr.io/example/app:tag-extra: manifest unknown",
        ),
        (
            "ghcr.io/example/app:tag",
            "ERROR: app:tag: not found",
        ),
        (
            "localhost:5000/app:tag",
            "ERROR: localhost:5000/other:tag: not found",
        ),
        (
            "app:tag",
            "ERROR: ghcr.io/example/app:tag: not found",
        ),
    ],
)
def test_publish_guard_fails_closed_on_mismatched_absence_reference(
    tmp_path, tag, stderr
):
    result, docker_log, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode != 0
    assert "failed to inspect existing tag" in result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs.get("should_publish") != "true"
    assert tag not in outputs.get("push_tags", "")
    assert "imagetools inspect" in docker_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "stderr",
    [
        "ERROR: failed to resolve reference: 429 Too Many Requests",
        "ERROR: toomanyrequests: You have reached your pull rate limit.",
        "ERROR: failed to resolve reference: rate limit exceeded",
        "ERROR: failed to resolve reference: 500 Internal Server Error",
        "ERROR: failed to resolve reference: 502 Bad Gateway",
        "ERROR: failed to resolve reference: 504 Gateway Timeout",
        "ERROR: failed to resolve reference: tls: failed to verify certificate: x509: certificate signed by unknown authority",
        "ERROR: failed to resolve reference: x509: certificate has expired or is not yet valid",
        "ERROR: failed to resolve reference: tls handshake failed",
        "ERROR: failed to resolve reference: dial tcp 127.0.0.1:443: connect: connection refused",
        "ERROR: failed to resolve reference: dial tcp: lookup ghcr.io on 127.0.0.53:53: no such host",
        "ERROR: failed to resolve reference: context deadline exceeded",
        "ERROR: failed to resolve reference: dial tcp 10.0.0.1:443: i/o timeout",
        "ERROR: failed to resolve reference: unexpected EOF",
        'ERROR: error getting credentials - err: exec: "docker-credential-ghcr": executable file not found in $PATH',
        'ERROR: failed to execute credential helper "docker-credential-pass": executable file not found in $PATH',
        'ERROR: exec: "docker-credential-ghcr": executable file not found in $PATH',
        "",
        "   \n\t  ",
    ],
)
def test_publish_guard_fails_closed_on_status_transport_and_credential_helper_errors(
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
        "error: manifest unknown",
        "Error: no such manifest",
        f"error: ghcr.io/example/app:{REVISION}: not found",
        f"Error: ghcr.io/example/app:{REVISION}: manifest unknown",
    ],
)
def test_publish_guard_normalizes_error_prefix(tmp_path, stderr):
    tag = f"ghcr.io/example/app:{REVISION}"
    result, _, output_file = _run_guard(
        tmp_path, [tag], {tag: {"stderr": stderr, "exit": 1}}
    )

    assert result.returncode == 0, result.stderr
    outputs = _parse_outputs(output_file)
    assert outputs["should_publish"] == "true"
    assert outputs["push_tags"] == tag


@pytest.mark.parametrize(
    "stderr",
    [
        "error: unauthorized: manifest unknown",
        "Error: permission denied: not found",
        "error: 429 Too Many Requests: manifest unknown",
        "Error: context deadline exceeded: not found",
        "error: failed to get credentials: manifest unknown",
    ],
)
def test_publish_guard_normalizes_error_prefix_but_fails_closed_on_failure_markers(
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
    "stderr_template",
    [
        "ERROR: {tag}: not found\nERROR: unauthorized",
        "ERROR: {tag}: manifest unknown\nERROR: 503 Service Unavailable",
        "ERROR: 503 Service Unavailable\nERROR: {tag}: not found",
        "ERROR: manifest unknown\nERROR: toomanyrequests",
        "ERROR: {tag}: no such manifest\nERROR: unexpected EOF",
        'ERROR: {tag}: not found\nError: failed to execute credential helper "docker-credential-ghcr"',
        "ERROR: {tag}: not found\nerror: permission denied",
    ],
)
def test_publish_guard_fails_closed_on_multiline_mixed_stderr(
    tmp_path, stderr_template
):
    tag = f"ghcr.io/example/app:{REVISION}"
    stderr = stderr_template.format(tag=tag)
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
