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


def _write_casebook(tmp_path, mutate=None, raw_text=None):
    if raw_text is not None:
        path = tmp_path / "casebook.json"
        path.write_text(raw_text, encoding="utf-8")
        return path

    casebook = load_casebook()
    if mutate:
        mutate(casebook)
    path = tmp_path / "casebook.json"
    path.write_text(json.dumps(casebook), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "bad_mode",
    [
        {"not": "hashable"},
        ["nested"],
        17,
        None,
    ],
)
def test_unhashable_or_non_string_failure_modes_are_rejected(tmp_path, bad_mode):
    path = _write_casebook(
        tmp_path,
        lambda book: book["incidents"][0].update({"failure_modes": [bad_mode]}),
    )

    with pytest.raises(ValueError, match="failure_modes must be an array of strings"):
        load_casebook(path)


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:secret@example.com/report",
        "https://example.com:bad/report",
        "//example.com/report",
        "https://",
    ],
)
def test_malformed_or_credential_bearing_source_urls_are_rejected(tmp_path, bad_url):
    path = _write_casebook(
        tmp_path,
        lambda book: book["incidents"][0]["sources"][0].update({"url": bad_url}),
    )

    with pytest.raises(ValueError, match="URL"):
        load_casebook(path)


def test_incident_dates_must_be_timezone_aware_and_ordered(tmp_path):
    naive = _write_casebook(
        tmp_path,
        lambda book: book["incidents"][0].update({"start": "2026-11-12T11:20:00"}),
    )
    with pytest.raises(ValueError, match="timezone offset"):
        load_casebook(naive)

    reversed_dates = _write_casebook(
        tmp_path,
        lambda book: book["incidents"][0].update(
            {
                "start": "2026-11-13T11:10:00-05:00",
                "end": "2026-11-12T11:20:00-05:00",
            }
        ),
    )
    with pytest.raises(ValueError, match="must not precede"):
        load_casebook(reversed_dates)


def test_duplicate_json_object_keys_are_rejected(tmp_path):
    path = _write_casebook(
        tmp_path,
        raw_text='{"schema_version":"1.0","schema_version":"1.0","incidents":[]}',
    )
    with pytest.raises(ValueError, match="duplicate JSON object key"):
        load_casebook(path)


def test_casebook_file_size_is_bounded(tmp_path, monkeypatch):
    path = _write_casebook(tmp_path)
    monkeypatch.setattr("safe_break.MAX_CASEBOOK_BYTES", 8)

    with pytest.raises(ValueError, match="size limit"):
        load_casebook(path)


def test_symlinked_casebook_is_rejected(tmp_path):
    target = tmp_path / "target.json"
    target.write_text(
        json.dumps({"schema_version": "1.0", "incidents": []}),
        encoding="utf-8",
    )
    link = tmp_path / "link.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    with pytest.raises(ValueError, match="symbolic link"):
        load_casebook(link)


def test_build_report_rejects_malformed_casebook_input():
    with pytest.raises(ValueError, match="incidents array"):
        build_report({"incidents": None})
