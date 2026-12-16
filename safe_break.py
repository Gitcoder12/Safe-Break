"""Offline incident casebook and resilience-control recommendations.

Safe-Break records sourced incidents and maps documented failure modes to
human-reviewable engineering controls. It does not probe or modify production
systems and does not infer root cause from correlation.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_CASEBOOK = Path(__file__).resolve().parent / "data" / "incidents.json"
MAX_CASEBOOK_BYTES = 5 * 1024 * 1024
MAX_INCIDENTS = 500
MAX_SOURCES_PER_INCIDENT = 30
MAX_TEXT_LENGTH = 20_000

CONTROL_LIBRARY: dict[str, tuple[str, ...]] = {
    "latent_software_defect": (
        "representative load tests across hardware and traffic profiles",
        "staged canary releases with automatic rollback criteria",
        "feature flags and versioned configuration",
        "change-to-impact correlation in incident telemetry",
    ),
    "dependency_failover": (
        "failure-domain-aware routing across independent dependencies",
        "capacity-aware failover rather than unconditional traffic redirection",
        "chaos exercises for simultaneous dependency and capacity loss",
    ),
    "capacity_loss": (
        "reserve headroom and explicit overload thresholds",
        "bounded queues, backpressure and load shedding",
        "capacity alarms that include unavailable infrastructure, not only active traffic",
    ),
    "retry_storm": (
        "exponential backoff with jitter and a strict retry budget",
        "idempotency keys for retried operations",
        "circuit breakers and bounded concurrency",
    ),
    "recovery_backlog": (
        "rate-controlled backlog draining after restoration",
        "recovery load tests with realistic queued traffic",
        "separate recovery capacity from steady-state capacity",
    ),
    "health_check_blind_spot": (
        "independent synthetic health checks",
        "health probes that exercise real user paths and dependencies",
        "cross-region agreement checks with stale-signal detection",
    ),
}


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _non_empty_text(value: Any, label: str, max_length: int = MAX_TEXT_LENGTH) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > max_length:
        raise ValueError(f"{label} exceeds the {max_length:,}-character limit")
    return value.strip()


def _parse_datetime(value: Any, label: str) -> datetime:
    text = _non_empty_text(value, label, 128)
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid ISO-8601 datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must include a timezone offset")
    return parsed


def _validate_source(source: Any, incident_id: str, index: int) -> None:
    label = f"{incident_id}: source {index}"
    if not isinstance(source, dict):
        raise ValueError(f"{label} must be an object")

    publisher = _non_empty_text(source.get("publisher"), f"{label} publisher", 200)
    published = _non_empty_text(source.get("published"), f"{label} published", 32)
    try:
        date.fromisoformat(published)
    except ValueError as exc:
        raise ValueError(f"{label} published must be an ISO date (YYYY-MM-DD)") from exc

    raw_url = _non_empty_text(source.get("url"), f"{label} URL", 2_048)
    try:
        parsed = urlsplit(raw_url)
        hostname = parsed.hostname
        parsed.port  # Force urllib to validate malformed ports.
    except ValueError as exc:
        raise ValueError(f"{label} URL is malformed") from exc

    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or any(ord(character) < 0x20 for character in raw_url)
    ):
        raise ValueError(f"{label} URL must be an absolute HTTP(S) URL without credentials")

    _ = publisher  # Explicitly validated for clarity.


def load_casebook(path: Path = DEFAULT_CASEBOOK) -> dict[str, Any]:
    """Load and structurally validate the incident casebook."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError("casebook path must not be a symbolic link")
    if not path.is_file():
        raise ValueError(f"casebook file does not exist: {path}")
    if path.stat().st_size > MAX_CASEBOOK_BYTES:
        raise ValueError(
            f"casebook exceeds the {MAX_CASEBOOK_BYTES // (1024 * 1024)} MB size limit"
        )

    text = path.read_text(encoding="utf-8")
    raw = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
    if not isinstance(raw, dict) or raw.get("schema_version") != "1.0":
        raise ValueError("casebook must be a schema_version 1.0 JSON object")

    incidents = raw.get("incidents")
    if not isinstance(incidents, list):
        raise ValueError("casebook incidents must be an array")
    if len(incidents) > MAX_INCIDENTS:
        raise ValueError(f"casebook exceeds the {MAX_INCIDENTS}-incident limit")

    identifiers: set[str] = set()
    for index, incident in enumerate(incidents):
        if not isinstance(incident, dict):
            raise ValueError(f"incident {index} must be an object")

        required = (
            "id", "organization", "services", "start", "end",
            "failure_modes", "failure_chain", "sources", "evidence_status",
        )
        missing = [field for field in required if field not in incident]
        if missing:
            raise ValueError(f"incident {index} is missing: {', '.join(missing)}")

        incident_id = _non_empty_text(incident["id"], f"incident {index} id", 200)
        if incident_id in identifiers:
            raise ValueError(f"duplicate incident id: {incident_id}")
        identifiers.add(incident_id)

        _non_empty_text(incident["organization"], f"{incident_id} organization", 300)
        _non_empty_text(incident["evidence_status"], f"{incident_id} evidence_status", 200)

        services = incident["services"]
        if (
            not isinstance(services, list)
            or not services
            or any(not isinstance(service, str) or not service.strip() for service in services)
        ):
            raise ValueError(f"{incident_id}: services must be a non-empty array of strings")

        failure_modes = incident["failure_modes"]
        if (
            not isinstance(failure_modes, list)
            or any(not isinstance(mode, str) or not mode.strip() for mode in failure_modes)
        ):
            raise ValueError(f"{incident_id}: failure_modes must be an array of strings")
        if len(set(failure_modes)) != len(failure_modes):
            raise ValueError(f"{incident_id}: duplicate failure modes are not allowed")
        unknown_modes = set(failure_modes) - CONTROL_LIBRARY.keys()
        if unknown_modes:
            raise ValueError(
                f"{incident_id}: unknown failure modes: {', '.join(sorted(unknown_modes))}"
            )

        failure_chain = incident["failure_chain"]
        if (
            not isinstance(failure_chain, list)
            or not failure_chain
            or any(not isinstance(item, str) or not item.strip() for item in failure_chain)
        ):
            raise ValueError(f"{incident_id}: failure_chain must be a non-empty array of strings")

        start = _parse_datetime(incident["start"], f"{incident_id} start")
        end = _parse_datetime(incident["end"], f"{incident_id} end")
        if end < start:
            raise ValueError(f"{incident_id}: end datetime must not precede start datetime")

        sources = incident["sources"]
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"{incident_id}: at least one source is required")
        if len(sources) > MAX_SOURCES_PER_INCIDENT:
            raise ValueError(
                f"{incident_id}: source count exceeds {MAX_SOURCES_PER_INCIDENT}"
            )
        for source_index, source in enumerate(sources):
            _validate_source(source, incident_id, source_index)

    return raw


def recommend_controls(incident: dict[str, Any]) -> dict[str, list[str]]:
    """Return controls keyed by observed failure mode."""
    modes = incident.get("failure_modes")
    if (
        not isinstance(modes, list)
        or any(not isinstance(mode, str) or not mode.strip() for mode in modes)
    ):
        raise ValueError("incident failure_modes must be a list of strings")
    unknown = set(modes) - CONTROL_LIBRARY.keys()
    if unknown:
        raise ValueError(f"unknown failure modes: {', '.join(sorted(unknown))}")
    return {mode: list(CONTROL_LIBRARY[mode]) for mode in modes}


def build_report(casebook: dict[str, Any]) -> dict[str, Any]:
    """Produce an auditable summary; unknown customer impact remains unknown."""
    if not isinstance(casebook, dict) or not isinstance(casebook.get("incidents"), list):
        raise ValueError("casebook must contain an incidents array")
    reports = []
    for incident in casebook["incidents"]:
        if not isinstance(incident, dict):
            raise ValueError("every incident in the report must be an object")
        reports.append(
            {
                "id": incident["id"],
                "organization": incident["organization"],
                "services": incident["services"],
                "evidence_status": incident["evidence_status"],
                "failure_chain": incident["failure_chain"],
                "controls_by_failure_mode": recommend_controls(incident),
                "impact": incident.get("impact", {"customer_count": None}),
                "source_urls": [source["url"] for source in incident["sources"]],
                "interpretation": (
                    "Engineering controls are candidate mitigations. Validate them against "
                    "the target service architecture and test them before production use."
                ),
            }
        )
    return {"incident_count": len(reports), "incidents": reports}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe-Break outage casebook")
    parser.add_argument("--casebook", type=Path, default=DEFAULT_CASEBOOK)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list incident identifiers and organizations")
    sub.add_parser("report", help="show failure chains and resilience controls")
    args = parser.parse_args(argv)
    try:
        casebook = load_casebook(args.casebook)
        if args.command == "list":
            result = [
                {"id": item["id"], "organization": item["organization"], "services": item["services"]}
                for item in casebook["incidents"]
            ]
        else:
            result = build_report(casebook)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"safe-break: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
