"""Web follow-up queue: eligibility, priority buckets and package formats (synthetic)."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

from muse_handoff import build_bulk_queue as q
from muse_handoff import web_followup as wf


def write_csv(path, cols, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow({c: row.get(c, "") for c in cols})


def readiness(**kw):
    base = wf.normalize_readiness({
        "subject_type": "church", "subject_id": "1", "in_scope": True,
        "ready": False, "verified_active": True, "muse_status": "active",
        "address_displayable": True, "address_is_worship_location": "yes",
        "address_source_type": "own_site", "service_displayable": True,
        "service_source_type": "own_site", "website_verified": True,
        "phone_displayable": True, "phone_source_type": "own_site",
        "fb_page_linkable": False, "fb_page_fresh": False, "coords_ok": True,
        "pin_ok": True, "reviewed_hold": False, "is_new_congregation": True,
        "duplicate_or_match": False, "call_first_note_blocked": False,
        "call_first_pre2023_stale": False, "call_first_live_verified": False,
    })
    base.update(kw)
    return base


def seed_row(**kw):
    base = {"church_id": "1", "status": "active", "last_pass": "WP0001",
            "source_file": "results_WP0001.csv", "current_name": "Church One",
            "city": "Metro City", "state": "CA", "street_address": "1 Main St",
            "official_url": "https://one.example", "phone": "555-0100",
            "status_source_type": "own_site", "address_source_type": "own_site",
            "service_source_type": "own_site", "phone_source_type": "own_site",
            "service_times_verbatim": "Sun 10:00", "service_languages": "English",
            "address_is_worship_location": "yes"}
    base.update(kw)
    return base


def make_seeds(tmp_path, results, candidates=(), checks=(), notes=None):
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    write_csv(seeds / "muse_results.csv",
              ["church_id", "status", "last_pass", "source_file", "current_name", "city", "state",
               "street_address", "official_url", "facebook_page_url", "address_source_url", "phone",
               "status_source_type", "address_source_type", "service_source_type", "phone_source_type",
               "service_times_verbatim", "service_languages", "address_is_worship_location",
               "checked_at", "status_checked_at", "address_checked_at", "service_checked_at",
               "call_first_note_blocked", "call_first_pre2023_stale"],
              results)
    write_csv(seeds / "muse_candidates.csv",
              ["candidate_id", "candidate_name", "task", "status", "last_pass", "source_file",
               "city", "state", "street_address", "official_url", "facebook_page_url", "phone",
               "status_source_type", "address_source_type", "service_source_type", "phone_source_type",
               "service_languages"],
              candidates)
    write_csv(seeds / "source_checks.csv",
              ["subject_type", "subject_id", "fact_group", "verdict", "http_status",
               "match_mode", "checked_at", "carried_over"],
              checks)
    returns = tmp_path / "returns"
    returns.mkdir()
    for source, cols, rows in notes or []:
        write_csv(returns / source, cols, rows)
    metro = tmp_path / "metro.json"
    metro.write_text('{"metros": []}', encoding="utf-8")
    return seeds, returns, metro


def test_queued_subjects_includes_service_and_worship_inputs(tmp_path, monkeypatch):
    outbox = tmp_path / "outbox"
    write_csv(outbox / "WP-0001" / "verify_input.csv", ["church_id"], [{"church_id": "1"}])
    write_csv(outbox / "WP-0002" / "service_fix_input.csv", ["subject_id"], [{"subject_id": "2"}])
    write_csv(outbox / "WP-0003" / "worship_location_input.csv", ["subject_id"], [{"subject_id": "3"}])
    status = {
        "WP-0001": {"state": "ingested"},
        "WP-0002": {"state": "started"},
        "WP-0003": {"state": "queued"},
    }
    monkeypatch.setenv("CHURCHMAP_REGISTRY_DIR", str(tmp_path / "registry"))
    assert q.queued_subjects(outbox, status) == {"2", "3"}


def test_followup_eligibility_and_priority_buckets(tmp_path, monkeypatch):
    results = [
        seed_row(church_id="1", last_pass="WP0001"),  # old proof, worship-only visit gap
        seed_row(church_id="2", last_pass="WP0010", source_file="results_WP0010.csv"),  # recent clean answer -> excluded
        seed_row(church_id="3", last_pass="WP0010", source_file="results_WP0010.csv"),  # recent source-check CN -> call-first service
        seed_row(church_id="4", last_pass="WP0010", source_file="results_WP0010.csv"),  # recent notes CN -> visit contact gap
        seed_row(church_id="5", last_pass="WP0001", status="active"),  # old proof but ready
        seed_row(church_id="6", last_pass="WP0001"),  # open package -> excluded
    ]
    candidates = [
        {"candidate_id": "C1", "candidate_name": "Cand One", "task": "WP0001",
         "status": "active", "last_pass": "WP0001", "source_file": "new_candidates_WP0001.csv",
         "city": "Metro City", "state": "CA", "official_url": "https://c1.example"},
        {"candidate_id": "C2", "candidate_name": "Cand Two", "task": "WP0010",
         "status": "unresolved", "last_pass": "WP0010", "source_file": "new_candidates_WP0010.csv",
         "city": "Metro City", "state": "CA", "official_url": "https://c2.example"},
    ]
    checks = [
        {"subject_type": "church", "subject_id": "3", "fact_group": "service",
         "verdict": "fetch_failed", "checked_at": "2026-12-20"},
        {"subject_type": "candidate", "subject_id": "C2", "fact_group": "status",
         "verdict": "fetch_failed", "checked_at": "2026-12-20"},
    ]
    notes = [
        ("results_WP0010.csv", ["church_id", "notes"], [
            {"church_id": "4", "notes": "Own site could not be opened: firewall blocked."},
        ]),
        ("results_WP0001.csv", ["church_id", "notes"], [
            {"church_id": "1", "notes": "No dated activity; old."},
            {"church_id": "5", "notes": "Old proof."},
            {"church_id": "6", "notes": "Open."},
        ]),
    ]
    seeds, returns, metro = make_seeds(tmp_path, results, candidates, checks, notes)
    monkeypatch.setattr(q, "METRO_SEED", str(metro))
    status = {
        "WP-0001": {"state": "ingested", "delivered_at": "2026-10-21T12:00:00Z"},
        "WP-0010": {"state": "ingested", "delivered_at": "2026-12-20T12:00:00Z"},
    }
    outbox = tmp_path / "outbox"
    write_csv(outbox / "WP-1360" / "verify_input.csv", ["church_id"], [{"church_id": "6"}])
    readiness_rows = [
        readiness(subject_id="1", address_is_worship_location="", ready=False),
        readiness(subject_id="2"),
        readiness(subject_id="3", muse_status="unresolved", verified_active=False,
                  address_is_worship_location="yes", service_displayable=False,
                  service_source_type=""),
        readiness(subject_id="4", phone_displayable=False, phone_source_type="",
                  website_verified=False),
        readiness(subject_id="5", ready=True),
        readiness(subject_id="6"),
        readiness(subject_type="candidate", subject_id="C1", ready=True),
        readiness(subject_type="candidate", subject_id="C2", muse_status="unresolved",
                  verified_active=False, ready=False, address_is_worship_location="",
                  address_source_type="own_site", service_displayable=True),
    ]
    plan = wf.plan_followup(seeds, readiness_rows, status, outbox, [returns], {}, q,
                            recent_days=30, now=datetime(2026, 12, 25, tzinfo=timezone.utc))
    buckets = plan["buckets"]
    assert [i["subject_id"] for i in buckets["visit_ready"]["worship"]] == ["1"]
    assert [i["subject_id"] for i in buckets["visit_ready"]["verify"]] == ["4"]
    assert [i["subject_id"] for i in buckets["call_first"]["service"]] == ["3"]
    assert [i["subject_id"] for i in buckets["call_first"]["recheck_active"]] == ["C2"]
    assert buckets["call_first"]["recheck_active"][0]["mode"] == "call_first"
    assert [i["subject_id"] for i in buckets["old_proof"]["verify"]] == ["5"]
    assert [i["subject_id"] for i in buckets["old_proof"]["recheck_active"]] == ["C1"]
    assert buckets["old_proof"]["recheck_active"][0]["mode"] == "old_proof"
    assert plan["counts"]["recent_answered_excluded"] == 1
    assert plan["counts"]["open"] == 1


def _synthetic_item(seed=None, rd=None, **kw):
    base = {"subject_type": "candidate", "subject_id": "C1", "seed": seed or seed_row(),
            "rd": rd or readiness(subject_type="candidate", subject_id="C1"),
            "directory_row": {}, "city": "Metro City", "state": "CA", "rank": 1,
            "metro": "Metro 1", "host": "c1.example", "gaps": [], "why_extra": "why",
            "mode": "old_proof", "activity_check": "old_proof",
            "bucket": "old_proof"}
    base.update(kw)
    return base


def test_custom_recheck_builder_has_columns_and_web_only(tmp_path, monkeypatch):
    d = q._drive_sync_module()
    outbox = tmp_path / "outbox"
    monkeypatch.setattr(d, "OUTBOX", outbox)
    monkeypatch.setattr(d, "next_wp_id", lambda: "WP-1357")
    item = _synthetic_item()
    spec = {"kind": "recheck_active", "bucket": "old_proof", "mode": "old_proof",
            "items": [item], "title": "web follow-up: old proof"}
    entry = wf._build_recheck_spec(spec, q, d)
    assert entry["wp_id"] == "WP-1357" and entry["rows"] == 1
    rows = list(csv.DictReader((outbox / "WP-1357" / "recheck_input.csv").open(encoding="utf-8")))
    assert rows[0]["candidate_ref"] == "C1" and rows[0]["activity_check"] == "old_proof"
    task = (outbox / "WP-1357" / "TASK.md").read_text(encoding="utf-8")
    assert "refresh old proof" in task and "No Facebook needed" in task
    assert "{wp_id}" not in task and "{sha}" not in task


def test_worship_builder_and_verify_service_wrappers(tmp_path, monkeypatch):
    d = q._drive_sync_module()
    outbox = tmp_path / "outbox"
    monkeypatch.setattr(d, "OUTBOX", outbox)
    monkeypatch.setattr(d, "next_wp_id", lambda: "WP-1358")
    item = _synthetic_item(
        subject_type="church", subject_id="1", seed=seed_row(), bucket="visit_ready",
        rd=readiness(subject_id="1", address_is_worship_location="", ready=False),
        mode="", gaps=["worship"], why_extra="worship gap")
    wf._build_worship_spec({"kind": "worship", "bucket": "visit_ready", "mode": "",
                            "items": [item], "title": "worship"}, q, d)
    rows = list(csv.DictReader((outbox / "WP-1358" / "worship_location_input.csv").open(encoding="utf-8")))
    assert rows[0]["subject_id"] == "1" and rows[0]["reason"].startswith("ready except")
    task = (outbox / "WP-1358" / "TASK.md").read_text(encoding="utf-8")
    assert "confirm worship locations" in task and "No Facebook needed" in task

    calls = []

    def fake_run(argv):
        calls.append(argv)
        wp = "WP-1359" if "new-verify" in argv else "WP-1360"
        pkg = outbox / wp
        pkg.mkdir(parents=True)
        (pkg / "TASK.md").write_text("# test\n", encoding="utf-8")
        if "new-service-fixes" in argv:
            write_csv(pkg / "service_fix_input.csv", ["subject_id"], [{"subject_id": "1"}])
        return 0, f"{wp}: test; 1 rows"

    monkeypatch.setattr(q, "run_drive_sync", fake_run)
    seen = wf._build_verify_spec(
        {"kind": "verify", "bucket": "visit_ready", "mode": "", "items": [item],
         "title": "verify"}, tmp_path, q, d, 1)
    assert seen["wp_id"] == "WP-1359" and seen["rows"] == 1
    assert "No Facebook needed" in (outbox / "WP-1359" / "TASK.md").read_text(encoding="utf-8")
    seen = wf._build_service_spec(
        {"kind": "service", "bucket": "call_first", "mode": "", "items": [item],
         "title": "service"}, q, d)
    assert seen["wp_id"] == "WP-1360" and seen["rows"] == 1
    assert "No Facebook needed" in (outbox / "WP-1360" / "TASK.md").read_text(encoding="utf-8")
    assert any("new-verify" in a for a in calls) and any("new-service-fixes" in a for a in calls)


def test_balanced_chunks_fills_tail_and_keeps_small_groups_whole():
    rows = [{"id": str(i)} for i in range(627)]
    chunks = wf._balanced_chunks(rows, 150, 100)
    assert len(chunks) == 5
    assert all(100 <= len(c) <= 150 for c in chunks)
    assert sum(len(c) for c in chunks) == 627
    assert len(wf._balanced_chunks(rows[:207], 150, 100)) == 2
    assert all(100 <= len(c) <= 150 for c in wf._balanced_chunks(rows[:207], 150, 100))
    assert [len(c) for c in wf._balanced_chunks(rows[:39], 150, 100)] == [39]
    # 151-198 rows must split rather than return one package above the limit.
    for n in (151, 198):
        chunks = wf._balanced_chunks(rows[:n], 150, 100)
        assert len(chunks) == 2 and all(len(c) <= 150 for c in chunks)
        assert sum(len(c) for c in chunks) == n


def test_followup_new_useful_kinds_and_exclusions(tmp_path, monkeypatch):
    results = [
        seed_row(church_id="10", last_pass="WP0010", official_url="https://ten.example",
                 service_languages="", source_file="results_WP0010.csv"),
        seed_row(church_id="11", last_pass="WP0010", official_url="", source_file="results_WP0010.csv"),
        seed_row(church_id="12", last_pass="WP0010", status="unresolved",
                 official_url="", call_first_note_blocked="true",
                 source_file="results_WP0010.csv"),
        seed_row(church_id="13", last_pass="WP0010", status="unresolved",
                 official_url="", source_file="results_WP0010.csv"),
        seed_row(church_id="14", last_pass="WP0010", source_file="results_WP0010.csv"),
        seed_row(church_id="15", last_pass="WP0010", status="unresolved",
                 official_url="https://fifteen.example", source_file="results_WP0010.csv"),
        seed_row(church_id="16", last_pass="WP0010", official_url="https://sixteen.example",
                 source_file="results_WP0010.csv"),
        seed_row(church_id="17", last_pass="WP0010", source_file="results_WP0010.csv"),  # clean recent -> excluded
        seed_row(church_id="18", last_pass="WP0010", status="unresolved",
                 source_file="results_WP0010.csv"),  # recent unresolved, no lead -> excluded
    ]
    checks = [
        {"subject_type": "church", "subject_id": "14", "fact_group": "status",
         "verdict": "verified", "checked_at": "2026-11-01"},
        {"subject_type": "church", "subject_id": "16", "fact_group": "service",
         "verdict": "verified", "checked_at": "2026-11-01"},
    ]
    seeds, returns, metro = make_seeds(tmp_path, results, checks=checks)
    write_csv(seeds / "fact_holds.csv", ["church_id", "field", "reason"], [])
    monkeypatch.setattr(q, "METRO_SEED", str(metro))
    status = {
        "WP-0010": {"state": "ingested", "delivered_at": "2026-12-20T12:00:00Z"},
    }
    readiness_rows = [
        readiness(subject_id="10"),
        readiness(subject_id="11", website_verified=False),
        readiness(subject_id="12", muse_status="unresolved", verified_active=False,
                  address_displayable=False, service_displayable=False, website_verified=False),
        readiness(subject_id="13", muse_status="unresolved", verified_active=False,
                  address_displayable=False, reviewed_hold=True, website_verified=False),
        readiness(subject_id="14", ready=True),
        readiness(subject_id="15", muse_status="unresolved", verified_active=False,
                  address_displayable=False, service_displayable=False),
        readiness(subject_id="16"),
        readiness(subject_id="17"),
        readiness(subject_id="18", muse_status="unresolved", verified_active=False,
                  address_displayable=False, service_displayable=False),
    ]
    plan = wf.plan_followup(
        seeds, readiness_rows, status, tmp_path / "outbox", [returns], {}, q,
        recent_days=30, now=datetime(2026, 12, 25, tzinfo=timezone.utc),
        probes={("church", "15"): "2026-12-22T00:00:00Z"})
    buckets = plan["buckets"]
    assert [i["subject_id"] for i in buckets["website_known"]["verify"]] == ["10", "16"]
    assert [i["subject_id"] for i in buckets["no_website"]["verify"]] == ["11"]
    assert sorted(i["subject_id"] for i in buckets["held_rows"]["verify"]) == ["12", "13"]
    assert [i["subject_id"] for i in buckets["old_sources"]["verify"]] == ["14"]
    assert [i["subject_id"] for i in buckets["new_lead"]["verify"]] == ["15"]
    assert plan["counts"]["recent_answered_excluded"] == 2  # rows 17 and 18
    kinds = plan["useful_by_kind"]
    assert kinds["website_known_missing_or_stale"] == 3
    assert kinds["no_website_known"] == 1
    assert kinds["held_rows"] == 2
    assert kinds["old_sources"] == 1
    assert sum(kinds.values()) == plan["counts"]["useful_selected"]
    specs = wf.plan_packages(plan, q)
    titles = "\n".join(s["title"] for s in specs)
    assert "known-website missing or stale facts" in titles
    assert "no-website active records" in titles
    assert "held rows a second check could release" in titles
    assert "sources older than allowed" in titles
    for bucket in wf.BUCKET_ORDER:
        assert bucket in wf.BUCKET_LABELS
        wf._verify_note(bucket)


def test_followup_held_rows_wait_for_second_check_even_if_previously_answered(tmp_path, monkeypatch):
    seeds, returns, metro = make_seeds(
        tmp_path, [seed_row(church_id="20", last_pass="WP0010", status="unresolved",
                            call_first_pre2023_stale="true", source_file="results_WP0010.csv")])
    write_csv(seeds / "fact_holds.csv", ["church_id", "field", "reason"], [])
    monkeypatch.setattr(q, "METRO_SEED", str(metro))
    status = {"WP-0010": {"state": "ingested", "delivered_at": "2026-12-20T12:00:00Z"}}
    plan = wf.plan_followup(
        seeds, [readiness(subject_id="20", muse_status="unresolved", verified_active=False,
                          address_displayable=False, service_displayable=False)],
        status, tmp_path / "outbox", [returns], {}, q, recent_days=30,
        now=datetime(2026, 12, 25, tzinfo=timezone.utc))
    assert [i["subject_id"] for i in plan["buckets"]["held_rows"]["verify"]] == ["20"]
    assert "old proof before 2023" in plan["buckets"]["held_rows"]["verify"][0]["why_extra"]


def test_carried_old_status_checked_at_is_not_treated_as_fresh(tmp_path, monkeypatch):
    # Recent package updated phone (checked_at=Dec 20) while status was carried from Oct 20.
    seeds, returns, metro = make_seeds(
        tmp_path,
        [seed_row(church_id="30", last_pass="WP0010", source_file="results_WP0010.csv",
                  status_source_type="fb_page", checked_at="2026-12-20T00:00:00Z",
                  status_checked_at="2026-10-20T00:00:00Z")],
    )
    write_csv(seeds / "fact_holds.csv", ["church_id", "field", "reason"], [])
    monkeypatch.setattr(q, "METRO_SEED", str(metro))
    status = {"WP-0010": {"state": "ingested", "delivered_at": "2026-12-20T12:00:00Z"}}
    plan = wf.plan_followup(
        seeds, [readiness(subject_id="30", ready=True)],
        status, tmp_path / "outbox", [returns], {}, q, recent_days=30,
        now=datetime(2026, 12, 25, tzinfo=timezone.utc))
    assert plan["counts"].get("recent_answered_excluded", 0) == 0
    assert [i["subject_id"] for i in plan["buckets"]["old_sources"]["verify"]] == ["30"]
