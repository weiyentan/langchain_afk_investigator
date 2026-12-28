#!/usr/bin/env python3
"""Offline, read-only diagnosis of the effective LLM provider configuration.

Reads the current process environment and reports, for both the optional
explanation path and the bounded LangGraph summary path, the sanitized
effective provider selection, model identifier (only when valid), boolean
presence/validity of required settings and the provider-resolution outcome.

The report never includes API keys, tokens, base URL values, raw environment
values for invalid settings, raw provider errors, prompts or session IDs. The
script makes no network calls, performs no writes and does not switch or retry
providers.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from afk_investigator.explanations import (  # noqa: E402
    SUPPORTED_PROVIDERS,
    ExplanationConfig,
    explanation_env_present,
    normalize_provider,
    resolve_provider_config,
)
from afk_investigator.gateway import normalize_base_url, valid_token  # noqa: E402
from afk_investigator.graph import (  # noqa: E402
    investigation_config_from_env,
    investigation_env_present,
)
from afk_investigator.transport import (  # noqa: E402
    PROVIDER_OPENCODE_GO,
    resolve_provider_base_url,
)

MODE = "offline-read-only"


def _base_url_source(
    normalized_provider: Optional[str], config: ExplanationConfig
) -> str:
    if config.base_url is not None:
        return "configured"
    if normalized_provider == PROVIDER_OPENCODE_GO:
        return "canonical_default"
    return "missing"


def _diagnose_path(
    config: ExplanationConfig,
    *,
    env_present: bool,
) -> Dict[str, Any]:
    resolved, provider_info, _model_info, failure = resolve_provider_config(
        config
    )
    normalized_provider = normalize_provider(config.provider)
    base_url_source = _base_url_source(normalized_provider, config)
    effective_base_url = resolve_provider_base_url(
        normalized_provider, config.base_url
    )
    model = config.model
    api_key = config.api_key
    return {
        "env_present": bool(env_present),
        "selected_provider": (
            config.provider if isinstance(config.provider, str) else None
        ),
        "provider_supported": config.provider in SUPPORTED_PROVIDERS,
        "model": model if valid_token(model) else None,
        "model_configured": isinstance(model, str) and bool(model),
        "model_valid": valid_token(model),
        "base_url_configured": config.base_url is not None,
        "base_url_source": base_url_source,
        "base_url_valid": normalize_base_url(effective_base_url) is not None,
        "api_key_configured": isinstance(api_key, str) and bool(api_key),
        "api_key_valid": valid_token(api_key),
        "resolution": "resolved" if failure is None else failure[1],
        "opencode_go_transport": bool(
            resolved is not None
            and provider_info == PROVIDER_OPENCODE_GO
            and failure is None
        ),
    }


def build_report(environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    env = os.environ if environ is None else environ
    explanation_config = ExplanationConfig.from_env(env)
    summary_config = investigation_config_from_env(env)
    return {
        "mode": MODE,
        "network_calls": False,
        "paths": {
            "explanation": _diagnose_path(
                explanation_config,
                env_present=explanation_env_present(env),
            ),
            "summary": _diagnose_path(
                summary_config,
                env_present=investigation_env_present(env),
            ),
        },
    }


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Print a sanitized offline report of effective explanation and "
            "summary provider configuration. Makes no network calls."
        )
    )
    parser.parse_args(argv)
    print(json.dumps(build_report(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
