"""Offline incident casebook and resilience-control recommendations.

Safe-Break records sourced incidents and maps documented failure modes to
human-reviewable engineering controls. It does not probe or modify production
systems and does not infer root cause from correlation.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_CASEBOOK = Path(__file__).resolve().parent / "data" / "incidents.json"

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


def load_casebook(path: Path = DEFAULT_CASEBOOK) -> dict[str, Any]:
    """Load and structurally validate the incident casebook."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != "1.0":
        raise ValueError("casebook must be a schema_version 1.0 JSON object")
    incidents = raw.get("incidents")
    if not isinstance(incidents, list):
        raise ValueError("casebook incidents must be an array")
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
        incident_id = incident["id"]
        if not isinstance(incident_id, str) or not incident_id.strip():
            raise ValueError(f"incident {index} has an invalid id")
        if incident_id in identifiers:
            raise ValueError(f"duplicate incident id: {incident_id}")
        identifiers.add(incident_id)
        if not isinstance(incident["services"], list) or not incident["services"]:
            raise ValueError(f"{incident_id}: services must be a non-empty array")
        if not isinstance(incident["failure_modes"], list):
            raise ValueError(f"{incident_id}: failure_modes must be an array")
        unknown_modes = set(incident["failure_modes"]) - CONTROL_LIBRARY.keys()
        if unknown_modes:
            raise ValueError(
                f"{incident_id}: unknown failure modes: {', '.join(sorted(unknown_modes))}"
            )
        if not isinstance(incident["failure_chain"], list) or not incident["failure_chain"]:
            raise ValueError(f"{incident_id}: failure_chain must be a non-empty array")
        if not isinstance(incident["sources"], list) or not incident["sources"]:
            raise ValueError(f"{incident_id}: at least one source is required")
        for source in incident["sources"]:
            url = source.get("url") if isinstance(source, dict) else None
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise ValueError(f"{incident_id}: every source needs an HTTP(S) URL")
    return raw


def recommend_controls(incident: dict[str, Any]) -> dict[str, list[str]]:
    """Return controls keyed by observed failure mode."""
    modes = incident.get("failure_modes")
    if not isinstance(modes, list):
        raise ValueError("incident failure_modes must be a list")
    if not all(isinstance(mode, str) and mode.strip() for mode in modes):
        raise ValueError("failure_modes must contain non-empty strings")
    unknown = set(modes) - CONTROL_LIBRARY.keys()
    if unknown:
        raise ValueError(f"unknown failure modes: {', '.join(sorted(unknown))}")
    return {mode: list(CONTROL_LIBRARY[mode]) for mode in modes}


def build_report(casebook: dict[str, Any]) -> dict[str, Any]:
    """Produce an auditable summary; unknown customer impact remains unknown."""
    reports = []
    for incident in casebook["incidents"]:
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


ENVELOPE_SCHEMA = "defense_envelope/v1"


def compute_envelope_digest(payload: dict[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of an envelope without `sha256`."""
    body = {key: value for key, value in payload.items() if key != "sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_envelope(envelope: dict[str, Any]) -> tuple[bool, str]:
    """Verify required fields and SHA-256 digest of a `defense_envelope/v1`."""
    if not isinstance(envelope, dict) or envelope.get("schema") != ENVELOPE_SCHEMA:
        return False, "not a defense_envelope/v1 object"
    if envelope.get("sha256") != compute_envelope_digest(envelope):
        return False, "SHA-256 digest mismatch"
    return True, "verified"


def assess_defense_envelopes(
    envelopes: list[dict[str, Any]],
    casebook: dict[str, Any] | None = None,
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Map Layer 1-4 defense_envelope/v1 inputs into Safe-Break resilience controls."""
    active_casebook = casebook or load_casebook()
    modes: list[str] = []
    verified_sources: list[str] = []
    tampered_sources: list[str] = []

    for env in envelopes:
        source = str(env.get("source", "unknown")).lower() if isinstance(env, dict) else "unknown"
        valid, _ = verify_envelope(env)
        if not valid:
            tampered_sources.append(source)
            modes.append("health_check_blind_spot")
            continue
        verified_sources.append(source)
        has_findings = bool(env.get("findings")) or env.get("status") == "alert"
        if not has_findings:
            continue
        if source == "langfix":
            modes.append("latent_software_defect")
        elif source == "cyberradar":
            modes.append("dependency_failover")
        elif source == "attackwatch":
            modes.extend(["retry_storm", "health_check_blind_spot"])
        elif source == "cryspike":
            modes.append("capacity_loss")
        else:
            modes.append("health_check_blind_spot")

    if not modes:
        modes.append("health_check_blind_spot")
    unique_modes = list(dict.fromkeys(modes))

    findings: list[dict[str, Any]] = []
    for mode in unique_modes:
        related_incidents = [
            inc["id"]
            for inc in active_casebook.get("incidents", [])
            if mode in inc.get("failure_modes", [])
        ]
        findings.append(
            {
                "failure_mode": mode,
                "severity": "high" if tampered_sources else "info",
                "controls": list(CONTROL_LIBRARY[mode]),
                "related_incidents": related_incidents,
            }
        )

    penalty = len(tampered_sources) * 35 + max(0, len(unique_modes) - 1) * 10
    score = max(0, 100 - min(100, penalty))
    timestamp = generated_at or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    envelope: dict[str, Any] = {
        "schema": ENVELOPE_SCHEMA,
        "source": "safe-break",
        "generated_at": timestamp,
        "status": "alert" if tampered_sources else "ok",
        "score": score,
        "findings": findings,
        "metrics": {
            "envelopes_ingested": len(envelopes),
            "verified_sources": verified_sources,
            "tampered_sources": tampered_sources,
            "mapped_failure_modes": len(unique_modes),
        },
    }
    envelope["sha256"] = compute_envelope_digest(envelope)
    return envelope


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe-Break outage casebook & resilience engine")
    parser.add_argument("--casebook", type=Path, default=DEFAULT_CASEBOOK)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list incident identifiers and organizations")
    sub.add_parser("report", help="show failure chains and resilience controls")
    assess_parser = sub.add_parser(
        "assess",
        help="map defense_envelope/v1 reports into SHA-256 signed resilience controls",
    )
    assess_parser.add_argument(
        "--input",
        action="append",
        dest="inputs",
        type=Path,
        default=[],
        help="Path to an upstream defense_envelope/v1 JSON (repeatable)",
    )
    assess_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output path for the Safe-Break defense_envelope/v1 JSON",
    )
    args = parser.parse_args(argv)
    try:
        casebook = load_casebook(args.casebook)
        if args.command == "list":
            result: Any = [
                {"id": item["id"], "organization": item["organization"], "services": item["services"]}
                for item in casebook["incidents"]
            ]
        elif args.command == "report":
            result = build_report(casebook)
        else:
            envelopes = [json.loads(p.read_text(encoding="utf-8")) for p in args.inputs]
            result = assess_defense_envelopes(envelopes, casebook)
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                return 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"safe-break: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
