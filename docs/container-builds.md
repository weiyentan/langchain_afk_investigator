# Container Builds, Smoke Checks, Main Commit Images and Releases

Issues #6, #7 and #8 share one container build and test definition in GitHub
Actions. Pull requests build and smoke-check the container without publishing
anything. Every push to `main` reuses the same definition to test the exact
merged commit and publishes it as an immutable GHCR image tagged with the full
commit SHA. Main-commit images are artifacts for one commit, never a release
alias. A stable semantic-version tag (`vMAJOR.MINOR.PATCH`) pushed on a commit
reachable from `main` runs the same shared build, test and smoke path,
publishes the versioned GHCR image, and only then moves `latest` to the exact
same image digest. PR, main-commit and failed or rejected tag builds never
create or move `latest`.

## Container image

The root `Dockerfile` is a multi-stage build on `python:3.11-slim` pinned by
digest (`python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34`):

- The builder stage copies only `pyproject.toml` and `src/`, creates a virtual
  environment and installs the project and its exact-pinned dependencies
  (including LangChain/LangGraph) from `pyproject.toml` using the pinned base
  image's bundled `pip` without upgrading it.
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
the build context wholesale. Runtime Gateway, AWX, explanation and bounded
graph investigation settings (`AFK_GATEWAY_*`, `AFK_AWX_*`,
`AFK_EXPLANATION_*`, `AFK_INVESTIGATION_*`, `AFK_GRAPH_DEADLINE_SECONDS`,
provider base URLs and API keys) are supplied only when a container is run;
see `docs/gateway-integration.md`, `docs/awx-integration.md`,
`docs/explanations.md` and `docs/graph-investigation.md`.

`.dockerignore` keeps repository credentials and unrelated files out of the
build context. It excludes `.git`, `.status`, `.worktrees`, `.opencode`,
`.env`/`.env.*`, `*.pem`, `*.key`, certificate and key files, SSH/AWS/Netrc
material, Python caches, `.pytest_cache`, `.venv`, build outputs, tests,
fixtures, docs, workflows, scripts and Markdown files.

## Reproducibility pinning

- All GitHub Actions used by the reusable and release workflows are pinned to
  full 40-character commit SHAs with version comments:
  `actions/checkout@11d5960a326750d5838078e36cf38b85af677262` (v4),
  `actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065` (v5),
  `docker/login-action@c94ce9fb468520275223c153574b00df6fe4bcc9` (v3) and
  `docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f`
  (v3). No mutable action tags are used.
- Both `FROM` stages in the `Dockerfile` pin `python:3.11-slim` by the
  multi-arch digest
  `sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34`.
- Direct runtime dependencies and test tooling are exact-pinned to the tested
  environment: `pyproject.toml` uses `==` pins for `jsonschema==4.25.1`,
  `fastapi==0.115.2`, `httpx==0.28.1`, `uvicorn==0.39.0`,
  `langchain-core==0.3.86`, `langchain-openai==0.3.35` and
  `langgraph==0.6.11`, plus the build-system pin `setuptools==82.0.1`. CI
  installs the project with `pytest==8.4.2` and does not float `pip` upgrades.

## Shared reusable workflow

`.github/workflows/container-build-test.yml` is triggered only by
`workflow_call`. It is the single build/test/smoke definition used by pull
request, main-commit and release runs:

- Inputs: `ref` (default `github.sha`), `revision` (default `github.sha`),
  `publish` (boolean, default `false`) and `tags` (string, default empty).
- Outputs: job output `digest` from the publish step and `image_tags` from the
  immutability guard, exposed as workflow-call outputs; the release workflow
  uses the published `digest` to promote `latest`.
- Steps always run in this order: check out `inputs.ref` with
  `persist-credentials: false`; set up Python 3.11; install the project and
  pinned `pytest==8.4.2`; run `python -m pytest -q`; build the local neutral image
  `afk-investigator:ci` exactly once with `docker build --file Dockerfile`
  and OCI labels `org.opencontainers.image.revision=<inputs.revision>` and
  `org.opencontainers.image.source=<github.server_url>/<github.repository>`;
  run `bash scripts/container-smoke.sh afk-investigator:ci`.
- Publish steps occur only after the test suite, local build and smoke check
  pass in the same job, and every publish path is guarded by `inputs.publish`.
  For `publish: false` none of login, guard or publish steps run.
- The reusable workflow declares no `permissions` of its own and references no
  `secrets.*` values. It inherits the caller's `GITHUB_TOKEN` permissions, so
  the PR caller grants only `contents: read`, the main and release build
  callers grant `contents: read` and `packages: write`, and the release
  promotion job grants only `packages: write`.
- Registry login uses
  `docker/login-action@c94ce9fb468520275223c153574b00df6fe4bcc9` (v3, pinned
  by full commit SHA) with registry `ghcr.io`,
  username `${{ github.actor }}` and password `${{ github.token }}`. That is
  GitHub's built-in short-lived token, bounded by the caller's permissions; no
  long-lived personal access token or repository secret is used.
- Image publication occurs only when `inputs.publish` is true and the
  immutability guard reports tags to publish. The publish step does not
  rebuild the image: it tags the smoke-tested local `afk-investigator:ci`
  image for each tag, verifies with `docker image inspect` that the image ID
  is unchanged and the `org.opencontainers.image.revision` label matches
  `inputs.revision`, pushes each tag with `docker push`, verifies every push
  reports the same `sha256` digest (failing closed on missing or disagreeing
  digests), and writes `digest=<sha256:...>` to `$GITHUB_OUTPUT`. No
  credentials or model secrets are passed as build arguments or baked into
  the image.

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

## Release workflow and latest promotion

`.github/workflows/release-container.yml` is the only workflow that creates
semantic-version tags or moves `latest`. It triggers on all tag pushes
(`tags: ["**"]`) rather than only `v*` tags, so every tag push enters
validation and malformed, pre-release or out-of-scope tags fail with a clear
validation error before any build, publish or promotion job can run. Release
builds serialize per tag with `cancel-in-progress: false`; `latest` promotion
is additionally serialized repository-wide (see below) while builds for
different tags still run concurrently.

### Tag validation and main ancestry

The `validate` job runs first with `permissions: contents: read`:

- It checks out the tagged commit with full history (`fetch-depth: 0`,
  `persist-credentials: false`) and fetches `origin/main`.
- It extracts the validator from the trusted `origin/main` tree
  (`git show origin/main:scripts/validate_release_tag.py`) into a temporary
  runner path and runs that copy with `--repo .`, rather than executing code
  from the tagged checkout. The validator accepts only stable
  semantic-version tags in the documented format `vMAJOR.MINOR.PATCH`,
  matching
  `^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$`. Tags missing the
  `v` prefix, with missing or extra segments, with leading zeros, with
  pre-release suffixes such as `-rc.1` or `-beta`, and with build metadata
  such as `+build` are rejected.
- It resolves the tagged `GITHUB_SHA` as a commit and uses
  `git merge-base --is-ancestor` to verify that the commit is reachable from
  `origin/main`. A tag on an unmerged PR or topic-branch commit, or on a
  commit not present in the repository, fails nonzero with an error naming the
  tag, commit and main ref, so nothing is built or published.

### Release build, test, smoke check and publish

The `build-test-publish` job needs `validate`, so malformed or off-main tags
never reach it. It grants `contents: read` and `packages: write` and calls the
shared `.github/workflows/container-build-test.yml` with `publish: true`,
`ref` and `revision` both set to `${{ github.sha }}`, `version` set to
`${{ github.ref_name }}`, and `tags` set to
`ghcr.io/${{ github.repository }}:${{ github.ref_name }}`. The shared workflow
runs the repository tests, local image build and container smoke check before
the immutability guard and push, records the release version in the
`org.opencontainers.image.version` label, publishes only the stable versioned
tag (never `latest`) from the same smoke-tested local image, and exposes the
published image digest as its workflow output.
A failed test, build, smoke check, guard check or publish fails the job and
prevents promotion.

### Latest promotion

The `promote-latest` job needs `build-test-publish` and runs only after that
job succeeds. It has only `permissions: packages: write`, logs in to `ghcr.io`
with the built-in short-lived `${{ github.actor }}` / `${{ github.token }}`
credentials (no personal access token or repository secret), and reads the
published digest from `needs.build-test-publish.outputs.digest`. Promotions
from different release tags serialize in a job-level `concurrency` group
keyed repository-wide
(`release-promote-latest-${{ github.repository }}`, `cancel-in-progress:
false`), so overlapping releases cannot race while updating `latest`; the
per-tag workflow concurrency still lets independent release builds proceed in
parallel.

On an idempotent retry where the guard skipped republishing an already-published
versioned tag, it resolves the digest of that versioned image. It verifies the
versioned tag resolves to the expected digest, then verifies version ordering
before changing `latest`:

- If `latest` is absent, promotion proceeds (first release).
- If `latest` already resolves to the same digest as the versioned image, the
  rerun succeeds idempotently without recreating the tag.
- Otherwise it inspects the existing `latest` image with
  `docker buildx imagetools inspect --format '{{json .Image}}'` and reads its
  `org.opencontainers.image.version` label. If the label is missing or
  malformed, or inspection fails for a reason other than a strict absence
  message, the job fails closed and leaves `latest` untouched.
- Candidate and existing versions are compared using numeric
  `vMAJOR.MINOR.PATCH` ordering. A candidate older than the existing `latest`
  version fails nonzero without calling `imagetools create`, so an older
  release finishing after a newer release cannot downgrade `latest`. An equal
  version is allowed and remains idempotent.

It then runs the digest-preserving copy
`docker buildx imagetools create -t ghcr.io/<owner>/<repo>:latest
--prefer-index=false ghcr.io/<owner>/<repo>@<digest>`, which copies the
single-platform source manifest without wrapping it in a new manifest list,
and verifies that `latest` now resolves to the exact same digest as the
versioned tag. A missing, invalid or mismatched digest fails the promotion
rather than moving `latest` to another image.

## Immutability guard

`scripts/container-publish-guard.sh` runs after tests and smoke checks pass and
after GHCR login, before any image push. Given `--revision` and one or more
image tags, it inspects each tag's `org.opencontainers.image.revision` label
through `docker buildx imagetools inspect`:

- Tag absent from the registry: the tag is added to `push_tags` and
  `should_publish` is `true`. Only explicit absence counts: a bare
  `manifest unknown` or `no such manifest`, or an absence message naming an
  image reference that matches the inspected tag exactly. An absence message
  naming a different repository, tag or registry is not treated as absence.
  A matching reference is publishable even when its name contains auth-like
  words (for example `unauthorized:latest` or `denied:latest`).
- Tag exists with the same revision label: the tag is skipped idempotently
  (`skip_tags`) and is not republished.
- Tag exists with a different revision label, has no revision label, the
  inspect fails unexpectedly (auth/permission, credential-helper, HTTP status
  including 429 and 5xx, TLS/x509, DNS, connection, timeout/EOF errors, empty
  error output or mixed multi-line errors), or an absence message names a
  different reference: the script exits nonzero and emits no push tags, so the
  publish step does not run and another commit's tag cannot be overwritten. A
  batch containing any conflicting tag publishes nothing.
- Outputs `should_publish`, `push_tags` and `skip_tags` are written to
  `GITHUB_OUTPUT` for the workflow's publish condition and tags input.

The guard is unit tested with fake `docker` inspect output for absent tags
(including bare and reference-matching absence phrases), same-revision
retries, different-revision conflicts, mismatched absence references, missing
labels, mixed batches, auth/permission, credential-helper, HTTP status, TLS,
DNS, connection, timeout/EOF and empty inspect errors.

## Registry publishing summary

- PR builds: no registry auth, no push, `contents: read` only, fork-safe;
  never create versioned tags or move `latest`.
- Main-commit builds: GHCR login with `github.actor`/`github.token` (short-lived
  built-in token), `contents: read` and `packages: write`, publish only after
  tests, local build, smoke check and immutability guard pass. Published tag:
  `ghcr.io/<owner>/<repo>:<full-40-char-commit-sha>` only; never moves
  `latest`.
- Release builds: `validate` runs first with `contents: read` and accepts only
  stable `vMAJOR.MINOR.PATCH` tags on commits reachable from `main`. The shared
  workflow then publishes only the versioned tag
  `ghcr.io/<owner>/<repo>:<tag>` after tests, local build, smoke check and the
  immutability guard pass, recording the tag in the
  `org.opencontainers.image.version` label.
- `latest` promotion: runs only after a successful release build and publish,
  with only `packages: write` and built-in `github.actor`/`github.token`
  credentials. Promotions across release tags serialize on the repository-wide
  job concurrency group `release-promote-latest-${{ github.repository }}` with
  `cancel-in-progress: false`. Before moving `latest`, the job compares the
  candidate version against the existing `latest` image's
  `org.opencontainers.image.version` label using numeric semver ordering,
  refuses older versions (never downgrading `latest`), allows equal versions
  and same-digest reruns idempotently, and fails closed if the existing version
  cannot be determined. It then uses
  `docker buildx imagetools create --prefer-index=false` with the published
  digest so `latest` resolves to the exact same digest as the versioned image.
- Never created or moved by PR builds, main-commit builds, failed checks,
  malformed tags or off-main tags: `latest` and semantic-version tags. `latest`
  appears only in the release promotion job.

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

### Deployment configuration for API admission

The image ships no credentials; configure admission at runtime through the
orchestrator's secret/environment injection:

- Set `AFK_API_AUTH_TOKEN` (from a secret store) to require
  `Authorization: Bearer <token>` on `POST /v1/investigations`. Without it,
  authentication is disabled with a warning for backward compatibility, so
  production deployments must set it. Credentials are compared in constant
  time, rejected with bounded HTTP 401 before body parsing or source/model work,
  and never logged or echoed.
- Tune `AFK_API_RATE_LIMIT_REQUESTS` (default `60`),
  `AFK_API_RATE_LIMIT_WINDOW_SECONDS` (default `60`),
  `AFK_API_MAX_CONCURRENT_REQUESTS` (default `4`) and
  `AFK_API_QUEUE_TIMEOUT_SECONDS` (default `0`) to bound admission; excess
  authorized requests get bounded HTTP 429 with `Retry-After`.
- Keep `GET /healthz` unauthenticated and exempt from ingress rate limits for
  liveness/readiness probes; the container smoke script only probes `/healthz`
  and needs no credentials.
- Place the service behind the existing trusted TLS-terminating ingress or
  reverse proxy, forward `Authorization` without logging it, cap request body
  size, and configure ingress rate/connection limits as defense in depth for
  multi-worker or multi-replica deployments because application limits are per
  process. Never pass credentials through Docker build args or image `ENV`
  layers. See `docs/gateway-integration.md` and `README.md`.

## Out of scope

Automatic GitHub Releases or changelogs, source version bumps, deployment to a
runtime environment, pre-release channels and feature work on the investigator
API. Pre-release tags are rejected by release validation rather than
published.
