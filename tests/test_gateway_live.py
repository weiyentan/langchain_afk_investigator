"""Gated live Gateway verification for the issue #34 canonical contract.

Skipped unless ``AFK_GATEWAY_LIVE_TEST=1`` and live ``AFK_GATEWAY_BASE_URL`` /
``AFK_GATEWAY_TOKEN`` configuration is present. No credential is printed.
"""
from __future__ import annotations

import os

import pytest

from afk_investigator.gateway import GatewayClient, GatewayConfig, normalize_base_url, valid_token

LIVE_RUN_ID = "01MA67RHF2B43E3TCM9EM43WRJ"
LIVE_JOBS = {"18040", "18042"}


def _live_enabled() -> bool:
    if os.environ.get("AFK_GATEWAY_LIVE_TEST") != "1":
        return False
    config = GatewayConfig.from_env()
    return normalize_base_url(config.base_url) is not None and valid_token(config.token)


@pytest.mark.skipif(
    not _live_enabled(),
    reason=(
        "live Gateway verification is skipped: set AFK_GATEWAY_LIVE_TEST=1 and "
        "configure live AFK_GATEWAY_BASE_URL and AFK_GATEWAY_TOKEN"
    ),
)
def test_live_gateway_verified_run_returns_bindings_for_jobs_18040_and_18042():
    result = GatewayClient(GatewayConfig.from_env()).fetch_run(LIVE_RUN_ID)
    assert result.source_state["status"] == "answered_with_match", (
        result.source_state["status"]
    )
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert evidence["ev-gw-run"]["fact_kind"] == "run_outcome"
    assert evidence["ev-gw-run"]["identity"] == {
        "afk_run_id": LIVE_RUN_ID,
        "execution_id": None,
    }
    bindings = {item["job_id"]: item for item in result.execution_bindings}
    assert LIVE_JOBS.issubset(bindings)
    for job_id in LIVE_JOBS:
        binding = bindings[job_id]
        assert binding["status"] == "established"
        assert binding["source"] == "gateway"
        assert binding["binding_id"]
        assert binding["evidence_ids"]
        assert binding["binding_id"] in binding["evidence_ids"][0]
