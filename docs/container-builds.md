# PR Container Builds and Smoke Checks

Issue #6 gives every pull request a reproducible container build check in
GitHub Actions without publishing images. The PR workflow builds the
investigator service from the pull request head, runs the repository tests and
smoke-checks the built image. It is read-only and needs no container registry
credentials, repository secrets or long-lived personal access token.

## Container image

The root `Dockerfile` is a multi-stage build on `python:3.11-slim`:

- The builder stage copies only `pyproject.toml` and `src/`, creates a virtual
  environment and installs the project and its dependencies (including
  LangChain) from `pyproject.toml`.
- The runtime stage copies only that virtual environment, runs as the
  non-root user `10001:10001`, exposes port `8000` and starts
  `uvicorn afk_investigator.api:app --host 0.0.0.0 --port 8000`.
- `afk_investigator.api` provides the module-level ASGI `app` created by
  `create_app()`. Starting with no runtime configuration is supported:
  `GET /healthz` returns HTTP 200 `{"status":"ok"}` without contacting any
  external service.

The image contains no credentials, API keys, model secrets or repository
metadata. The Dockerfile has no secret `ARG` or `ENV` values and never copies
the build context wholesale. Runtime Gateway, AWX and explanation provider
settings (`AFK_GATEWAY_*`, `AFK_AWX_*`, `AFK_EXPLANATION_*`, provider base
URLs and API keys) are supplied only when a container is run; see
`docs/gateway-integration.md`, `docs/awx-integration.md` and
`docs/explanations.md`.

`.dockerignore` keeps repository credentials and unrelated files out of the
build context. It excludes `.git`, `.status`, `.worktrees`, `.opencode`,
`.env`/`.env.*`, `*.pem`, `*.key`, certificate and key files, SSH/AWS/Netrc
material, Python caches, `.pytest_cache`, `.venv`, build outputs, tests,
fixtures, docs, workflows, scripts and Markdown files.

## Pull request workflow

`.github/workflows/pr-container.yml` triggers only on `pull_request`. It:

1. Checks out the pull request head
   (`github.event.pull_request.head.sha`) with persisted credentials disabled.
2. Sets up Python 3.11 and installs the project plus `pytest`.
3. Runs `python -m pytest -q`.
4. Builds the image locally with a neutral tag, `afk-investigator:ci`
   (`docker build --file Dockerfile --tag afk-investigator:ci .`).
5. Runs `bash scripts/container-smoke.sh afk-investigator:ci`.

All steps are in one job with no `continue-on-error`, so a failing test,
build error or failed smoke check fails the pull request check. The workflow
does not log in to any container registry and does not push, publish or
create manifests. It never creates or moves `latest`, PR-specific tags,
main-commit tags or semantic-version release tags; the only tag is the
local-only `afk-investigator:ci` build tag.

The workflow declares only `permissions: contents: read`, references no
`secrets.*` values, and uses no long-lived personal token. Pull requests from
forks run the same `pull_request` build/test path as branches in this
repository without needing registry credentials or repository secrets.

## Local build, test and smoke check

```bash
python3 -m pytest -q

docker build --file Dockerfile --tag afk-investigator:ci .
bash scripts/container-smoke.sh afk-investigator:ci

# Optional host port (default 18080):
bash scripts/container-smoke.sh afk-investigator:ci 18080
```

`scripts/container-smoke.sh` starts the image detached with no credential
environment variables, polls `GET http://127.0.0.1:<port>/healthz` until it
returns HTTP 200 with JSON `{"status":"ok"}`, and fails nonzero on a wrong
response or timeout. On failure it prints the container logs for diagnosis.
An exit trap always force-removes the container.

## Out of scope

This slice does not publish pull request images, does not publish commit
images on push to main, does not create semantic-version releases and does
not move `latest` or any other registry tag. Registry login, image push and
release publishing remain out of scope for the PR workflow.
