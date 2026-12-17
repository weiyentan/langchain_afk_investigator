FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY pyproject.toml ./
COPY src ./src

RUN python -m pip install --no-cache-dir .

FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

RUN groupadd --gid 10001 investigator \
    && useradd --uid 10001 --gid investigator --no-create-home --shell /usr/sbin/nologin investigator

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "afk_investigator.api:app", "--host", "0.0.0.0", "--port", "8000"]
