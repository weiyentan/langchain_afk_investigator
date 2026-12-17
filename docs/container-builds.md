# Container Builds, Smoke Checks and Main Commit Images

Issues #6 and #7 share one container build and test definition in GitHub
Actions. Pull requests build and smoke-check the container without publishing
anything. Every push to `main` reuses the same definition to test the exact
merged commit and publishes it as an immutable GHCR image tagged with the full
commit SHA. Main-commit images are artifacts for one commit, never a release
alias: no workflow in this slice creates or moves `latest` or any semantic
version tag. Moving `latest` and semantic-version releases belong to the later
release workflow (issue #8).

## Container image

The root `Dockerfile` is a multi-stage build on `python:3.11-slim`:

- The builder stage copies only `pyproject.toml` and `src/`, creates a virtual
  environment and installs the project and its dependencies (including
  LangChain) from `pyproject.toml`.
- The runtime stage copies only that virtual environment, runs as the
  non-root user `10001:10001`, exposes port `8000` and starts
  `uvicorn afk_investigator.api:app --host 0.0.0.0 --port 8000`. Pulling and
  running a published image therefore starts the investigator service and
  serves `GET /healthz` with HTTP 200 `{"status":"ok"}` without runtime
  credentials.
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

## Shared reusable workflow

`.github/workflows/container-build-test.yml` is triggered only by
`workflow_call`. It is the single build/test/smoke definition used by both pull
request and main-commit runs:

- Inputs: `ref` (default `github.sha`), `revision` (default `github.sha`),
  `publish` (boolean, default `false`) and `tags` (string, default empty).
- Outputs: job output `digest` from the publish step and `image_tags` from the
  immutability guard, exposed as workflow-call outputs for the later release
  slice.
- Steps always run in this order: check out `inputs.ref` with
  `persist-credentials: false`; set up Python 3.11; install the project and
  `pytest`; run `python -m pytest -q`; build the local neutral image
  `afk-investigator:ci` with `docker build --file Dockerfile` and OCI labels
  `org.opencontainers.image.revision=<inputs.revision>` and
  `org.opencontainers.image.source=<github.server_url>/<github.repository>`;
  run `bash scripts/container-smoke.sh afk-investigator:ci`.
- Publish steps occur only after the test suite, build and smoke check pass in
  the same job, and every publish path is guarded by `inputs.publish`. For
  `publish: false` none of login, guard, Docker Buildx setup or image push
  runs.
- The reusable workflow declares no `permissions` of its own and references no
  `secrets.*` values. It inherits the caller's `GITHUB_TOKEN` permissions, so
  the PR caller grants only `contents: read` while the main caller grants
  `contents: read` and `packages: write`.
- Registry login uses `docker/login-action@v3` with registry `ghcr.io`,
  username `${{ github.actor }}` and password `${{ github.token }}`. That is
  GitHub's built-in short-lived token, bounded by the caller's permissions; no
  long-lived personal access token or repository secret is used.
- Image publication uses `docker/build-push-action@v6` with `push: true` only
  when `inputs.publish` is true and the immutability guard reports tags to
  publish. No credentials or model secrets are passed as build arguments or
  baked into the image.

## Pull request workflow

`.github/workflows/pr-container.yml` triggers only on `pull_request` (never
`pull_request_target` or `push`). It declares only
`permissions: contents: read` and calls the shared workflow with:

- `ref` and `revision` set to
  `${{ github.event.pull_request.head.sha }}`;
- `publish: false` and no registry tags;
- no `secrets.*` references, no `github.token` usage, no registry login, no
  push and no `packages: write` permission.

The caller contains no build or test steps of its own, so PR builds run the
same checkout, tests, local build and smoke check as main-commit builds. All
steps are in one job with no `continue-on-error` and no `if` on the test,
build or smoke steps, so a failing test, build error or failed smoke check
fails the pull request check. Pull requests from forks follow the same path as
branches in this repository without needing registry credentials or repository
secrets. The PR path never creates or moves `latest`, semantic-version tags,
PR-specific tags or main-commit tags; the only tag is the local-only
`afk-investigator:ci` build tag.

## Main commit publishing workflow

`.github/workflows/main-container.yml` triggers only on `push` to the `main`
branch. It has top-level `permissions: contents: read` and `packages: write`
and no broader permissions. It calls the shared workflow with:

- `ref` and `revision` set to `${{ github.sha }}`, the full 40-character
  commit SHA;
- `publish: true`;
- `tags` set to `ghcr.io/${{ github.repository }}:${{ github.sha }}`.

The published tag is therefore derived from the full commit SHA and is
traceable to that exact `main` commit, both in the tag and in the
`org.opencontainers.image.revision` label. The workflow contains no `latest`,
semantic-version, `main` branch alias or PR-scoped tag, and never touches tags
created by PR builds. A failed test, build, smoke check or guard check fails the
run before any publish step can execute, so a failed check publishes no new
image or tag.

Concurrent or repeated pushes are controlled by workflow-level `concurrency`:
the group is keyed to the repository and commit SHA
(`main-container-${{ github.repository }}-${{ github.sha }}`) with
`cancel-in-progress: false`. Runs for different commits publish different
immutable tags and do not block each other; repeated runs for the same commit
serialize instead of cancelling each other.

## Immutability guard

`scripts/container-publish-guard.sh` runs after tests and smoke checks pass and
after GHCR login, before any image push. Given `--revision` and one or more
image tags, it inspects each tag's `org.opencontainers.image.revision` label
through `docker buildx imagetools inspect`:

- Tag absent from the registry: the tag is added to `push_tags` and
  `should_publish` is `true`.
- Tag exists with the same revision label: the tag is skipped idempotently
  (`skip_tags`) and is not republished.
- Tag exists with a different revision label, has no revision label, or the
  inspect fails unexpectedly: the script exits nonzero and emits no push tags,
  so the publish step does not run and another commit's tag cannot be
  overwritten. A batch containing any conflicting tag publishes nothing.
- Outputs `should_publish`, `push_tags` and `skip_tags` are written to
  `GITHUB_OUTPUT` for the workflow's publish condition and tags input.

The guard is unit tested with fake `docker` inspect output for absent tags,
same-revision retries, different-revision conflicts, missing labels, mixed
batches and unexpected registry errors.

## Registry publishing summary

- PR builds: no registry auth, no push, `contents: read` only, fork-safe.
- Main-commit builds: GHCR login with `github.actor`/`github.token` (short-lived
  built-in token), `contents: read` and `packages: write`, publish only after
  tests, local build, smoke check and immutability guard pass.
- Published tag: `ghcr.io/<owner>/<repo>:<full-40-char-commit-sha>` only.
- Never published: `latest`, semantic-version tags, `main` alias tags and
  PR-scoped tags.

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

Semantic-version releases and moving `latest` (handled by the later release
slice, issue #8), deployment to a runtime environment, and feature work on the
investigator API. This slice publishes only immutable full-commit-SHA images on
pushes to `main`.
