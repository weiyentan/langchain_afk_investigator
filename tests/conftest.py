"""Isolated, deterministic AWX template IDs for the test suite."""
import os

# Tests exercise the startup configuration without relying on host settings.
os.environ.update({
    "AFK_AWX_KUBERNETES_TEMPLATE_ID": "500",
    "AFK_AWX_OPENCODE_ACTIVITY_TEMPLATE_ID": "219",
    "AFK_AWX_OPENCODE_RUNNER_TEMPLATE_ID": "303",
    "AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID": "507",
})
