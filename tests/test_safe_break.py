"""Tests for Safe-Break incident evidence and control recommendations."""

from __future__ import annotations

import json

import pytest

from safe_break import build_report, load_casebook, recommend_controls


def test_casebook_loads_sourced_microsoft_outage_record():
    casebook = load_casebook()
    assert casebook["incidents"]
    record = casebook["incidents"][0]
    assert record["organization"] == "Microsoft"
    assert record["impact"]["customer_count"] is None
    assert record["sources"]


def test_outage_report_maps_capacity_failover_and_backlog_to_controls():
    casebook = load_casebook()
    report = build_report(casebook)
    controls = report["incidents"][0]["controls_by_failure_mode"]

    assert "reserve headroom and explicit overload thresholds" in controls["capacity_loss"]
    assert "capacity-aware failover rather than unconditional traffic redirection" in controls["dependency_failover"]
    assert "rate-controlled backlog draining after restoration" in controls["recovery_backlog"]


def test_unknown_failure_mode_is_rejected():
    with pytest.raises(ValueError, match="unknown failure modes"):
        recommend_controls({"failure_modes": ["magic_root_cause"]})


def test_duplicate_incident_ids_are_rejected(tmp_path):
    source = load_casebook()
    source["incidents"].append(source["incidents"][0])
    path = tmp_path / "duplicates.json"
    path.write_text(json.dumps(source), encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate incident id"):
        load_casebook(path)


def test_source_url_is_required(tmp_path):
    source = load_casebook()
    source["incidents"][0]["sources"][0]["url"] = "file:///etc/passwd"
    path = tmp_path / "bad-url.json"
    path.write_text(json.dumps(source), encoding="utf-8")

    with pytest.raises(ValueError, match="HTTP"):
        load_casebook(path)


def test_non_string_failure_mode_is_rejected():
    with pytest.raises(ValueError, match="non-empty strings"):
        recommend_controls({"failure_modes": [{"bad": "type"}]})


def test_assess_defense_envelopes_maps_all_four_layers_and_seals_sha256(tmp_path):
    from safe_break import ENVELOPE_SCHEMA, assess_defense_envelopes, compute_envelope_digest, main

    def make_env(source: str, status: str, findings: list[dict]) -> dict:
        doc = {
            "schema": ENVELOPE_SCHEMA,
            "source": source,
            "generated_at": "2027-01-02T00:00:00Z",
            "status": status,
            "score": 70,
            "findings": findings,
            "metrics": {},
        }
        doc["sha256"] = compute_envelope_digest(doc)
        return doc

    envs = [
        make_env("langfix", "alert", [{"cwe": "CWE-78"}]),
        make_env("cyberradar", "alert", [{"cve": "CVE-2026-0001"}]),
        make_env("attackwatch", "alert", [{"rule": "ssh_bruteforce"}]),
        make_env("cryspike", "alert", [{"gpu_index": 0}]),
    ]
    result = assess_defense_envelopes(envs)
    modes = {item["failure_mode"] for item in result["findings"]}
    assert result["schema"] == ENVELOPE_SCHEMA
    assert result["source"] == "safe-break"
    assert {"latent_software_defect", "dependency_failover", "retry_storm", "capacity_loss"}.issubset(modes)
    assert result["sha256"] == compute_envelope_digest(result)

    env_file = tmp_path / "langfix.json"
    out_file = tmp_path / "safebreak-envelope.json"
    env_file.write_text(json.dumps(envs[0]), encoding="utf-8")
    assert main(["assess", "--input", str(env_file), "--out", str(out_file)]) == 0
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["sha256"] == compute_envelope_digest(written)

