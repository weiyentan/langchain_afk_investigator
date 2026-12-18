from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from afk_investigator.api import app

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
SMOKE_SCRIPT = ROOT / "scripts" / "container-smoke.sh"
PYPROJECT = ROOT / "pyproject.toml"


def _dockerfile_instructions() -> list[str]:
    lines = []
    for raw in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    return lines


def test_module_app_serves_healthz_without_runtime_credentials(monkeypatch):
    for name in (
        "AFK_GATEWAY_BASE_URL",
        "AFK_GATEWAY_TOKEN",
        "AFK_AWX_BASE_URL",
        "AFK_AWX_TOKEN",
        "AFK_EXPLANATION_PROVIDER",
        "AFK_EXPLANATION_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENCODE_GO_BASE_URL",
        "OPENCODE_GO_API_KEY",
        "OPENROUTER_BASE_URL",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_dockerfile_builds_minimal_non_root_investigator_service():
    instructions = _dockerfile_instructions()
    text = "\n".join(instructions)

    assert any(line.startswith("FROM python:3.11-slim") for line in instructions)
    assert "EXPOSE 8000" in instructions
    assert (
        'CMD ["uvicorn", "afk_investigator.api:app", "--host", "0.0.0.0", '
        '"--port", "8000"]'
    ) in instructions
    assert "COPY pyproject.toml" in text
    assert "COPY src" in text
    assert "COPY . ." not in text
    assert re.search(r"^COPY\s+\.(?:/)?\s+", text, re.MULTILINE) is None

    user_lines = [line for line in instructions if line.startswith("USER ")]
    assert user_lines
    assert all(line.split(None, 1)[1].strip().lower() not in {"root", "0", "0:0"}
               for line in user_lines)

    lowered = text.lower()
    assert not re.search(
        r"^\s*arg\s+.*(?:token|key|secret|password|credential)", lowered, re.MULTILINE
    )
    assert not re.search(
        r"^\s*env\s+.*(?:token|api_key|secret|password|credential)", lowered,
        re.MULTILINE,
    )
    for forbidden in (
        "copy .env",
        "copy .git",
        "copy credentials",
        "copy secrets",
        "auths/",
        "docker/config.json",
    ):
        assert forbidden not in lowered


def test_dockerfile_pins_python_base_images_by_digest():
    from_lines = [
        line
        for line in _dockerfile_instructions()
        if line.upper().startswith("FROM ") and "python:3.11-slim" in line
    ]
    assert len(from_lines) == 2
    for line in from_lines:
        assert re.search(
            r"\bpython:3\.11-slim@sha256:[0-9a-f]{64}(?:\s|$)", line
        ), line


def test_pyproject_runtime_dependencies_are_exact_pinned():
    text = PYPROJECT.read_text(encoding="utf-8")
    project_section = re.search(
        r"(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)", text
    )
    assert project_section is not None
    dependencies_block = re.search(
        r"(?ms)^dependencies\s*=\s*\[(.*?)\]", project_section.group(1)
    )
    assert dependencies_block is not None
    dependencies = re.findall(r'"([^"]+)"', dependencies_block.group(1))
    assert dependencies
    for dependency in dependencies:
        assert re.match(
            r"^[A-Za-z0-9_.-]+==[0-9A-Za-z.+_-]+$", dependency
        ), dependency
        for range_operator in (">=", "<=", "~=", "<", ">", "!="):
            assert range_operator not in dependency, dependency


def test_dockerignore_excludes_credentials_worktrees_tests_and_caches():
    lines = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    patterns = set(lines)

    required = {
        ".git",
        ".status",
        ".worktrees",
        ".opencode",
        ".env",
        "*.pem",
        "*.key",
        "**/__pycache__",
        ".pytest_cache",
        ".venv",
        "tests",
        "fixtures",
        "docs",
    }
    assert required <= patterns
    assert not any(line.startswith("!") for line in lines)


def test_smoke_script_is_executable_valid_bash_and_has_cleanup_trap():
    assert os.access(SMOKE_SCRIPT, os.X_OK)
    assert SMOKE_SCRIPT.stat().st_mode & stat.S_IXUSR

    syntax = subprocess.run(
        ["bash", "-n", str(SMOKE_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    text = SMOKE_SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert re.search(r"^trap\s+\w+\s+EXIT\s*$", text, re.MULTILINE)
    assert re.search(r"docker\s+rm\s+(?:-f|--force)", text)
    assert "docker logs" in text
    assert "/healthz" in text

    docker_runs = re.search(r"docker\s+run([^\n]|\n)*", text)
    assert docker_runs
    docker_run_line = docker_runs.group(0).split("\n", 1)[0]
    assert "--env" not in docker_run_line
    assert not re.search(r"(?:^|\s)-e(?:\s|=)", docker_run_line)


def _install_fake_tools(tmp_path: Path, curl_body: str, curl_exit: int = 0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker.log"
    curl_log = tmp_path / "curl.log"

    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
        "case \"$1\" in\n"
        "  run) printf '%s\\n' fake-container-id ;;\n"
        "  logs) printf '%s\\n' 'fake container logs' ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)

    curl = bin_dir / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$CURL_LOG\"\n"
        "if [[ " + str(curl_exit) + " -ne 0 ]]; then\n"
        "  exit " + str(curl_exit) + "\n"
        "fi\n"
        "printf '%s' " + shlex.quote(curl_body) + "\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "PATH": "{}:{}".format(bin_dir, env["PATH"]),
            "DOCKER_LOG": str(docker_log),
            "CURL_LOG": str(curl_log),
            "CONTAINER_SMOKE_POLL_INTERVAL_SECONDS": "0.1",
        }
    )
    return docker_log, curl_log, env


def test_smoke_script_runs_container_without_env_credentials_and_cleans_up(tmp_path):
    docker_log, curl_log, env = _install_fake_tools(
        tmp_path, '{"status":"ok"}\n200'
    )
    env["CONTAINER_SMOKE_TIMEOUT_SECONDS"] = "2"

    result = subprocess.run(
        ["bash", str(SMOKE_SCRIPT), "afk-investigator:ci", "18080"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "HTTP 200" in result.stdout
    docker_calls = docker_log.read_text(encoding="utf-8").splitlines()
    run_call = docker_calls[0]
    assert run_call.startswith("run ")
    assert "--detach" in run_call
    assert "127.0.0.1:18080:8000" in run_call
    assert "afk-investigator:ci" in run_call
    assert "--env" not in run_call
    assert re.search(r"(?:^|\s)-e(?:\s|=)", run_call) is None
    assert any(call == "rm -f fake-container-id" for call in docker_calls)
    curl_calls = curl_log.read_text(encoding="utf-8")
    assert "/healthz" in curl_calls


def test_smoke_script_fails_on_bad_health_response_prints_logs_and_cleans_up(
    tmp_path,
):
    docker_log, _, env = _install_fake_tools(
        tmp_path, '{"status":"degraded"}\n200'
    )
    env["CONTAINER_SMOKE_TIMEOUT_SECONDS"] = "1"

    result = subprocess.run(
        ["bash", str(SMOKE_SCRIPT), "afk-investigator:ci"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode != 0
    assert "fake container logs" in result.stderr
    assert "container logs" in result.stderr
    docker_calls = docker_log.read_text(encoding="utf-8").splitlines()
    assert any(call == "rm -f fake-container-id" for call in docker_calls)
    assert any(call.startswith("logs fake-container-id") for call in docker_calls)


def test_smoke_script_times_out_when_service_never_responds(tmp_path):
    docker_log, _, env = _install_fake_tools(tmp_path, "", curl_exit=7)
    env["CONTAINER_SMOKE_TIMEOUT_SECONDS"] = "1"

    result = subprocess.run(
        ["bash", str(SMOKE_SCRIPT), "afk-investigator:ci"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode != 0
    assert "within 1s" in result.stderr
    assert "fake container logs" in result.stderr
    docker_calls = docker_log.read_text(encoding="utf-8").splitlines()
    assert any(call == "rm -f fake-container-id" for call in docker_calls)
