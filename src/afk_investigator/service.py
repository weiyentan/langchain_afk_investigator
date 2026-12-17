"""Orchestration for one read-only AFK run investigation."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from . import rules
from .awx import AwxClient, AwxFetchResult
from .gateway import GatewayClient, GatewayFetchResult
from .validate import ContractValidationError, validate_document, validation_errors

logger = logging.getLogger(__name__)

DEFAULT_REJECTION_MESSAGE = "Request must contain only a non-empty afk_run_id string."


class InvalidInvestigationRequest(ValueError):
    """A request rejected by the issue #1 request schema."""

    def __init__(self, error_document: Dict[str, Any], status_code: int = 422) -> None:
        super().__init__(error_document["error"]["message"])
        self.error_document = error_document
        self.status_code = status_code


def build_error_document(
    code: str,
    kind: str,
    message: str,
    *,
    details: Optional[List[Dict[str, str]]] = None,
    afk_run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a document conforming to the contract's error schema."""
    error: Dict[str, Any] = {"code": code, "kind": kind, "message": message}
    if details:
        error["details"] = [dict(item) for item in details]
    document: Dict[str, Any] = {
        "schema_version": rules.SCHEMA_VERSION,
        "error": error,
    }
    if afk_run_id is not None:
        document["afk_run_id"] = afk_run_id
    return document


def _request_details(payload: Any) -> List[Dict[str, str]]:
    if not isinstance(payload, dict):
        return [{"field": "body", "issue": "must_be_object"}]
    details: List[Dict[str, str]] = []
    for key in sorted(payload.keys(), key=str):
        if key != "afk_run_id":
            field = key if isinstance(key, str) and key else "unknown"
            details.append({"field": field, "issue": "unknown_field"})
    if "afk_run_id" not in payload:
        details.append({"field": "afk_run_id", "issue": "required"})
    else:
        value = payload["afk_run_id"]
        if not isinstance(value, str):
            details.append({"field": "afk_run_id", "issue": "must_be_string"})
        elif value == "":
            details.append({"field": "afk_run_id", "issue": "must_be_non_empty"})
        elif any(ch.isspace() for ch in value):
            details.append(
                {"field": "afk_run_id", "issue": "must_not_contain_whitespace"}
            )
        elif len(value) > 256:
            details.append(
                {"field": "afk_run_id", "issue": "must_be_at_most_256_characters"}
            )
    if not details:
        details.append({"field": "afk_run_id", "issue": "invalid"})
    return details


def validate_request_payload(payload: Any) -> str:
    """Validate a parsed request body with the versioned request schema."""
    if validation_errors(payload, kind="request"):
        raise InvalidInvestigationRequest(
            build_error_document(
                "invalid_request",
                "rejection",
                DEFAULT_REJECTION_MESSAGE,
                details=_request_details(payload),
            ),
            status_code=422,
        )
    return payload["afk_run_id"]


class InvestigationService:
    """Validate input, read Gateway/AWX evidence, then apply deterministic rules."""

    def __init__(
        self,
        gateway_client: GatewayClient,
        awx_client: Optional[AwxClient] = None,
    ) -> None:
        self._gateway_client = gateway_client
        self._awx_client = awx_client

    def investigate(self, payload: Any) -> Dict[str, Any]:
        afk_run_id = validate_request_payload(payload)
        return self.investigate_run(afk_run_id)

    def investigate_run(self, afk_run_id: str) -> Dict[str, Any]:
        try:
            gateway_result = self._gateway_client.fetch_run(afk_run_id)
        except Exception:
            logger.warning("Gateway lookup failed unexpectedly")
            gateway_result = GatewayFetchResult(
                source_state={
                    "source": "gateway",
                    "status": "failed",
                    "detail": "Gateway lookup failed unexpectedly.",
                }
            )

        fetch_results = [gateway_result]
        if self._awx_client is not None:
            try:
                awx_result = self._awx_client.fetch_run(afk_run_id)
            except Exception:
                logger.warning("AWX lookup failed unexpectedly")
                awx_result = AwxFetchResult(
                    source_state={
                        "source": "awx",
                        "status": "failed",
                        "detail": "AWX lookup failed unexpectedly.",
                    }
                )
            fetch_results.append(awx_result)

        evidence: List[Dict[str, Any]] = []
        bindings: List[Dict[str, Any]] = []
        source_states: List[Dict[str, Any]] = []
        uncertainties: List[Dict[str, Any]] = []
        for result in fetch_results:
            evidence.extend(dict(item) for item in result.evidence)
            bindings.extend(dict(item) for item in result.execution_bindings)
            source_states.append(dict(result.source_state))
            uncertainties.extend(dict(item) for item in result.uncertainties)

        response: Dict[str, Any] = {
            "schema_version": rules.SCHEMA_VERSION,
            "afk_run_id": afk_run_id,
            "evidence": evidence,
            "execution_bindings": bindings,
            "failure_stage": rules.derive_failure_stage(
                evidence=evidence,
                execution_bindings=bindings,
                source_states=source_states,
                uncertainties=uncertainties,
            ),
            "decision": rules.evaluate(
                evidence=evidence,
                execution_bindings=bindings,
                source_states=source_states,
                uncertainties=uncertainties,
            ),
            "source_states": source_states,
            "uncertainties": uncertainties,
        }
        try:
            validate_document(response, kind="response")
        except ContractValidationError:
            logger.warning("Constructed investigation response failed contract validation")
            raise
        return response
