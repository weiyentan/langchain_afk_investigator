"""Orchestration for one read-only AFK run investigation."""
from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import rules
from .awx import AwxClient, AwxFetchResult
from .budget import (
    DEFAULT_GRAPH_DEADLINE_SECONDS,
    RequestBudget,
    deadline_seconds_from_env,
    graph_deadline_seconds_from_env,
    normalize_deadline_seconds,
)
from .explanations import ExplanationGenerator, fallback_explanation
from .gateway import GatewayClient, GatewayFetchResult
from .graph import (
    GraphInvestigator,
    bound_evidence,
    investigation_model_from_env,
    unavailable_summary,
)
from .validate import ContractValidationError, validate_document, validation_errors

logger = logging.getLogger(__name__)

DEFAULT_REJECTION_MESSAGE = "Request must contain only a non-empty afk_run_id string."
FAILED_SOURCE_STATUSES = frozenset(("unavailable", "failed", "timed_out"))
MAX_REQUEST_DETAILS = 20
MAX_REQUEST_DETAIL_FIELD_CHARS = 64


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


def _request_detail_field(key: Any) -> str:
    if not isinstance(key, str) or not key:
        return "unknown"
    if len(key) > MAX_REQUEST_DETAIL_FIELD_CHARS:
        return key[: MAX_REQUEST_DETAIL_FIELD_CHARS - 3] + "..."
    return key


def build_unexpected_query_details(keys: Iterable[Any]) -> List[Dict[str, str]]:
    """Bound unexpected query-parameter rejection details like body details."""
    unique_keys = sorted(set(keys), key=str)
    details: List[Dict[str, str]] = []
    for key in unique_keys:
        if len(details) >= MAX_REQUEST_DETAILS - 1:
            details.append({"field": "query", "issue": "too_many_fields"})
            break
        details.append(
            {
                "field": _request_detail_field(key) if key else "query",
                "issue": "unexpected_query_parameter",
            }
        )
    return details[:MAX_REQUEST_DETAILS]


def _request_details(payload: Any) -> List[Dict[str, str]]:
    if not isinstance(payload, dict):
        return [{"field": "body", "issue": "must_be_object"}]
    details: List[Dict[str, str]] = []
    truncated = False
    for key in sorted(payload.keys(), key=str):
        if key == "afk_run_id":
            continue
        if len(details) >= MAX_REQUEST_DETAILS - 2:
            truncated = True
            continue
        details.append(
            {"field": _request_detail_field(key), "issue": "unknown_field"}
        )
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
    if truncated:
        details.append({"field": "body", "issue": "too_many_fields"})
    if len(details) > MAX_REQUEST_DETAILS:
        details = details[:MAX_REQUEST_DETAILS]
    if not details:
        details.append({"field": "afk_run_id", "issue": "invalid"})
    return details


def validate_request_payload(payload: Any) -> str:
    """Validate a parsed request body with the versioned request schema."""
    errors = validation_errors(payload, kind="request")
    if not errors and isinstance(payload, dict):
        afk_run_id = payload.get("afk_run_id")
        if (
            not isinstance(afk_run_id, str)
            or not afk_run_id
            or any(ch.isspace() for ch in afk_run_id)
            or len(afk_run_id) > 256
        ):
            errors = [
                "semantic: afk_run_id must be a non-empty non-whitespace string"
            ]
    if errors:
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

@dataclass
class InvestigationContext:
    """A contract-valid response plus the shared budget for any later step."""

    response: Dict[str, Any]
    budget: RequestBudget

    def remaining_seconds(self) -> float:
        return self.budget.remaining_seconds()

    @property
    def remaining_budget_seconds(self) -> float:
        return self.budget.remaining_seconds()


def _source_label(source: str) -> str:
    return "Gateway" if source == "gateway" else "AWX"


def _failure_result(source: str, status: str, detail: str) -> Any:
    source_state = {"source": source, "status": status, "detail": detail}
    if source == "gateway":
        return GatewayFetchResult(source_state=source_state)
    return AwxFetchResult(source_state=source_state)


def _timeout_result(source: str) -> Any:
    return _failure_result(
        source, "timed_out", "{} request timed out.".format(_source_label(source))
    )


def _unexpected_failure_result(source: str) -> Any:
    return _failure_result(
        source,
        "failed",
        "{} lookup failed unexpectedly.".format(_source_label(source)),
    )


def _failure_reason(status: str) -> str:
    if status == "timed_out":
        return "timed out"
    if status == "unavailable":
        return "was unavailable"
    return "failed"


def _evidence_uncertainty(source: str, status: str) -> Dict[str, Any]:
    return {
        "topic": "evidence",
        "state": "not_established",
        "evidence_ids": [],
        "detail": "{} evidence was not established because the {} source {}.".format(
            _source_label(source), source, _failure_reason(status)
        ),
    }


def _failure_stage_uncertainty(source: str, status: str) -> Dict[str, Any]:
    return {
        "topic": "failure_stage",
        "state": "unknown",
        "evidence_ids": [],
        "detail": "Failure stage was not established because the {} source {}.".format(
            source, _failure_reason(status)
        ),
    }


def _decision_category_uncertainty(source: str, status: str) -> Dict[str, Any]:
    return {
        "topic": "decision_category",
        "state": "unknown",
        "evidence_ids": [],
        "detail": (
            "Decision category was not established from the available evidence "
            "because the {} source {}."
        ).format(source, _failure_reason(status)),
    }


def _accepts_keyword(func: Any, name: str) -> bool:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    parameters = signature.parameters
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


async def _run_sync_call_in_daemon_thread(func: Callable[[], Any]) -> Any:
    """Run a blocking injected client call so it can be abandoned at the deadline."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def _set_result(value: Any) -> None:
        if not future.done():
            future.set_result(value)

    def _set_exception(exc: BaseException) -> None:
        if not future.done():
            future.set_exception(exc)

    def _runner() -> None:
        try:
            result = func()
        except BaseException as exc:  # propagate to the awaiting task
            try:
                loop.call_soon_threadsafe(_set_exception, exc)
            except RuntimeError:
                return
        else:
            try:
                loop.call_soon_threadsafe(_set_result, result)
            except RuntimeError:
                return

    threading.Thread(
        target=_runner, name="afk-investigator-sync-client", daemon=True
    ).start()
    return await future


def _run_coroutine_sync(coro_factory: Callable[[], Any]) -> Any:
    """Run a coroutine from synchronous callers, even inside an active loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    outcome: Dict[str, Any] = {}

    def _runner() -> None:
        try:
            outcome["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # re-raised in caller thread
            outcome["error"] = exc

    thread = threading.Thread(
        target=_runner, name="afk-investigator-sync-service", daemon=True
    )
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


class InvestigationService:
    """Validate input, read Gateway/AWX evidence, then apply deterministic rules."""

    def __init__(
        self,
        gateway_client: GatewayClient,
        awx_client: Optional[AwxClient] = None,
        *,
        deadline_seconds: Optional[float] = None,
        monotonic_clock: Optional[Callable[[], float]] = None,
        budget_factory: Optional[Callable[[], RequestBudget]] = None,
        explanation_generator: Optional[ExplanationGenerator] = None,
        investigation_model: Optional[Any] = None,
        graph_deadline_seconds: Optional[float] = None,
    ) -> None:
        self._gateway_client = gateway_client
        self._awx_client = awx_client
        self._deadline_seconds = (
            normalize_deadline_seconds(deadline_seconds)
            if deadline_seconds is not None
            else deadline_seconds_from_env()
        )
        self._monotonic_clock = monotonic_clock
        self._budget_factory = budget_factory
        self._explanation_generator = explanation_generator
        self._investigation_model = (
            investigation_model
            if investigation_model is not None
            else investigation_model_from_env()
        )
        self._graph_deadline_seconds = (
            normalize_deadline_seconds(
                graph_deadline_seconds, default=DEFAULT_GRAPH_DEADLINE_SECONDS
            )
            if graph_deadline_seconds is not None
            else graph_deadline_seconds_from_env()
        )

    def create_budget(
        self,
        *,
        deadline_seconds: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> RequestBudget:
        """Start one shared request budget (injectable factory/clock for tests)."""
        if (
            self._budget_factory is not None
            and deadline_seconds is None
            and clock is None
        ):
            return self._budget_factory()
        seconds = (
            normalize_deadline_seconds(deadline_seconds)
            if deadline_seconds is not None
            else self._deadline_seconds
        )
        chosen_clock = clock if clock is not None else self._monotonic_clock
        return RequestBudget(seconds, clock=chosen_clock)

    async def _invoke_client(
        self, client: Any, afk_run_id: str, budget: RequestBudget
    ) -> Any:
        async_method = getattr(client, "fetch_run_async", None)
        if callable(async_method) and inspect.iscoroutinefunction(async_method):
            if _accepts_keyword(async_method, "budget"):
                return await async_method(afk_run_id, budget=budget)
            return await async_method(afk_run_id)
        fetch = getattr(client, "fetch_run", None)
        if not callable(fetch):
            raise TypeError("Investigation client has no fetch_run method")
        if inspect.iscoroutinefunction(fetch):
            if _accepts_keyword(fetch, "budget"):
                return await fetch(afk_run_id, budget=budget)
            return await fetch(afk_run_id)
        if _accepts_keyword(fetch, "budget"):
            return await _run_sync_call_in_daemon_thread(
                lambda: fetch(afk_run_id, budget=budget)
            )
        return await _run_sync_call_in_daemon_thread(lambda: fetch(afk_run_id))

    async def _run_source(
        self, source: str, client: Any, afk_run_id: str, budget: RequestBudget
    ) -> Any:
        if budget.expired():
            return _timeout_result(source)
        try:
            return await self._invoke_client(client, afk_run_id, budget)
        except asyncio.CancelledError:
            logger.warning("%s lookup was cancelled at the request deadline", _source_label(source))
            return _timeout_result(source)
        except Exception:
            logger.warning("%s lookup failed unexpectedly", _source_label(source))
            return _unexpected_failure_result(source)

    async def _gather(
        self, afk_run_id: str, budget: RequestBudget
    ) -> List[Any]:
        sources = [("gateway", self._gateway_client)]
        if self._awx_client is not None:
            sources.append(("awx", self._awx_client))

        results: Dict[str, Any] = {}
        tasks: Dict[str, "asyncio.Task[Any]"] = {}
        remaining = budget.remaining_seconds()
        for source, client in sources:
            if remaining <= 0.0:
                results[source] = _timeout_result(source)
            else:
                tasks[source] = asyncio.create_task(
                    self._run_source(source, client, afk_run_id, budget)
                )

        if tasks:
            try:
                done, pending = await asyncio.wait(
                    set(tasks.values()),
                    timeout=budget.remaining_seconds(),
                    return_when=asyncio.ALL_COMPLETED,
                )
            except asyncio.CancelledError:
                for task in tasks.values():
                    task.cancel()
                await asyncio.gather(*tasks.values(), return_exceptions=True)
                raise
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for source, task in tasks.items():
                if task in done:
                    try:
                        results[source] = task.result()
                    except asyncio.CancelledError:
                        results[source] = _timeout_result(source)
                    except Exception:
                        logger.warning(
                            "%s lookup failed unexpectedly", _source_label(source)
                        )
                        results[source] = _unexpected_failure_result(source)
                else:
                    results[source] = _timeout_result(source)
        return [results[source] for source, _ in sources]

    async def _attach_explanation(
        self, response: Dict[str, Any], budget: RequestBudget
    ) -> None:
        generator = self._explanation_generator
        deterministic_snapshot = {
            key: copy.deepcopy(value)
            for key, value in response.items()
            if key != "explanation"
        }
        if generator is None:
            proposal = fallback_explanation("unknown", "not_configured")
        else:
            try:
                proposal = await generator.generate(
                    copy.deepcopy(response), budget=budget
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Explanation generation failed unexpectedly")
                proposal = fallback_explanation("failed", "unexpected_error")
        if not isinstance(proposal, dict):
            proposal = fallback_explanation("failed", "unexpected_error")
        # Defensive invariant: an explanation can never mutate deterministic fields.
        for key, value in deterministic_snapshot.items():
            if response.get(key) != value:
                response[key] = copy.deepcopy(value)
        candidate = dict(response)
        candidate["explanation"] = proposal
        try:
            validate_document(candidate, kind="response")
        except ContractValidationError:
            logger.warning(
                "Explanation output failed contract validation; using structured fallback"
            )
            candidate = dict(response)
            candidate["explanation"] = fallback_explanation(
                "failed", "unexpected_error"
            )
            try:
                validate_document(candidate, kind="response")
            except ContractValidationError:
                candidate = dict(response)
        response.clear()
        response.update(candidate)

    async def investigate_run_with_context(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> InvestigationContext:
        active_budget = budget if budget is not None else self.create_budget()
        evidence: List[Dict[str, Any]] = []
        bindings: List[Dict[str, Any]] = []
        source_states: List[Dict[str, Any]] = []
        uncertainties: List[Dict[str, Any]] = []
        failed_sources: List[tuple] = []
        if self._investigation_model is not None:
            graph = GraphInvestigator(
                self._gateway_client,
                self._awx_client,
                self._investigation_model,
                graph_deadline_seconds=self._graph_deadline_seconds,
            )
            graph_result = await graph.investigate(afk_run_id, active_budget)
            evidence.extend(copy.deepcopy(item) for item in graph_result.evidence)
            bindings.extend(
                copy.deepcopy(item) for item in graph_result.execution_bindings
            )
            source_states.extend(
                copy.deepcopy(item) for item in graph_result.source_states
            )
            uncertainties.extend(
                copy.deepcopy(item) for item in graph_result.uncertainties
            )
            summary = copy.deepcopy(graph_result.summary)
            for state in source_states:
                source = state.get("source")
                status = state.get("status")
                if (
                    source in rules.KNOWN_SOURCES
                    and status in FAILED_SOURCE_STATUSES
                ):
                    failed_sources.append((source, status))
                    uncertainties.append(_evidence_uncertainty(source, status))
        else:
            fetch_results = await self._gather(afk_run_id, active_budget)
            for result in fetch_results:
                evidence.extend(dict(item) for item in result.evidence)
                bindings.extend(dict(item) for item in result.execution_bindings)
                state = dict(result.source_state)
                source_states.append(state)
                uncertainties.extend(dict(item) for item in result.uncertainties)
                source = state.get("source")
                status = state.get("status")
                if source in rules.KNOWN_SOURCES and status in FAILED_SOURCE_STATUSES:
                    failed_sources.append((source, status))
                    uncertainties.append(_evidence_uncertainty(source, status))
            summary = unavailable_summary("not_configured")

        evidence, bindings, uncertainties = bound_evidence(
            evidence, bindings, uncertainties
        )

        if failed_sources:
            preliminary_stage = rules.derive_failure_stage(
                evidence=evidence,
                execution_bindings=bindings,
                source_states=source_states,
                uncertainties=uncertainties,
            )
            preliminary_decision = rules.evaluate(
                evidence=evidence,
                execution_bindings=bindings,
                source_states=source_states,
                uncertainties=uncertainties,
            )
            if preliminary_stage.get("status") != "established":
                for source, status in failed_sources:
                    uncertainties.append(_failure_stage_uncertainty(source, status))
            if preliminary_decision.get("category") in (
                "unknown",
                "insufficient_evidence",
            ):
                for source, status in failed_sources:
                    uncertainties.append(_decision_category_uncertainty(source, status))

        response: Dict[str, Any] = {
            "schema_version": rules.RESPONSE_SCHEMA_VERSION,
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
            "summary": summary,
        }
        try:
            validate_document(response, kind="response")
        except ContractValidationError:
            logger.warning("Constructed investigation response failed contract validation")
            raise
        await self._attach_explanation(response, active_budget)
        return InvestigationContext(response=response, budget=active_budget)

    async def investigate_with_context(
        self, payload: Any, *, budget: Optional[RequestBudget] = None
    ) -> InvestigationContext:
        active_budget = budget if budget is not None else self.create_budget()
        afk_run_id = validate_request_payload(payload)
        return await self.investigate_run_with_context(
            afk_run_id, budget=active_budget
        )

    async def investigate_async(
        self, payload: Any, *, budget: Optional[RequestBudget] = None
    ) -> Dict[str, Any]:
        context = await self.investigate_with_context(payload, budget=budget)
        return context.response

    async def investigate_run_async(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> Dict[str, Any]:
        context = await self.investigate_run_with_context(afk_run_id, budget=budget)
        return context.response

    def investigate(
        self, payload: Any, *, budget: Optional[RequestBudget] = None
    ) -> Dict[str, Any]:
        """Synchronous compatibility wrapper returning the contract response."""
        return _run_coroutine_sync(
            lambda: self.investigate_with_context(payload, budget=budget)
        ).response

    def investigate_run(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> Dict[str, Any]:
        return _run_coroutine_sync(
            lambda: self.investigate_run_with_context(afk_run_id, budget=budget)
        ).response
