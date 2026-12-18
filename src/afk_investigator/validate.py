"""Schema and semantic validation for the AFK investigation JSON contract."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

import jsonschema
from jsonschema import FormatChecker

from . import rules

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"
SCHEMA_PATH = SCHEMA_DIR / "contract-1.0.schema.json"
SCHEMA_PATHS: Dict[str, Path] = {
    "1.0": SCHEMA_DIR / "contract-1.0.schema.json",
    "1.1": SCHEMA_DIR / "contract-1.1.schema.json",
}
SCHEMA_KINDS = ("request", "response", "error")
RESPONSE_SCHEMA_VERSIONS = ("1.0", "1.1")
_RFC3339_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


def _is_rfc3339_datetime(value: Any) -> bool:
    if not isinstance(value, str) or not _RFC3339_PATTERN.match(value):
        return False
    normalized = value[:-1] + "+00:00" if value[-1] in ("Z", "z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _is_uri(value: Any) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    parsed = urlparse(value)
    if not parsed.scheme:
        return False
    if parsed.scheme in ("http", "https", "ftp"):
        return bool(parsed.netloc)
    return bool(parsed.netloc or parsed.path)


class ContractValidationError(ValueError):
    """Raised when a JSON document violates the versioned investigation contract."""

    def __init__(self, errors: List[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


@lru_cache(maxsize=2)
def load_contract_schema(version: str = "1.0") -> Dict[str, Any]:
    path = SCHEMA_PATHS.get(version)
    if path is None:
        raise ValueError("Unknown contract schema version: {!r}".format(version))
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _schema_version_for(document: Any, kind: str) -> Optional[str]:
    if kind in ("request", "error"):
        return "1.0"
    if kind == "response":
        version = document.get("schema_version") if isinstance(document, dict) else None
        if version in RESPONSE_SCHEMA_VERSIONS:
            return version
    return None


def _validator_for_kind(kind: str, version: str = "1.0") -> Any:
    if kind not in SCHEMA_KINDS:
        raise ValueError("Unknown contract schema kind: {!r}".format(kind))
    schema = load_contract_schema(version)
    wrapper = {
        "$schema": schema.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "$id": "{}#/{}".format(schema.get("$id", "urn:afk-investigator:contract:" + version), kind),
        "$defs": schema["$defs"],
        "$ref": "#/$defs/{}".format(kind),
    }
    validator_cls = jsonschema.validators.validator_for(wrapper)
    return validator_cls(wrapper, format_checker=FormatChecker())


def detect_kind(document: Any) -> Optional[str]:
    if not isinstance(document, dict):
        return None
    if "error" in document:
        return "error"
    if "schema_version" in document and "evidence" in document:
        return "response"
    if (
        "afk_run_id" in document
        and "schema_version" not in document
        and "evidence" not in document
    ):
        return "request"
    return None


def _schema_errors(document: Any, kind: str, version: str = "1.0") -> List[str]:
    validator = _validator_for_kind(kind, version)
    errors: List[str] = []
    for error in validator.iter_errors(document):
        path = "/".join(str(part) for part in error.absolute_path) or "<root>"
        errors.append("schema {}: {}: {}".format(kind, path, error.message))
    return sorted(errors)


def _semantic_errors(document: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    evidence = document.get("evidence", [])
    bindings = document.get("execution_bindings", [])
    source_states = document.get("source_states", [])
    uncertainties = document.get("uncertainties", [])
    run_id = document.get("afk_run_id")

    seen_evidence = set()
    for index, item in enumerate(evidence):
        evidence_id = item.get("evidence_id")
        if evidence_id in seen_evidence:
            errors.append("semantic: duplicate evidence_id {!r}".format(evidence_id))
        seen_evidence.add(evidence_id)
        identity = item.get("identity", {})
        if identity.get("afk_run_id") != run_id:
            errors.append(
                "semantic: evidence[{}].identity.afk_run_id does not match response afk_run_id".format(
                    index
                )
            )
        if not _is_rfc3339_datetime(item.get("observed_at")):
            errors.append(
                "semantic: evidence[{}].observed_at is not an RFC 3339 date-time".format(index)
            )
        if not _is_uri(item.get("source_link")):
            errors.append("semantic: evidence[{}].source_link is not a URI".format(index))

    seen_bindings = set()
    for index, item in enumerate(bindings):
        binding_id = item.get("binding_id")
        if binding_id in seen_bindings:
            errors.append("semantic: duplicate binding_id {!r}".format(binding_id))
        seen_bindings.add(binding_id)
        if item.get("afk_run_id") != run_id:
            errors.append(
                "semantic: execution_bindings[{}].afk_run_id does not match response afk_run_id".format(
                    index
                )
            )
        if item.get("source_link") is not None and not _is_uri(item.get("source_link")):
            errors.append(
                "semantic: execution_bindings[{}].source_link is not a URI".format(index)
            )
        for ref in item.get("evidence_ids", []):
            if ref not in seen_evidence:
                errors.append(
                    "semantic: execution_bindings[{}] references unknown evidence_id {!r}".format(
                        index, ref
                    )
                )

    seen_sources = set()
    for index, item in enumerate(source_states):
        source = item.get("source")
        if source in seen_sources:
            errors.append(
                "semantic: source_states[{}] duplicates source {!r}".format(index, source)
            )
        seen_sources.add(source)

    for index, item in enumerate(uncertainties):
        for ref in item.get("evidence_ids", []):
            if ref not in seen_evidence:
                errors.append(
                    "semantic: uncertainties[{}] references unknown evidence_id {!r}".format(
                        index, ref
                    )
                )

    failure_stage = document.get("failure_stage", {})
    for ref in failure_stage.get("evidence_ids", []):
        if ref not in seen_evidence:
            errors.append(
                "semantic: failure_stage references unknown evidence_id {!r}".format(ref)
            )
    decision = document.get("decision", {})
    for ref in decision.get("basis_evidence_ids", []):
        if ref not in seen_evidence:
            errors.append(
                "semantic: decision.basis_evidence_ids references unknown evidence_id {!r}".format(
                    ref
                )
            )

    expected_decision = rules.evaluate(
        evidence=evidence,
        execution_bindings=bindings,
        source_states=source_states,
        uncertainties=uncertainties,
    )
    if decision != expected_decision:
        errors.append(
            "semantic: decision does not match deterministic rule evaluation "
            "(expected category {!r}, action {!r}, rule {!r})".format(
                expected_decision.get("category"),
                expected_decision.get("recommended_action"),
                expected_decision.get("rule_id"),
            )
        )
    expected_stage = rules.derive_failure_stage(
        evidence=evidence,
        execution_bindings=bindings,
        source_states=source_states,
        uncertainties=uncertainties,
    )
    if failure_stage != expected_stage:
        errors.append(
            "semantic: failure_stage does not match deterministic derivation (expected {!r})".format(
                expected_stage
            )
        )

    summary = document.get("summary")
    if isinstance(summary, dict):
        for index, finding in enumerate(summary.get("findings", []) or []):
            if not isinstance(finding, dict):
                continue
            for ref in finding.get("evidence_ids", []) or []:
                if ref not in seen_evidence:
                    errors.append(
                        "semantic: summary.findings[{}] references unknown evidence_id {!r}".format(
                            index, ref
                        )
                    )
        for index, hypothesis in enumerate(summary.get("hypotheses", []) or []):
            if isinstance(hypothesis, dict) and hypothesis.get("confirmed") is not False:
                errors.append(
                    "semantic: summary.hypotheses[{}].confirmed must be false".format(
                        index
                    )
                )
    return errors


def validation_errors(document: Any, kind: Optional[str] = None) -> List[str]:
    """Return every contract violation for a document (empty means valid)."""
    selected_kind = kind or detect_kind(document)
    if selected_kind is None:
        return [
            "contract: cannot determine document kind (expected request, response or error)"
        ]
    if selected_kind not in SCHEMA_KINDS:
        return ["contract: unknown document kind {!r}".format(selected_kind)]
    version = _schema_version_for(document, selected_kind)
    if version is None:
        return [
            "contract: unsupported response schema_version {!r} (expected one of {})".format(
                document.get("schema_version") if isinstance(document, dict) else None,
                ", ".join(RESPONSE_SCHEMA_VERSIONS),
            )
        ]
    errors = _schema_errors(document, selected_kind, version)
    if errors:
        return errors
    if selected_kind == "response":
        errors.extend(_semantic_errors(document))
    return errors


def validate_document(document: Any, kind: Optional[str] = None) -> str:
    """Validate a document and return its kind, raising on any violation."""
    selected_kind = kind or detect_kind(document)
    if selected_kind is None:
        raise ContractValidationError(
            ["contract: cannot determine document kind (expected request, response or error)"]
        )
    errors = validation_errors(document, selected_kind)
    if errors:
        raise ContractValidationError(errors)
    return selected_kind


def _collect_json_files(paths: Sequence[str]) -> List[Path]:
    files: List[Path] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_dir():
            files.extend(sorted(item for item in path.rglob("*.json") if item.is_file()))
        else:
            files.append(path)
    return files


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m afk_investigator.validate",
        description="Validate AFK investigation JSON documents against contract 1.0/1.1.",
    )
    parser.add_argument(
        "files",
        nargs="+",
        help="JSON files or directories containing JSON files to validate",
    )
    parser.add_argument(
        "--kind",
        choices=SCHEMA_KINDS,
        default=None,
        help="Explicit document kind; auto-detected from top-level shape when omitted",
    )
    args = parser.parse_args(argv)
    files = _collect_json_files(args.files)
    if not files:
        print("ERROR no JSON files found", file=sys.stderr)
        return 1

    invalid = 0
    for path in files:
        try:
            with path.open("r", encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, ValueError) as exc:
            invalid += 1
            print("INVALID {}: cannot read JSON: {}".format(path, exc))
            continue
        try:
            validated_kind = validate_document(document, kind=args.kind)
            print("OK {} ({})".format(path, validated_kind))
        except ContractValidationError as exc:
            invalid += 1
            print("INVALID {}:".format(path))
            for error in exc.errors:
                print("  - {}".format(error))
    return 1 if invalid else 0


if __name__ == "__main__":
    raise SystemExit(main())
