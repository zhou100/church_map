"""analytics/scripts/build_seeds.py: audit grading and stale re-check verdicts (no network)."""
import csv
import errno
import importlib.util
import shutil
import threading
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "analytics" / "scripts" / "build_seeds.py"
_spec = importlib.util.spec_from_file_location("build_seeds", _PATH)
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)


# --- Review of PR #41, issue 3: grading must compare complete values ---------------

@pytest.mark.parametrize("auditor,muse,expected", [
    ("9 AM", "Sunday worship 9 PM", "disagree"),
    ("10 AM", "Sunday 10:30 AM", "disagree"),
    ("Sun 10:00am? English", "Every Sunday at 10 am Pacific", "agree"),
    ("Sundays at 10:15 a.m.", "8:00 a.m. North Campus | 10:15 a.m. South Campus", "agree"),
    ("Sun 10:00", "Sunday 10:00 am", "needs_review"),
    ("N/A", "Sunday 10 am", "needs_review"),
])
def test_grade_service_times(auditor, muse, expected):
    assert bs.grade_service_times(auditor, muse) == expected


@pytest.mark.parametrize("auditor,muse,expected", [
    ("123 Main St", "123 Oak St", "disagree"),
    ("123 Main St, Los Altos, CA 94022", "123 Main Street, Los Altos 94024", "disagree"),
    ("1600 Santa Lucia Ave.\n San Bruno, CA 94066", "1600 Santa Lucia Avenue, San Bruno 94066", "agree"),
    ("ST. AMBROSE EPISCOPAL CHURCH\n900 Edgewater Blvd.\nFoster City, CA 94404-3709",
     "900 Edgewater Blvd, Foster City 94404", "agree"),
    ("600 W. 42nd Avenue", "600 West 42nd Ave, San Mateo 94403", "agree"),
    ("Edgewater Blvd", "900 Edgewater Blvd", "needs_review"),
])
def test_grade_street(auditor, muse, expected):
    assert bs.grade_street(auditor, muse) == expected


def test_grade_phone():
    assert bs.grade_phone("6503493544", "(650) 349-3544") == "agree"
    assert bs.grade_phone("6503493544", "(650) 349-3545") == "disagree"
    assert bs.grade_phone("349-3544", "(650) 349-3544") == "needs_review"


# --- Review of PR #41, issue 2: a verdict is bound to the exact fact it checked ----

RESULT_COLS = ["church_id", "status", "street_address", "city", "zip", "address_source_url",
               "address_source_type", "address_excerpt", "notes", "checked_at"]


def _write(path, cols, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def _checks_after(tmp_path, monkeypatch, row_at_check, row_published):
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    (ret / "recheck").mkdir(parents=True)
    seeds.mkdir()
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    _write(ret / "results_current.csv", RESULT_COLS, [row_published])
    _write(ret / "recheck" / "results_current.csv",
           ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at", "fact_fingerprint"],
           [{"row_key": "1", "group": "address", "verdict": "verified", "http_status": "200",
             "match_mode": "exact", "checked_at": "2026-10-20T00:00:00Z",
             "fact_fingerprint": bs.fact_fingerprint(row_at_check, "address")}])
    files, fps = bs.build_results({"1": "A_calibration"})
    bs.build_source_checks(files, {}, fps)
    return list(csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8")))


BASE = {"church_id": "1", "status": "active", "street_address": "100 Main St", "city": "San Mateo",
        "zip": "94401", "address_source_url": "https://church.example.org/contact",
        "address_source_type": "own_site", "address_excerpt": "100 Main St, San Mateo", "notes": "",
        "checked_at": "2026-10-20T00:00:00Z"}


def test_unchanged_fact_keeps_its_verdict(tmp_path, monkeypatch):
    assert _checks_after(tmp_path, monkeypatch, BASE, BASE)[0]["verdict"] == "verified"


@pytest.mark.parametrize("change", [
    {"street_address": "200 Main St"},
    {"address_source_url": "https://other.example.org/"},
    {"address_excerpt": "200 Main St, San Mateo"},
])
def test_changed_fact_makes_old_verdict_stale(tmp_path, monkeypatch, change):
    rows = _checks_after(tmp_path, monkeypatch, BASE, {**BASE, **change})
    assert rows[0]["verdict"] == "stale"


def test_check_without_fingerprint_is_stale(tmp_path, monkeypatch):
    ret = tmp_path / "returns"
    rows = _checks_after(tmp_path, monkeypatch, BASE, BASE)
    path = ret / "recheck" / "results_current.csv"
    data = list(csv.DictReader(path.open(encoding="utf-8")))
    for d in data:
        d.pop("fact_fingerprint")
    _write(path, ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at"], data)
    files, fps = bs.build_results({"1": "A_calibration"})
    bs.build_source_checks(files, {}, fps)
    rows = list(csv.DictReader((tmp_path / "seeds" / "source_checks.csv").open(encoding="utf-8")))
    assert rows[0]["verdict"] == "stale"


# --- Round 4 intake ------------------------------------------------------------

def test_service_times_without_a_time_in_the_excerpt_are_not_published():
    r = bs.sanitize({"service_times_verbatim": "Sunday 10:00 am", "service_languages": "English",
                     "service_excerpt": "English is our common language", "checked_at": ""})
    assert r["service_times_verbatim"] == "" and r["service_times_unsupported"] == "true"
    assert r["service_languages"] == "English"


def test_korean_time_in_excerpt_supports_the_times():
    r = bs.sanitize({"service_times_verbatim": "주일 예배 11:00 AM",
                     "service_excerpt": "우리교회의 주일 예배시간은 주일 오전 11시 입니다.", "checked_at": ""})
    assert r["service_times_verbatim"] and r["service_times_unsupported"] == "false"


@pytest.mark.parametrize("stamp,reliable", [
    ("2026-10-20T16:41:00Z", "true"),
    ("2026-10-20T16:508Z", "false"),      # malformed (task D)
    ("2026-10-20T17:59:00Z", "false"),    # after the file was received
])
def test_checked_at_reliability(stamp, reliable, monkeypatch):
    # Pin the receipt time: the real registry changes as returns are re-delivered.
    monkeypatch.setitem(bs.RECEIVED_AT, "results_D.csv", "2026-10-20T17:31:34Z")
    r = bs.sanitize({"checked_at": stamp}, "results_D.csv")
    assert r["checked_at_reliable"] == reliable


def test_received_at_reads_received_csv_only_once(tmp_path, monkeypatch):
    """received.csv lives on Drive; a build asks for it per row and must load it once."""
    ret = tmp_path / "returns"
    ret.mkdir()
    _write(ret / "received.csv", ["file", "wp_id", "received_at", "done_sha256"], [
        {"file": "results_WP0001.csv", "wp_id": "WP-0001", "received_at": "2026-12-13T01:02:03Z", "done_sha256": "a"},
        {"file": "results_WP0002.csv", "wp_id": "WP-0002", "received_at": "2026-12-13T04:05:06Z", "done_sha256": "b"},
        {"file": "results_WP0002.csv", "wp_id": "WP-0002", "received_at": "2027-01-01T00:00:00Z", "done_sha256": "c"},
    ])
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "REGISTRY", None)
    bs._RECEIVED_CACHE.clear()
    opens = []
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        if self.name == "received.csv":
            opens.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert bs.received_at("results_WP0001.csv") == "2026-12-13T01:02:03Z"
    assert bs.received_at("results_WP0002.csv") == "2026-12-13T04:05:06Z"  # first row wins
    for i in range(20):
        assert bs.received_at(f"results_WP{i + 3:04d}.csv") == ""
    assert len(opens) == 1


def test_stamp_shared_by_many_rows_is_unreliable():
    rows = [{"checked_at": "2026-10-19T23:39:05Z"}] * 11 + [{"checked_at": "2026-10-19T21:30:00Z"}]
    bulk = frozenset(bs.bulk_stamps(rows))
    assert bs.sanitize(dict(rows[0]), "", bulk)["checked_at_reliable"] == "false"
    assert bs.sanitize(dict(rows[-1]), "", bulk)["checked_at_reliable"] == "true"


def test_build_reviews_runs_and_grades(tmp_path, monkeypatch):
    """Regression: build_reviews referenced a constant that had been deleted; nothing ran it."""
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    ret.mkdir()
    seeds.mkdir()
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    _write(ret / "audit_key.csv", ["review_id", "church_id", "field", "muse_value"], [
        {"review_id": "R1", "church_id": "1", "field": "service_times", "muse_value": "Sunday 9 PM"},
        {"review_id": "R2", "church_id": "76692", "field": "status", "muse_value": "active"},
        {"review_id": "R3", "church_id": "1", "field": "street_address", "muse_value": "100 Main St, San Mateo 94401"},
    ])
    _write(ret / "audit_worksheet.csv", ["church_id", "stratum", "field", "your_answer", "evidence_url"], [
        {"church_id": "1", "stratum": "s", "field": "service_times", "your_answer": "Sun 9 AM", "evidence_url": ""},
        {"church_id": "76692", "stratum": "s", "field": "status", "your_answer": "closed", "evidence_url": ""},
        {"church_id": "1", "stratum": "s", "field": "street_address", "your_answer": "100 Main Street", "evidence_url": ""},
    ])
    bs.build_reviews()
    got = {r["review_id"]: r["verdict"] for r in csv.DictReader((seeds / "quality_reviews.csv").open(encoding="utf-8"))}
    assert got == {"1-service_times": "disagree", "76692-status": "definition_disagreement",
                   "1-street_address": "agree"}


def test_address_not_stated_by_its_excerpt_is_not_published():
    r = bs.sanitize({"street_address": "107 San Pedro Road",
                     "address_excerpt": "Parish office: 107 San Mateo Avenue, San Bruno", "checked_at": ""})
    assert r["street_address"] == "" and r["address_unsupported"] == "true"
    r = bs.sanitize({"street_address": "107 San Pedro Rd",
                     "address_excerpt": "107 San Pedro Road Colma, CA 94014", "checked_at": ""})
    assert r["street_address"] == "107 San Pedro Rd" and r["address_unsupported"] == "false"


def test_service_times_not_matching_their_excerpt_are_withheld():
    r = bs.sanitize({"service_times_verbatim": "Sunday worship 10 AM",
                     "service_excerpt": "Saturday Bible study 10 AM; Sunday worship 11 AM", "checked_at": ""})
    assert r["service_times_verbatim"] == "" and r["service_times_unsupported"] == "true"


def test_boolean_worship_location_values_are_normalized():
    assert bs.sanitize({"address_is_worship_location": "True", "checked_at": ""})["address_is_worship_location"] == "yes"
    assert bs.sanitize({"address_is_worship_location": "False", "checked_at": ""})["address_is_worship_location"] == "no"


# --- Carry-over of a recent 'verified' through a transient fetch failure ---------------

HIST = {("1", "address", "fpA"): [("2026-10-20T16:00:00Z", "verified")]}


@pytest.mark.parametrize("verdict,status,checked_at,key,expected", [
    ("fetch_failed", "503", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), ("verified", "2026-10-20T16:00:00Z", True)),
    ("fetch_failed", "", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), ("verified", "2026-10-20T16:00:00Z", True)),   # timeout
    ("fetch_failed", "503", "2026-12-01T10:00:00Z", ("1", "address", "fpA"), ("fetch_failed", "2026-12-01T10:00:00Z", False)),  # too old
    ("fetch_failed", "503", "2026-10-21T10:00:00Z", ("1", "address", "fpB"), ("fetch_failed", "2026-10-21T10:00:00Z", False)),  # fact changed
    ("fetch_failed", "403", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), ("fetch_failed", "2026-10-21T10:00:00Z", False)),  # not transient
    ("source_gone", "404", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), ("source_gone", "2026-10-21T10:00:00Z", False)),   # page deleted
    ("not_found", "200", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), ("not_found", "2026-10-21T10:00:00Z", False)),
    ("robots_blocked", "", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), ("robots_blocked", "2026-10-21T10:00:00Z", False)),
])
def test_carry_over(verdict, status, checked_at, key, expected):
    assert bs.carry_over(verdict, status, checked_at, key, HIST) == expected


def test_a_later_negative_verdict_cancels_an_earlier_verification():
    """Review of 91be6af: verified -> not_found -> fetch_failed must stay unverified."""
    hist = {("1", "address", "fpA"): [("2026-10-20T10:00:00Z", "verified"), ("2026-10-20T12:00:00Z", "not_found"),
                                      ("2026-10-20T14:00:00Z", "fetch_failed")]}
    assert bs.carry_over("fetch_failed", "503", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), hist)[2] is False
    hist[("1", "address", "fpA")].append(("2026-10-20T16:00:00Z", "verified"))  # verified again later
    assert bs.carry_over("fetch_failed", "503", "2026-10-21T10:00:00Z", ("1", "address", "fpA"), hist)[2] is True


def test_carry_over_end_to_end(tmp_path, monkeypatch):
    rows = _checks_after(tmp_path, monkeypatch, BASE, BASE)  # writes a verified check
    ret = tmp_path / "returns"
    fp = bs.fact_fingerprint(BASE, "address")
    hist = ret / "recheck" / "history"
    hist.mkdir(parents=True)
    _write(hist / "results_current.csv", ["row_key", "group", "verdict", "fact_fingerprint", "checked_at"],
           [{"row_key": "1", "group": "address", "verdict": "verified", "fact_fingerprint": fp,
             "checked_at": "2026-10-20T00:00:00Z"}])
    _write(ret / "recheck" / "results_current.csv",
           ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at", "fact_fingerprint"],
           [{"row_key": "1", "group": "address", "verdict": "fetch_failed", "http_status": "503", "match_mode": "",
             "checked_at": "2026-10-22T00:00:00Z", "fact_fingerprint": fp}])
    files, fps = bs.build_results({"1": "A_calibration"})
    bs.build_source_checks(files, {}, fps)
    out = list(csv.DictReader((tmp_path / "seeds" / "source_checks.csv").open(encoding="utf-8")))[0]
    assert (out["verdict"], out["carried_over"], out["checked_at"]) == ("verified", "true", "2026-10-20T00:00:00Z")


def test_first_failure_uses_combined_history_across_return_files(tmp_path, monkeypatch):
    """N3: an earlier failure in another return file's history starts the 60 days."""
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    (ret / "recheck" / "history").mkdir(parents=True)
    seeds.mkdir()
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    _write(ret / "results_current.csv", RESULT_COLS, [BASE])
    fp = bs.fact_fingerprint(BASE, "address")
    hist_cols = ["row_key", "group", "verdict", "http_status", "fact_fingerprint", "checked_at"]
    _write(ret / "recheck" / "history" / "results_old.csv", hist_cols,
           [{"row_key": "1", "group": "address", "verdict": "fetch_failed", "http_status": "503",
             "fact_fingerprint": fp, "checked_at": "2026-11-01T00:00:00Z"},
            {"row_key": "1", "group": "address", "verdict": "verified", "http_status": "200",
             "fact_fingerprint": fp, "checked_at": "2026-10-01T00:00:00Z"}])
    _write(ret / "recheck" / "history" / "results_other.csv", hist_cols,
           [{"row_key": "1", "group": "address", "verdict": "fetch_failed", "http_status": "503",
             "fact_fingerprint": fp, "checked_at": "2026-11-10T00:00:00Z"}])
    _write(ret / "recheck" / "results_current.csv",
           ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at", "fact_fingerprint"],
           [{"row_key": "1", "group": "address", "verdict": "fetch_failed", "http_status": "503",
             "match_mode": "", "checked_at": "2026-11-20T00:00:00Z", "fact_fingerprint": fp}])
    files, fps = bs.build_results({"1": "A_calibration"})
    bs.build_source_checks(files, {}, fps)
    source = list(csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8")))[0]
    assert source["first_failure_at"] == "2026-11-01T00:00:00Z"
    assert source["last_success_at"] == "2026-10-01T00:00:00Z"
    history = list(csv.DictReader((seeds / "check_history.csv").open(encoding="utf-8")))
    assert len(history) == 1
    assert history[0]["first_failure_at"] == "2026-11-01T00:00:00Z"


# --- Round 6 overlays (task S service times, task W worship location) -------------------

def _overlay_env(tmp_path, monkeypatch, base, s_row=None, w_row=None, w_verdict="verified", s_verdict="verified",
                 w_asked=None):
    ret, seeds, handoff = tmp_path / "returns", tmp_path / "seeds", tmp_path / "handoff"
    (ret / "recheck").mkdir(parents=True)
    (handoff / "outbox").mkdir(parents=True)
    seeds.mkdir()
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    monkeypatch.setattr(bs, "HANDOFF", handoff)
    monkeypatch.setattr(bs, "STALE_W", set())
    if w_row and w_asked is not False:  # the W question was about this address (default: the base record's)
        asked = w_asked or base
        _write(handoff / "outbox" / "worship_location_W_input.csv", ["subject_type", "subject_id", "city", "street_address"],
               [dict(subject_type=w_row["subject_type"], subject_id=w_row["subject_id"], city=asked.get("city", ""),
                     street_address=asked.get("street_address", ""))])
    cols = sorted(set(base) | {"service_times_verbatim", "service_languages", "service_source_url",
                               "service_source_type", "service_excerpt", "address_is_worship_location"})
    _write(ret / "results_current.csv", cols, [base])
    rc = ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at", "fact_fingerprint"]
    if s_row:
        _write(ret / "service_fixes_S.csv", list(s_row), [s_row])
        _write(ret / "recheck" / "service_fixes_S.csv", rc, [dict(row_key=s_row["subject_id"], group="service",
               verdict=s_verdict, http_status="200", match_mode="exact", checked_at="2026-10-21T18:00:00Z",
               fact_fingerprint=bs.fact_fingerprint(s_row, "service"))])
    if w_row:
        _write(ret / "worship_location_W.csv", list(w_row), [w_row])
        _write(ret / "recheck" / "worship_location_W.csv", rc, [dict(row_key=w_row["subject_id"], group="worship",
               verdict=w_verdict, http_status="200", match_mode="exact", checked_at="2026-10-21T18:00:00Z",
               fact_fingerprint=bs.fact_fingerprint(w_row, "worship"))])
    overlays, used = bs.load_overlays(), {}
    files, fps = bs.build_results({"1": "A_calibration"}, overlays, used)
    bs.build_source_checks(files, {}, fps, used)
    res = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    checks = {r["fact_group"]: r["verdict"] for r in csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8"))}
    return res, checks


S_ROW = {"subject_type": "church", "subject_id": "1", "service_times_verbatim": "Sunday Worship 10:00 AM",
         "service_languages": "English", "service_source_url": "https://church.example.org/visit",
         "service_source_type": "own_site", "service_excerpt": "Sunday Worship 10:00 AM in the sanctuary",
         "checked_at": "2026-10-21T18:00:00Z", "notes": ""}


def test_service_answer_replaces_the_schedule_and_is_checked_on_its_own_page(tmp_path, monkeypatch):
    base = {**BASE, "service_times_verbatim": "Sat 5 pm; Sun 8, 10, 12; daily 8 am", "service_excerpt": "Sunday 10 am"}
    res, checks = _overlay_env(tmp_path, monkeypatch, base, s_row=S_ROW)
    assert res["service_times_verbatim"] == "Sunday Worship 10:00 AM" and checks["service"] == "verified"


def test_service_answer_that_failed_its_check_is_not_verified(tmp_path, monkeypatch):
    res, checks = _overlay_env(tmp_path, monkeypatch, dict(BASE), s_row=S_ROW, s_verdict="not_found")
    assert checks["service"] == "not_found"


W_ROW = {"subject_type": "church", "subject_id": "1", "address_is_worship_location": "yes",
         "worship_street_address": "", "worship_city": "", "worship_zip": "",
         "source_url": "https://church.example.org/visit", "source_type": "own_site",
         "excerpt": "Join us Sundays at 100 Main St", "checked_at": "2026-10-21T18:00:00Z", "notes": ""}


def test_worship_answer_counts_only_if_its_excerpt_verified(tmp_path, monkeypatch):
    base = {**BASE, "address_is_worship_location": "unknown"}
    res, _ = _overlay_env(tmp_path, monkeypatch, base, w_row=W_ROW)
    assert res["address_is_worship_location"] == "yes"
    res, _ = _overlay_env(tmp_path / "b", monkeypatch, base, w_row=W_ROW, w_verdict="not_found")
    assert res["address_is_worship_location"] == "unknown"


def test_corrected_street_replaces_the_address_and_takes_its_check_from_w(tmp_path, monkeypatch):
    base = {**BASE, "street_address": "100 Main Ave", "address_excerpt": "100 Main Ave"}
    w = {**W_ROW, "worship_street_address": "100 Main Street", "worship_city": "San Mateo", "worship_zip": "94401",
         "excerpt": "Our church: 100 Main Street, San Mateo"}
    res, checks = _overlay_env(tmp_path, monkeypatch, base, w_row=w)
    assert res["street_address"] == "100 Main Street" and res["address_unsupported"] == "false"
    assert checks["address"] == "verified"


def test_no_for_the_old_address_does_not_follow_the_worship_address_that_replaces_it(tmp_path, monkeypatch):
    # Review of 69293de: W answers "no" (they don't meet at the recorded office) and gives
    # the worship address; the replacement address is where they meet.
    base = {**BASE, "street_address": "9 Office Park", "address_excerpt": "9 Office Park",
            "address_is_worship_location": "unknown"}
    w = {**W_ROW, "address_is_worship_location": "no", "worship_street_address": "100 Main Street",
         "worship_city": "San Mateo", "worship_zip": "94401", "excerpt": "Worship with us Sundays at 100 Main Street"}
    res, _ = _overlay_env(tmp_path, monkeypatch, base, w_row=w)
    assert res["street_address"] == "100 Main Street" and res["address_is_worship_location"] == "yes"
    # Without a replacement address, "no" stays on the recorded one.
    res, _ = _overlay_env(tmp_path / "b", monkeypatch, base, w_row={**W_ROW, "address_is_worship_location": "no"})
    assert res["address_is_worship_location"] == "no"


def test_worship_answer_is_bound_to_the_address_it_was_asked_about(tmp_path, monkeypatch):
    # Review of b8898c8: a "yes" for 100 Main Street must not carry over to 200 Main Street.
    asked = {**BASE, "street_address": "100 Main Street", "address_is_worship_location": "unknown"}
    res, _ = _overlay_env(tmp_path, monkeypatch, asked, w_row=W_ROW)
    assert res["address_is_worship_location"] == "yes"
    moved = {**asked, "street_address": "200 Main Street", "address_excerpt": "200 Main Street"}
    res, _ = _overlay_env(tmp_path / "b", monkeypatch, moved, w_row=W_ROW, w_asked=asked)
    assert res["address_is_worship_location"] == "unknown" and bs.STALE_W == {("church", "1")}
    # Case and spacing don't make it a different address.
    same = {**asked, "street_address": "100  MAIN street"}
    res, _ = _overlay_env(tmp_path / "c", monkeypatch, same, w_row=W_ROW, w_asked=asked)
    assert res["address_is_worship_location"] == "yes"


def test_worship_answer_without_its_question_is_not_used(tmp_path, monkeypatch):
    base = {**BASE, "address_is_worship_location": "unknown"}
    res, _ = _overlay_env(tmp_path, monkeypatch, base, w_row=W_ROW, w_asked=False)
    assert res["address_is_worship_location"] == "unknown"



def test_a_later_pass_that_moves_the_address_takes_w_ownership_back(tmp_path, monkeypatch):
    # Review of ac909e6: W corrected round 1's 100 Main Ave; a later pass records 200 Main
    # Street and its own check says not_found. The old W "verified" must not follow.
    ret, seeds, handoff = tmp_path / "returns", tmp_path / "seeds", tmp_path / "handoff"
    (ret / "recheck").mkdir(parents=True)
    (handoff / "outbox").mkdir(parents=True)
    seeds.mkdir()
    for name, val in (("RET", ret), ("SEEDS", seeds), ("HANDOFF", handoff), ("STALE_W", set()),
                      ("RESULT_FILES", [("results_current.csv", None), ("results_E.csv", "E")])):
        monkeypatch.setattr(bs, name, val)
    rc = ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at", "fact_fingerprint"]
    old = {**BASE, "street_address": "100 Main Ave", "address_excerpt": "100 Main Ave"}
    new = {**BASE, "street_address": "200 Main Street", "address_excerpt": "200 Main Street"}
    w = {**W_ROW, "address_is_worship_location": "no", "worship_street_address": "100 Main Street",
         "worship_city": "San Mateo", "worship_zip": "94401", "excerpt": "Worship at 100 Main Street, San Mateo"}
    for fname, row, verdict in (("results_current.csv", old, "verified"), ("results_E.csv", new, "not_found")):
        _write(ret / fname, list(row), [row])
        _write(ret / "recheck" / fname, rc, [dict(row_key="1", group="address", verdict=verdict, http_status="200",
               match_mode="exact", checked_at="2026-10-21T18:00:00Z", fact_fingerprint=bs.fact_fingerprint(row, "address"))])
    _write(ret / "worship_location_W.csv", list(w), [w])
    _write(ret / "recheck" / "worship_location_W.csv", rc, [dict(row_key="1", group="worship", verdict="verified",
           http_status="200", match_mode="exact", checked_at="2026-10-21T18:00:00Z",
           fact_fingerprint=bs.fact_fingerprint(w, "worship"))])
    _write(handoff / "outbox" / "worship_location_W_input.csv", ["subject_type", "subject_id", "city", "street_address"],
           [dict(subject_type="church", subject_id="1", city="San Mateo", street_address="100 Main Ave")])
    overlays, used = bs.load_overlays(), {}
    files, fps = bs.build_results({"1": "A_calibration"}, overlays, used)
    bs.build_source_checks(files, {}, fps, used)
    res = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    checks = {r["fact_group"]: r["verdict"] for r in csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8"))}
    assert res["street_address"] == "200 Main Street" and checks["address"] == "not_found"
    assert used == {} and bs.STALE_W == {("church", "1")}


# --- Census geocodes seed --------------------------------------------------------------

def _geocode_env(tmp_path, monkeypatch, receipt_matches=True):
    exports, seeds = tmp_path / "exports", tmp_path / "seeds"
    exports.mkdir()
    seeds.mkdir()
    monkeypatch.setattr(bs, "EXPORTS", exports)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    _write(exports / "geocode_input_old.csv", ["geo_id", "street", "city", "state", "zip"],
           [dict(geo_id="candidate:X-1", street="100 Main St", city="San Mateo", state="CA", zip="94401")])
    _write(exports / "geocode_input.csv", ["geo_id", "street", "city", "state", "zip"],  # regenerated since
           [dict(geo_id="candidate:X-1", street="200 Main St", city="San Mateo", state="CA", zip="94401")])
    _write(exports / "geocode_output.csv", bs.GEOCODE_COLS[:1] + ["status", "latitude", "longitude"],
           [dict(geo_id="candidate:X-1", status="ok", latitude="37.5", longitude="-122.3")])
    old_sha = bs._sha256(exports / "geocode_input_old.csv")
    out_sha = bs._sha256(exports / "geocode_output.csv") if receipt_matches else "0" * 64
    (exports / "geocode_reconciliation.json").write_text(f'{{"input_sha256": "{old_sha}", "output_sha256": "{out_sha}"}}')
    return exports, seeds


def test_geocodes_carry_the_address_their_run_recorded(tmp_path, monkeypatch):
    # The live input was regenerated after the run; the pin belongs to the input it was
    # geocoded from (found by sha256), so dbt sees 100 Main St, not 200.
    _, seeds = _geocode_env(tmp_path, monkeypatch)
    bs.build_geocodes()
    row = list(csv.DictReader((seeds / "geocodes.csv").open(encoding="utf-8")))[0]
    assert (row["subject_type"], row["subject_id"], row["geocoded_street"]) == ("candidate", "X-1", "100 Main St")


def test_geocodes_without_their_recorded_input_are_not_used(tmp_path, monkeypatch):
    # The receipt describes another output and there is no batch metadata: no input can
    # be proven, so no pins (an empty seed, not a guess).
    _, seeds = _geocode_env(tmp_path, monkeypatch, receipt_matches=False)
    bs.build_geocodes()
    assert list(csv.DictReader((seeds / "geocodes.csv").open(encoding="utf-8"))) == []



def test_a_receipt_for_another_output_is_not_rescued_by_the_batch_metadata(tmp_path, monkeypatch):
    # Review of e734ff1: an interrupted incremental write leaves new coordinates beside the
    # old receipt. The original batch metadata names the old input, but it authenticates
    # the raw response, not this output: no pins, rather than pins labelled 100 Main St.
    exports, seeds = _geocode_env(tmp_path, monkeypatch, receipt_matches=False)
    old_sha = bs._sha256(exports / "geocode_input_old.csv")
    (exports / "geocode_census_metadata.json").write_text(f'{{"input_sha256": "{old_sha}"}}')
    bs.build_geocodes()
    assert list(csv.DictReader((seeds / "geocodes.csv").open(encoding="utf-8"))) == []

# --- Re-check packages re-deliver a candidate_ref -------------------------------------

def test_a_recheck_row_replaces_the_candidate_but_keeps_its_region(tmp_path, monkeypatch):
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    ret.mkdir()
    seeds.mkdir()
    for name, val in (("RET", ret), ("SEEDS", seeds), ("CANDIDATE_FILES", [])):
        monkeypatch.setattr(bs, name, val)
    cols = ["candidate_ref", "task", "candidate_name", "city", "status", "status_source_url", "status_excerpt",
            "street_address", "address_excerpt", "found_via", "match_confidence", "checked_at", "notes"]
    first = dict(candidate_ref="WP0006-001", task="WP0006", candidate_name="Grace Church", city="Sacramento",
                 status="unresolved", status_source_url="", status_excerpt="", street_address="", address_excerpt="",
                 found_via="web_search", match_confidence="medium", checked_at="2026-10-21T21:00:00Z", notes="")
    again = {**first, "task": "WP0014", "status": "active", "status_source_url": "https://grace.example.org/events",
             "status_excerpt": "Sunday, October 5, 2026 · Harvest picnic", "street_address": "100 Main St",
             "address_excerpt": "Visit us at 100 Main St, Sacramento", "checked_at": "2026-10-22T01:00:00Z"}
    _write(ret / "new_candidates_WP0006.csv", cols, [first])
    _write(ret / "new_candidates_WP0014.csv", cols, [again])
    bs.build_candidates()
    rows = list(csv.DictReader((seeds / "muse_candidates.csv").open(encoding="utf-8")))
    assert len(rows) == 1
    r = rows[0]
    assert (r["status"], r["street_address"], r["task"], r["last_pass"], r["source_file"]) == \
        ("active", "100 Main St", "WP0006", "WP0014", "new_candidates_WP0014.csv")


def test_a_recheck_row_that_leaves_identity_fields_blank_keeps_the_earlier_ones(tmp_path, monkeypatch):
    """The re-check input omits state, so its output has a blank state; the
    discovery row's identity/locality must survive that overwrite. zip and
    denomination are facts that a re-check may deliberately blank under the
    source rules, so they stay blank."""
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    ret.mkdir()
    seeds.mkdir()
    for name, val in (("RET", ret), ("SEEDS", seeds), ("CANDIDATE_FILES", [])):
        monkeypatch.setattr(bs, name, val)
    cols = ["candidate_ref", "task", "candidate_name", "city", "state", "zip", "denomination_stated",
            "status", "status_source_url", "status_excerpt", "street_address", "address_excerpt",
            "found_via", "match_confidence", "checked_at", "notes"]
    first = dict(candidate_ref="WP0006-001", task="WP0006", candidate_name="Grace Church", city="Sacramento",
                 state="CA", zip="95814", denomination_stated="Baptist", status="unresolved",
                 status_source_url="", status_excerpt="", street_address="", address_excerpt="",
                 found_via="web_search", match_confidence="medium", checked_at="2026-10-21T21:00:00Z", notes="")
    again = {**first, "task": "WP0014", "candidate_name": "", "city": "", "state": "", "zip": "",
             "denomination_stated": "", "status": "active",
             "status_source_url": "https://grace.example.org/events",
             "status_excerpt": "Sunday, October 5, 2026 · Harvest picnic",
             "checked_at": "2026-10-22T01:00:00Z"}
    _write(ret / "new_candidates_WP0006.csv", cols, [first])
    _write(ret / "new_candidates_WP0014.csv", cols, [again])
    bs.build_candidates()
    r = list(csv.DictReader((seeds / "muse_candidates.csv").open(encoding="utf-8")))[0]
    assert (r["candidate_name"], r["city"], r["state"]) == ("Grace Church", "Sacramento", "CA")
    assert (r["zip"], r["denomination_stated"], r["status"]) == ("", "", "active")


def test_a_candidate_found_again_points_at_its_published_first_candidate(tmp_path, monkeypatch):
    """#80: once published, the first candidate is no directory church_id, so the later
    one is marked against the candidate; without a Muse match id it would publish twice."""
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    ret.mkdir()
    seeds.mkdir()
    for name, val in (("RET", ret), ("SEEDS", seeds), ("CANDIDATE_FILES", [])):
        monkeypatch.setattr(bs, name, val)
    monkeypatch.setattr(bs, "CANDIDATE_DUPLICATES_OF_CANDIDATE", {"WP0099-001": "F-001"})
    cols = ["candidate_ref", "task", "candidate_name", "city", "status", "found_via", "match_confidence",
            "checked_at", "notes", "possible_match_id"]
    base = dict(task="WP0099", city="Berkeley", status="active", found_via="web_search", match_confidence="low",
                checked_at="2026-10-22T01:00:00Z", notes="", possible_match_id="")
    _write(ret / "new_candidates_WP0099.csv", cols, [
        {**base, "candidate_ref": "WP0099-001", "candidate_name": "Found Again"},
        {**base, "candidate_ref": "WP0099-002", "candidate_name": "Muse Match", "possible_match_id": "F-002"},
        {**base, "candidate_ref": "WP0099-003", "candidate_name": "Really New"}])
    bs.build_candidates()
    rows = {r["candidate_id"]: r for r in csv.DictReader((seeds / "muse_candidates.csv").open(encoding="utf-8"))}
    assert {k: r["possible_match_candidate_id"] for k, r in rows.items()} == {
        "WP0099-001": "F-001", "WP0099-002": "F-002", "WP0099-003": ""}


# --- Brief v3.5 currency rule: facts from sources older than 12 months stay blank ---------

def test_stale_facts_are_blanked_only_while_they_cite_the_old_source(monkeypatch):
    monkeypatch.setitem(bs.STALE_CANDIDATE_FACTS, ("X-001", "address"), "https://old.example/2022.pdf")
    row = {"street_address": "1 Main St", "zip": "90001", "city": "Downey",
           "address_source_url": "https://old.example/2022.pdf", "address_excerpt": "1 Main St",
           "phone": "555-0100", "phone_source_url": "https://old.example/2022.pdf"}
    out = bs.drop_stale_facts(row, "X-001")
    assert out["street_address"] == out["zip"] == out["address_source_url"] == ""
    assert out["city"] == "Downey" and out["phone"] == "555-0100"  # city is input; phone not listed
    recited = bs.drop_stale_facts({**row, "address_source_url": "https://new.example/2026"}, "X-001")
    assert recited["street_address"] == "1 Main St"


# --- The store gets the manifest with its seeds, or nothing ------------------------
# The desktop's private seeds are symlinks into the store, so build_seeds writes
# them there; muse_manifest.csv is generated locally and also written into the
# store generation. The Mac rebuild read new store results with an old store
# manifest and failed
# assert_one_muse_row_per_manifest_church (2026-12-13).

def _linked_checkout(tmp_path, monkeypatch):
    seeds, store = tmp_path / "seeds", tmp_path / "store"
    seeds.mkdir()
    store.mkdir()
    for name in ("muse_results.csv", "muse_manifest.csv"):
        (store / name).write_text("church_id\nold\n", encoding="utf-8")
    (seeds / "muse_results.csv").symlink_to(store / "muse_results.csv")
    (seeds / "muse_manifest.csv").write_text("church_id\nold\n", encoding="utf-8")
    monkeypatch.setattr(bs, "SEEDS", seeds)
    return seeds, store


def _build(rows, fail_after_manifest=False):
    def build_all():
        bs.write("muse_manifest.csv", ["church_id"], rows)
        if fail_after_manifest:
            raise RuntimeError("build failed")
        bs.write("muse_results.csv", ["church_id"], rows)
    return build_all


def test_store_gets_the_manifest_with_its_seeds(tmp_path, monkeypatch):
    seeds, store = _linked_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(bs, "build_all", _build([{"church_id": "1"}, {"church_id": "2"}]))
    bs.build_and_publish()
    new = "church_id\n1\n2\n"
    assert (seeds / "muse_results.csv").is_symlink()
    assert (store / "muse_results.csv").read_text(encoding="utf-8").replace("\r", "") == new
    assert (store / "muse_manifest.csv").read_text(encoding="utf-8").replace("\r", "") == new
    assert (seeds / "muse_manifest.csv").read_text(encoding="utf-8").replace("\r", "") == new
    assert not list(store.glob(".*.tmp")) and not list(seeds.glob(".*.tmp"))
    assert bs.STAGED is None


def test_a_failed_build_publishes_nothing(tmp_path, monkeypatch):
    seeds, store = _linked_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(bs, "build_all", _build([{"church_id": "1"}], fail_after_manifest=True))
    with pytest.raises(RuntimeError):
        bs.build_and_publish()
    for path in (store / "muse_results.csv", store / "muse_manifest.csv", seeds / "muse_manifest.csv"):
        assert path.read_text(encoding="utf-8") == "church_id\nold\n"
    assert not list(store.glob(".*.tmp")) and not list(seeds.glob(".*.tmp"))
    assert bs.STAGED is None


def test_unlinked_checkout_writes_only_its_own_seeds(tmp_path, monkeypatch):
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    monkeypatch.setattr(bs, "SEEDS", seeds)
    monkeypatch.setattr(bs, "build_all", _build([{"church_id": "1"}]))
    assert bs.store_seeds_dir() is None
    bs.build_and_publish()
    assert sorted(p.name for p in seeds.iterdir()) == ["muse_manifest.csv", "muse_results.csv"]


# --- A store generation is published as one unit (#175 new reproduction) ----------
# #176 staged every seed and then renamed them one at a time. A rename that failed
# at EDEADLK could leave the first seed new and the second old; a concurrent reader
# could see the same mix. A store generation is now immutable and switched by one
# atomic rename of its current pointer; readers pin that pointer once.

STORE_SEEDS_FOR_GENERATION = ("muse_manifest.csv", "muse_results.csv", "muse_candidates.csv")


def _generation_checkout(root: Path, monkeypatch):
    seeds, store = root / "seeds", root / "store"
    seeds.mkdir(parents=True)
    store.mkdir()
    old = "church_id\nold\n"
    for name in STORE_SEEDS_FOR_GENERATION:
        (store / name).write_text(old, encoding="utf-8")
    for name in STORE_SEEDS_FOR_GENERATION:
        if name == "muse_manifest.csv":
            (seeds / name).write_text(old, encoding="utf-8")
        else:
            (seeds / name).symlink_to(store / name)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    return seeds, store


def _write_new_generation(identifier: str):
    def build_all():
        for name in STORE_SEEDS_FOR_GENERATION:
            bs.write(name, ["church_id"], [{"church_id": identifier}])
    return build_all


def _generation_state(seeds: Path, store: Path) -> set[str]:
    """Every seed view a checkout or store reader can take in one generation."""
    values = set()
    generation = bs.current_store_generation(store)
    for name in STORE_SEEDS_FOR_GENERATION:
        values.add((store / name).read_text(encoding="utf-8").replace("\r", ""))
        values.add((seeds / name).read_text(encoding="utf-8").replace("\r", ""))
        values.add((generation / name).read_text(encoding="utf-8").replace("\r", ""))
    return values


def _assert_no_temp_files(root: Path) -> None:
    assert not [p for p in root.rglob("*") if p.name.endswith(".tmp")], list(root.rglob("*"))


def _assert_no_store_symlinks(store: Path) -> None:
    links = [p for p in store.rglob("*") if p.is_symlink()]
    assert not links, links


def test_a_rename_failure_at_any_point_leaves_one_complete_store_generation(tmp_path, monkeypatch):
    real_replace = bs.os.replace
    saw_failure = False
    for fail_at in range(1, 30):
        root = tmp_path / f"run-{fail_at}"
        seeds, store = _generation_checkout(root, monkeypatch)
        monkeypatch.setattr(bs, "build_all", _write_new_generation("new"))
        calls = {"n": 0}

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == fail_at:
                raise OSError(errno.EDEADLK, "deadlock injected")
            return real_replace(src, dst)

        monkeypatch.setattr(bs.os, "replace", flaky_replace)
        try:
            bs.build_and_publish()
        except OSError as exc:
            assert exc.errno == errno.EDEADLK
            saw_failure = True
            expected = {"church_id\nold\n"}
        else:
            expected = {"church_id\nnew\n"}
            assert calls["n"] < fail_at, "the successful run should not hit the injected failure"
        assert _generation_state(seeds, store) == expected
        _assert_no_temp_files(root)
        _assert_no_store_symlinks(store)
        assert (store / ".current").is_file() == (expected == {"church_id\nnew\n"})
        assert not (store / ".current").is_symlink()
        assert bs.STAGED is None
        if expected == {"church_id\nnew\n"}:
            break
    else:
        pytest.fail("publishing never completed its renames")
    assert saw_failure, "the test must exercise an interrupted rename"


def test_a_concurrent_reader_pins_one_complete_generation(tmp_path, monkeypatch):
    seeds, store = _generation_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(bs, "build_all", _write_new_generation("gen-0"))
    bs.build_and_publish()

    stop = threading.Event()
    started = threading.Event()
    mismatches = []
    seen = set()

    def reader():
        while not stop.is_set() or not seen:
            generation = bs.current_store_generation(store)
            manifest = (generation / "muse_manifest.csv").read_text(encoding="utf-8")
            results = (generation / "muse_results.csv").read_text(encoding="utf-8")
            candidates = (generation / "muse_candidates.csv").read_text(encoding="utf-8")
            if not (manifest == results == candidates):
                mismatches.append((manifest, results, candidates))
            seen.add(manifest)
            started.set()
            if len(seen) > 1 and stop.is_set():
                break

    thread = threading.Thread(target=reader)
    thread.start()
    assert started.wait(timeout=5), "the reader never read the first generation"
    try:
        for i in range(1, 25):
            monkeypatch.setattr(bs, "build_all", _write_new_generation(f"gen-{i}"))
            bs.build_and_publish()
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not mismatches, mismatches[:3]
    assert len(seen) > 1
    assert _generation_state(seeds, store) == {f"church_id\ngen-24\n"}
    _assert_no_store_symlinks(store)
    _assert_no_temp_files(tmp_path)


def test_store_publication_is_drive_safe_pointer_file(tmp_path, monkeypatch):
    seeds, store = _generation_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(bs, "build_all", _write_new_generation("new"))
    bs.build_and_publish()

    current = store / ".current"
    assert current.is_file() and not current.is_symlink()
    generation_id = current.read_text(encoding="utf-8").strip()
    assert generation_id
    generation = store / ".generations" / generation_id
    assert generation.is_dir()
    for name in STORE_SEEDS_FOR_GENERATION:
        assert (generation / name).read_text(encoding="utf-8").replace("\r", "") == "church_id\nnew\n"
        flat = store / name
        assert flat.is_file() and not flat.is_symlink()
        assert flat.read_text(encoding="utf-8").replace("\r", "") == "church_id\nnew\n"
    _assert_no_store_symlinks(store)

    # A Drive-style copy that cannot preserve symlinks still reads one generation.
    copied = tmp_path / "drive-copy"
    shutil.copytree(store, copied)
    pinned = bs.current_store_generation(copied)
    assert pinned == (copied / ".generations" / generation_id).resolve()
    for name in STORE_SEEDS_FOR_GENERATION:
        assert (pinned / name).read_text(encoding="utf-8").replace("\r", "") == "church_id\nnew\n"
    _assert_no_temp_files(tmp_path)


# --- Intake guard: never silently drop a received return or a missing re-check ----

RECEIVED_COLS = ["file", "wp_id", "received_at", "done_sha256"]
CHECK_COLS = ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at",
              "fact_fingerprint"]


def _guard_fixture(tmp_path, monkeypatch):
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    (ret / "recheck").mkdir(parents=True)
    seeds.mkdir()
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    monkeypatch.setattr(bs, "REGISTRY", None)
    bs._RECEIVED_CACHE.clear()
    return ret, seeds


def _received(path, *wp_ids):
    _write(path, RECEIVED_COLS, [
        {"file": f"results_{wp.replace('-', '')}.csv", "wp_id": wp,
         "received_at": "2026-12-14T00:00:00Z", "done_sha256": "x"}
        for wp in wp_ids
    ])


def _return_and_check(ret, wp):
    tag = wp.replace("-", "")
    _write(ret / f"results_{tag}.csv", ["church_id"], [{"church_id": "1"}])
    _write(ret / "recheck" / f"results_{tag}.csv", CHECK_COLS, [])


def test_guard_stops_when_a_received_package_has_no_return_file(tmp_path, monkeypatch, capsys):
    ret, _ = _guard_fixture(tmp_path, monkeypatch)
    _received(ret / "received.csv", "WP-0001", "WP-0516", "WP-0967")
    _return_and_check(ret, "WP-0001")

    assert bs.main(["--returns", str(ret), "--check-inputs"]) == 1
    err = capsys.readouterr().err
    assert "2 received package(s) have no return file" in err
    assert "WP-0516" in err and "WP-0967" in err
    assert "WP-0001" not in err
    assert "results_WP0516" not in err  # package ids and counts only


def test_guard_stops_when_a_processed_package_has_no_recheck(tmp_path, monkeypatch, capsys):
    ret, _ = _guard_fixture(tmp_path, monkeypatch)
    _received(ret / "received.csv", "WP-0220", "WP-0221")
    _return_and_check(ret, "WP-0220")
    _write(ret / "results_WP0221.csv", ["church_id"], [{"church_id": "1"}])

    assert bs.main(["--returns", str(ret), "--check-inputs"]) == 1
    err = capsys.readouterr().err
    assert "1 processed package(s) have no re-check file" in err
    assert "WP-0221" in err and "WP-0220" not in err
    assert "results_WP0221" not in err


def test_guard_accepts_complete_packages_and_lead_outcomes_need_no_recheck(
        tmp_path, monkeypatch, capsys):
    ret, _ = _guard_fixture(tmp_path, monkeypatch)
    _return_and_check(ret, "WP-0001")
    _write(ret / "lead_outcomes_WP0002.csv", ["lead_id"], [{"lead_id": "WP0002-001"}])
    _write(ret / "received.csv", RECEIVED_COLS, [
        {"file": "results_WP0001.csv", "wp_id": "WP-0001",
         "received_at": "2026-12-14T00:00:00Z", "done_sha256": "a"},
        {"file": "lead_outcomes_WP0002.csv", "wp_id": "WP-0002",
         "received_at": "2026-12-14T00:00:00Z", "done_sha256": "b"},
    ])
    bs._RECEIVED_CACHE.clear()

    assert bs.main(["--returns", str(ret), "--check-inputs"]) == 0
    assert capsys.readouterr().err == ""


def test_guard_override_flag_is_off_by_default_and_allows_the_build_to_proceed(
        tmp_path, monkeypatch, capsys):
    ret, _ = _guard_fixture(tmp_path, monkeypatch)
    _received(ret / "received.csv", "WP-0516")

    assert bs.main(["--returns", str(ret), "--check-inputs"]) == 1
    assert "have no return file" in capsys.readouterr().err
    assert bs.main(["--returns", str(ret), "--check-inputs", "--allow-missing-inputs"]) == 0
    assert "override enabled" in capsys.readouterr().err


def test_a_guard_stop_publishes_no_store_generation(tmp_path, monkeypatch):
    seeds, store = _linked_checkout(tmp_path, monkeypatch)
    ret = tmp_path / "returns"
    ret.mkdir()
    _received(ret / "received.csv", "WP-0516")
    monkeypatch.setattr(bs, "RET", ret)
    monkeypatch.setattr(bs, "REGISTRY", None)
    bs._RECEIVED_CACHE.clear()

    with pytest.raises(bs.IntakeGuardError) as exc:
        bs.build_and_publish()
    assert "WP-0516" in str(exc.value)
    assert (store / "muse_results.csv").read_text(encoding="utf-8") == "church_id\nold\n"
    assert (store / "muse_manifest.csv").read_text(encoding="utf-8") == "church_id\nold\n"
    assert not (store / ".generations").exists() and not (store / ".current").exists()
    assert bs.STAGED is None


# --- Missing/unclear new answer keeps the stored fact, proof and date per field ----

CARRY_RESULT_COLS = [
    "church_id", "status", "status_source_url", "status_source_type", "status_excerpt",
    "street_address", "city", "state", "zip", "address_source_url", "address_source_type",
    "address_excerpt", "address_is_worship_location", "phone", "phone_source_url",
    "phone_source_type", "phone_excerpt", "service_times_verbatim", "service_languages",
    "service_source_url", "service_source_type", "service_excerpt", "kids_program_verbatim",
    "kids_source_url", "kids_source_type", "kids_excerpt", "official_url", "url_evidence",
    "call_first_note_blocked", "call_first_pre2023_stale", "checked_at", "notes",
]
CARRY_ROW = {
    "church_id": "1", "status": "active", "status_source_url": "https://one.example/events",
    "status_source_type": "own_site", "status_excerpt": "Sunday, November 1, 2026 worship",
    "street_address": "100 Main St", "city": "San Mateo", "state": "CA", "zip": "94401",
    "address_source_url": "https://one.example/contact", "address_source_type": "own_site",
    "address_excerpt": "100 Main St, San Mateo", "address_is_worship_location": "yes",
    "phone": "(650) 555-0100", "phone_source_url": "https://one.example/contact",
    "phone_source_type": "own_site", "phone_excerpt": "Call (650) 555-0100",
    "service_times_verbatim": "Sunday 10:00 am", "service_languages": "English",
    "service_source_url": "https://one.example/visit", "service_source_type": "own_site",
    "service_excerpt": "Sunday 10:00 am worship",
    "kids_program_verbatim": "Sunday nursery", "kids_source_url": "https://one.example/kids",
    "kids_source_type": "own_site", "kids_excerpt": "Sunday nursery for children",
    "official_url": "https://one.example", "url_evidence": "address_matches",
    "checked_at": "2026-10-20T00:00:00Z", "notes": "",
}


def _carry_env(tmp_path, monkeypatch):
    ret, seeds = tmp_path / "returns", tmp_path / "seeds"
    (ret / "recheck").mkdir(parents=True)
    seeds.mkdir()
    for name, val in (("RET", ret), ("SEEDS", seeds), ("EXPORTS", tmp_path / "exports")):
        monkeypatch.setattr(bs, name, val)
    return ret, seeds


def _write_check(ret, source, checks):
    _write(ret / "recheck" / source,
           ["row_key", "group", "verdict", "http_status", "match_mode", "checked_at", "fact_fingerprint"],
           checks)


def test_missing_fact_groups_keep_old_value_proof_and_date(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [CARRY_ROW])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(CARRY_ROW, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    # Later answer is unresolved and omits every fact group.
    later = {c: "" for c in CARRY_RESULT_COLS}
    later.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [later])
    carried = {}
    files, fps = bs.build_results({"1": "WP1000"}, carried_files=carried)
    bs.build_source_checks(files, {}, fps, carried_files=carried)
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["status"] == "active" and row["street_address"] == "100 Main St"
    assert row["address_source_url"] == "https://one.example/contact"
    assert fps[("1", "address")] == bs.fact_fingerprint(CARRY_ROW, "address")
    assert row["phone"] == "(650) 555-0100" and row["official_url"] == "https://one.example"
    assert row["checked_at"] == "2026-10-20T00:00:00Z"  # whole row carried
    checks = {(r["fact_group"]): r for r in csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8"))}
    assert {g for g in ("status", "address", "phone", "service", "kids")} <= set(checks)
    assert checks["address"]["verdict"] == "verified" and checks["address"]["checked_at"] == "2026-10-20T00:00:00Z"


def test_good_fields_from_same_row_still_replace_and_are_rechecked(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW)
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "service")
    ])
    new = {c: "" for c in CARRY_RESULT_COLS}
    new.update({"church_id": "1", "status": "active", "status_source_url": "https://one.example/events",
                "status_source_type": "own_site", "status_excerpt": "Sunday, November 1, 2026 worship",
                "service_times_verbatim": "Sunday 9:00 am", "service_languages": "Spanish",
                "service_source_url": "https://one.example/visit", "service_source_type": "own_site",
                "service_excerpt": "Sunday 9:00 am Spanish worship", "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [new])
    _write_check(ret, "results_WP1001.csv", [
        {"row_key": "1", "group": "service", "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-12-01T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(new, "service")}
    ])
    carried = {}
    files, fps = bs.build_results({"1": "WP1000"}, carried_files=carried)
    bs.build_source_checks(files, {}, fps, carried_files=carried)
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["street_address"] == "100 Main St"       # missing address carried
    assert row["service_times_verbatim"] == "Sunday 9:00 am"  # good new field goes through
    assert row["service_languages"] == "Spanish"
    checks = {r["fact_group"]: r for r in csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8"))}
    assert checks["address"]["checked_at"] == "2026-10-20T00:00:00Z"
    assert checks["service"]["checked_at"] == "2026-12-01T00:00:00Z"


@pytest.mark.parametrize("patch", [
    {"status": "closed"},
    {"notes": "Church merged: moved to another congregation"},
    {"notes": "The church ceased meeting at this location"},          # computed note hold
    {"notes": "Latest date: 2019"},                           # computed pre-2023 hold
])
def test_true_closed_hidden_and_hold_answers_do_not_carry(tmp_path, monkeypatch, patch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [CARRY_ROW])
    later = {c: "" for c in CARRY_RESULT_COLS}
    later.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z", **patch})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [later])
    bs.build_results({"1": "A"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["status"] != "active"
    assert row["street_address"] == "" and row["phone"] == ""


def test_candidate_missing_address_carries_stored_group(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    cols = ["candidate_ref", "task", "candidate_name", "city", "state", "zip", "status",
            "status_source_url", "status_source_type", "status_excerpt", "street_address",
            "address_source_url", "address_source_type", "address_excerpt",
            "address_is_worship_location", "phone", "phone_source_url", "phone_source_type",
            "phone_excerpt", "checked_at", "notes"]
    first = {"candidate_ref": "WP1000-001", "task": "WP1000", "candidate_name": "Grace Church",
             "city": "Sacramento", "state": "CA", "zip": "95814", "status": "active",
             "status_source_url": "https://grace.example/events", "status_source_type": "own_site",
             "status_excerpt": "Sunday, November 1, 2026 worship", "street_address": "10 Main St",
             "address_source_url": "https://grace.example/contact", "address_source_type": "own_site",
             "address_excerpt": "10 Main St, Sacramento", "address_is_worship_location": "yes",
             "phone": "(916) 555-0100", "phone_source_url": "https://grace.example/contact",
             "phone_source_type": "own_site", "phone_excerpt": "Call (916) 555-0100",
             "checked_at": "2026-10-20T00:00:00Z", "notes": ""}
    _write(ret / "new_candidates_WP1000.csv", cols, [first])
    _write_check(ret, "new_candidates_WP1000.csv", [
        {"row_key": "WP1000-001", "group": "candidate", "verdict": "verified", "http_status": "200",
         "match_mode": "exact", "checked_at": "2026-10-20T00:00:00Z",
         "fact_fingerprint": bs.fact_fingerprint(first, "address")}
    ])
    second = {**{c: "" for c in cols}, "candidate_ref": "WP1000-001", "task": "WP1001",
              "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"}
    _write(ret / "new_candidates_WP1001.csv", cols, [second])
    bs.build_candidates()
    row = list(csv.DictReader((seeds / "muse_candidates.csv").open(encoding="utf-8")))[0]
    assert row["street_address"] == "10 Main St" and row["address_source_url"] == "https://grace.example/contact"
    assert row["phone"] == "(916) 555-0100"

def test_clean_unresolved_answer_with_new_address_clears_old_note_hold(tmp_path, monkeypatch):
    """S2: a fresh unresolved pass with a proven address settles old carried note holds."""
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW, notes="Address conflict: venue was a different church; duplicate excluded",
               street_address="100 Main St", address_source_url="https://one.example/visit",
               address_excerpt="100 Main St, San Mateo")
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    later = {c: "" for c in CARRY_RESULT_COLS}
    later.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z",
                  "street_address": "200 Oak Ave", "address_source_url": "https://one.example/visit",
                  "address_excerpt": "200 Oak Ave, San Mateo", "notes": "activity checked: website=ok"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [later])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["street_address"] == "200 Oak Ave"
    assert row["notes_conflict"] == "false" and row["call_first_note_blocked"] == "false"


def test_old_conflict_and_hold_flags_carry_with_the_facts(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW, notes="Conflict: church merged into another congregation")
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    later = {c: "" for c in CARRY_RESULT_COLS}
    later.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [later])
    bs.build_results({"1": "A"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["street_address"] == "100 Main St"
    assert row["notes_conflict"] == "true" and row["call_first_note_blocked"] == "true"


def test_carried_groups_keep_their_own_old_date_when_row_has_a_new_field(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW)
    for col in ("kids_program_verbatim", "kids_source_url", "kids_source_type", "kids_excerpt"):
        old[col] = ""  # old row had no kids group
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    new = {c: "" for c in CARRY_RESULT_COLS}
    new.update({"church_id": "1", "status": "unresolved",
                "phone": "(650) 555-0199", "phone_source_url": "https://one.example/contact",
                "phone_source_type": "own_site", "phone_excerpt": "Call (650) 555-0199",
                "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [new])
    bs.build_results({"1": "A"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["checked_at"] == "2026-12-01T00:00:00Z"
    assert row["status_checked_at"] == "2026-10-20T00:00:00Z"
    assert row["address_checked_at"] == "2026-10-20T00:00:00Z"
    assert row["service_checked_at"] == "2026-10-20T00:00:00Z"
    assert row["website_checked_at"] == "2026-10-20T00:00:00Z"
    assert row["phone_checked_at"] == "2026-12-01T00:00:00Z"
    assert row["kids_checked_at"] == ""


def test_carried_holds_survive_benign_followup_notes_and_third_pass(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    raw_cols = [c for c in CARRY_RESULT_COLS if c not in ("call_first_note_blocked", "call_first_pre2023_stale")]
    r1 = {**CARRY_ROW, "church_id": "1", "notes": "Conflict: different church at this address"}
    r2 = {**CARRY_ROW, "church_id": "2", "notes": "Last post 2021"}
    r3 = {**CARRY_ROW, "church_id": "3", "phone": "(650) 555-0100",
          "notes": "Pastor's personal cell — personal number withheld"}
    _write(ret / "results_WP1000.csv", raw_cols, [r1, r2, r3])
    # Pass 2 has benign non-empty notes (standard for unresolved rows) and leaves facts blank;
    # church 3 supplies a fresh office phone while carrying address.
    p2 = [
        {**{c: "" for c in raw_cols}, "church_id": "1", "status": "unresolved",
         "checked_at": "2026-12-01T00:00:00Z", "notes": "activity checked: website=failed"},
        {**{c: "" for c in raw_cols}, "church_id": "2", "status": "unresolved",
         "checked_at": "2026-12-01T00:00:00Z", "notes": "activity checked: website=failed"},
        {**{c: "" for c in raw_cols}, "church_id": "3", "status": "unresolved",
         "phone": "(650) 555-0199", "phone_source_url": "https://one.example/contact",
         "phone_source_type": "own_site", "phone_excerpt": "Office: (650) 555-0199",
         "checked_at": "2026-12-01T00:00:00Z", "notes": ""},
    ]
    _write(ret / "results_WP1001.csv", raw_cols, p2)
    p3 = [
        {**{c: "" for c in raw_cols}, "church_id": cid, "status": "unresolved",
         "checked_at": "2026-12-15T00:00:00Z", "notes": ""}
        for cid in ("1", "2")
    ]
    _write(ret / "results_WP1002.csv", raw_cols, p3)
    bs.build_results({"1": "WP1000", "2": "WP1000", "3": "WP1000"})
    rows = {r["church_id"]: r for r in csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8"))}
    assert rows["1"]["notes_conflict"] == "true" and rows["1"]["call_first_note_blocked"] == "true"
    assert rows["2"]["call_first_pre2023_stale"] == "true"
    assert rows["3"]["street_address"] == "100 Main St"
    assert rows["3"]["phone"] == "(650) 555-0199"  # fresh office phone not wiped by old personal-phone note


def test_unreliable_old_checked_at_and_three_pass_replace(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    raw_cols = [c for c in CARRY_RESULT_COLS if c not in ("call_first_note_blocked", "call_first_pre2023_stale")]
    r1_old = {**CARRY_ROW, "church_id": "1", "checked_at": "2026-10-19T17:40:00Z"}  # UNRELIABLE_STAMPS -> blanked
    r2_old = {**CARRY_ROW, "church_id": "2"}
    _write(ret / "results_WP1000.csv", raw_cols, [r1_old, r2_old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "2", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(r2_old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    # Pass 2: blank follow-up carries both rows.
    _write(ret / "results_WP1001.csv", raw_cols, [
        {**{c: "" for c in raw_cols}, "church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"},
        {**{c: "" for c in raw_cols}, "church_id": "2", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"},
    ])
    # Pass 3: church 2 gets a fresh verified address (must clear carried_files from Pass 2).
    r2_fresh = {**r2_old, "street_address": "200 Oak Ave", "address_excerpt": "200 Oak Ave, San Mateo",
                "checked_at": "2026-12-15T00:00:00Z"}
    _write(ret / "results_WP1002.csv", raw_cols, [r2_fresh])
    _write_check(ret, "results_WP1002.csv", [
        {"row_key": "2", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-12-15T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(r2_fresh, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    carried = {}
    files, fps = bs.build_results({"1": "WP1000", "2": "WP1000"}, carried_files=carried)
    bs.build_source_checks(files, {}, fps, carried_files=carried)
    rows = {r["church_id"]: r for r in csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8"))}
    assert rows["1"]["checked_at"] == "" and rows["1"]["checked_at_reliable"] == "false"
    assert rows["1"]["status_checked_at"] == "" and rows["1"]["address_checked_at"] == ""
    checks = {(r["subject_id"], r["fact_group"]): r
              for r in csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8"))}
    assert checks[("2", "address")]["verdict"] == "verified"
    assert checks[("2", "address")]["checked_at"] == "2026-12-15T00:00:00Z"


@pytest.mark.parametrize("patch", [
    {"notes": "Website says congregation shut down"},
    {"status_excerpt": "© 2019 Grace Church"},
    {"entity_type": "non_christian"},
    {"duplicate_of_church_id": "99"},
])
def test_carry_blocked_on_real_raw_columns_without_computed_flag_headers(tmp_path, monkeypatch, patch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    raw_cols = [c for c in CARRY_RESULT_COLS if c not in ("call_first_note_blocked", "call_first_pre2023_stale")]
    raw_cols = raw_cols + ["entity_type", "duplicate_of_church_id"]
    _write(ret / "results_WP1000.csv", raw_cols, [CARRY_ROW])
    later = {c: "" for c in raw_cols}
    later.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z", **patch})
    _write(ret / "results_WP1001.csv", raw_cols, [later])
    bs.build_results({"1": "A"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["status"] != "active"
    assert row["street_address"] == "" and row["phone"] == ""


# --- Independent review of PR #271: each issue gets a failing test first ----

def _previous_source_check(seeds, row, cols):
    _write(seeds / "source_checks.csv", cols, [row])


def test_carried_verdict_fallback_needs_the_exact_fact_fingerprint(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW, phone="(650) 555-0100", phone_source_url="https://one.example/contact",
               phone_excerpt="Call (650) 555-0100")
    unchecked = {c: "" for c in CARRY_RESULT_COLS}
    unchecked.update({"church_id": "1", "status": "unresolved", "phone": "(415) 555-0999",
                      "phone_source_url": "https://unrelated.example/page", "phone_excerpt": "",
                      "checked_at": "2026-11-01T00:00:00Z"})
    blank = {c: "" for c in CARRY_RESULT_COLS}
    blank.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [unchecked])
    _write(ret / "results_WP1002.csv", CARRY_RESULT_COLS, [blank])
    _write_check(ret, "results_WP1001.csv", [])
    _write_check(ret, "results_WP1002.csv", [])
    base = {"subject_type": "church", "subject_id": "1", "fact_group": "phone",
            "verdict": "verified", "http_status": "200", "match_mode": "exact",
            "checked_at": "2026-09-01T00:00:00Z"}
    cols = ["subject_type", "subject_id", "fact_group", "verdict", "http_status",
            "match_mode", "checked_at"]
    # Old seed without a fingerprint, and a fingerprint for a different phone fact.
    for fingerprint in (None, bs.fact_fingerprint(old, "phone")):
        prior = dict(base)
        header = list(cols)
        if fingerprint is not None:
            prior["fact_fingerprint"] = fingerprint
            header.append("fact_fingerprint")
        _previous_source_check(seeds, prior, header)
        carried = {}
        files, fps = bs.build_results({"1": "A"}, carried_files=carried)
        bs.build_source_checks(files, {}, fps, carried_files=carried)
        rows = list(csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8")))
        assert not any(r["fact_group"] == "phone" and r["verdict"] == "verified" for r in rows)
        muse = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))
        assert muse[0]["phone"] == "(415) 555-0999"


def test_carried_verdict_fallback_still_uses_a_matching_fingerprint(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    unchecked = {c: "" for c in CARRY_RESULT_COLS}
    unchecked.update({"church_id": "1", "status": "unresolved", "phone": "(415) 555-0999",
                      "phone_source_url": "https://unrelated.example/page", "phone_excerpt": "",
                      "checked_at": "2026-11-01T00:00:00Z"})
    blank = {c: "" for c in CARRY_RESULT_COLS}
    blank.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [unchecked])
    _write(ret / "results_WP1002.csv", CARRY_RESULT_COLS, [blank])
    _write_check(ret, "results_WP1001.csv", [])
    _write_check(ret, "results_WP1002.csv", [])
    _previous_source_check(seeds, {
        "subject_type": "church", "subject_id": "1", "fact_group": "phone",
        "verdict": "verified", "http_status": "200", "match_mode": "exact",
        "checked_at": "2026-09-01T00:00:00Z",
        "fact_fingerprint": bs.fact_fingerprint(unchecked, "phone"),
    }, ["subject_type", "subject_id", "fact_group", "verdict", "http_status",
        "match_mode", "checked_at", "fact_fingerprint"])
    carried = {}
    files, fps = bs.build_results({"1": "A"}, carried_files=carried)
    bs.build_source_checks(files, {}, fps, carried_files=carried)
    rows = list(csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8")))
    phone = [r for r in rows if r["fact_group"] == "phone"]
    assert phone and phone[0]["verdict"] == "verified"


def test_later_clean_answer_clearing_old_hold_when_only_kids_missing(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW, notes="Conflict: church merged into another congregation")
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    clean = dict(CARRY_ROW)
    clean.update({
        "street_address": "200 Oak Ave", "address_excerpt": "200 Oak Ave, San Mateo",
        "address_source_url": "https://one.example/contact", "status": "active",
        "status_source_url": "https://one.example/events",
        "status_excerpt": "Sunday, December 1, 2026 worship",
        "checked_at": "2026-12-01T00:00:00Z", "notes": "",
        **{c: "" for c in ("kids_program_verbatim", "kids_source_url", "kids_source_type", "kids_excerpt")},
    })
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [clean])
    _write_check(ret, "results_WP1001.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-12-01T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(clean, g)}
        for g in ("status", "address", "service")
    ])
    carried = {}
    files, fps = bs.build_results({"1": "WP1000"}, carried_files=carried)
    bs.build_source_checks(files, {}, fps, carried_files=carried)
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["street_address"] == "200 Oak Ave"
    assert row["kids_program_verbatim"] == "Sunday nursery"
    assert row["notes_conflict"] == "false"
    assert row["call_first_note_blocked"] == "false"


CARRY_FB_COLS = CARRY_RESULT_COLS + ["facebook_page_url", "fb_page_evidence", "fb_last_post_date"]


def test_blank_status_keeps_a_new_facebook_page(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "facebook_page_url": "https://facebook.com/old",
           "fb_page_evidence": "posts_as_church", "fb_last_post_date": "2026-09-01"}
    _write(ret / "results_WP1000.csv", CARRY_FB_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    later = {c: "" for c in CARRY_FB_COLS}
    later.update({"church_id": "1", "status": "unresolved",
                  "facebook_page_url": "https://facebook.com/new",
                  "fb_page_evidence": "posts_as_church", "fb_last_post_date": "2026-11-01",
                  "checked_at": "2026-11-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_FB_COLS, [later])
    _write_check(ret, "results_WP1001.csv", [])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["facebook_page_url"] == "https://facebook.com/new"
    assert row["fb_last_post_date"] == "2026-11-01"
    assert row["facebook_checked_at"] == "2026-11-01T00:00:00Z"


def test_carried_old_facebook_page_keeps_its_own_check_date(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "facebook_page_url": "https://facebook.com/old",
           "fb_page_evidence": "posts_as_church", "fb_last_post_date": "2026-09-01",
           "checked_at": "2026-09-01T00:00:00Z"}
    _write(ret / "results_WP1000.csv", CARRY_FB_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-09-01T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    later = {c: "" for c in CARRY_FB_COLS}
    later.update({"church_id": "1", "status": "unresolved",
                  "official_url": "https://new.example", "url_evidence": "address_matches",
                  "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_FB_COLS, [later])
    _write_check(ret, "results_WP1001.csv", [])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["facebook_page_url"] == "https://facebook.com/old"
    assert row["facebook_checked_at"] == "2026-09-01T00:00:00Z"
    assert row["official_url"] == "https://new.example"
    assert row["website_checked_at"] == "2026-12-01T00:00:00Z"


def test_carried_group_keeps_raw_values_for_its_fingerprint(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = dict(CARRY_ROW, service_languages="english, spanish",
               service_excerpt="Sunday 10:00 am English and Spanish worship")
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    later = {c: "" for c in CARRY_RESULT_COLS}
    later.update({"church_id": "1", "status": "unresolved", "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [later])
    _write_check(ret, "results_WP1001.csv", [])
    carried = {}
    files, fps = bs.build_results({"1": "WP1000"}, carried_files=carried)
    bs.build_source_checks(files, {}, fps, carried_files=carried)
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["service_languages"] == "English;Spanish"
    assert fps[("1", "service")] == bs.fact_fingerprint(old, "service")
    checks = {r["fact_group"]: r
              for r in csv.DictReader((seeds / "source_checks.csv").open(encoding="utf-8"))}
    assert checks["service"]["verdict"] == "verified"


def test_old_personal_cell_note_does_not_wipe_a_new_office_phone(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "phone": "", "phone_source_url": "", "phone_source_type": "",
           "phone_excerpt": "", "notes": "Pastor's personal cell is 650-555-0101; call the office.",
           "checked_at": "2026-10-20T00:00:00Z"}
    _write(ret / "results_WP1000.csv", CARRY_RESULT_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    later = {c: "" for c in CARRY_RESULT_COLS}
    later.update({"church_id": "1", "status": "unresolved",
                  "phone": "(650) 555-0199", "phone_source_url": "https://one.example/contact",
                  "phone_source_type": "own_site", "phone_excerpt": "Church office: (650) 555-0199",
                  "checked_at": "2026-12-01T00:00:00Z", "notes": ""})
    _write(ret / "results_WP1001.csv", CARRY_RESULT_COLS, [later])
    _write_check(ret, "results_WP1001.csv", [])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["street_address"] == "100 Main St"
    assert row["phone"] == "(650) 555-0199"
    assert row["personal_phone_withheld"] == "false"


CARRY_META_COLS = CARRY_RESULT_COLS + ["entity_type", "duplicate_of_church_id"]


def test_blank_answer_with_unknown_entity_type_does_not_unhide_a_church(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "entity_type": "business", "notes": ""}
    _write(ret / "results_WP1000.csv", CARRY_META_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    later = {c: "" for c in CARRY_META_COLS}
    later.update({"church_id": "1", "status": "unresolved", "entity_type": "unknown",
                  "checked_at": "2026-12-01T00:00:00Z"})
    _write(ret / "results_WP1001.csv", CARRY_META_COLS, [later])
    _write_check(ret, "results_WP1001.csv", [])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["entity_type"] == "business"
    assert row["street_address"] == "100 Main St"


def test_blank_entity_type_with_new_facts_does_not_unhide_a_church(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "entity_type": "business", "notes": ""}
    _write(ret / "results_WP1000.csv", CARRY_META_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    later = dict(CARRY_ROW)
    later.update({"entity_type": "", "checked_at": "2026-12-01T00:00:00Z", "notes": ""})
    _write(ret / "results_WP1001.csv", CARRY_META_COLS, [later])
    _write_check(ret, "results_WP1001.csv", [])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["entity_type"] == "business"


# --- Second review: carried duplicate/identity fields must clear on a clean answer ---

CARRY_ID_COLS = CARRY_RESULT_COLS + ["entity_type", "duplicate_of_church_id", "match_confidence"]


def _clean_directory_answer(old):
    clean = dict(old)
    clean.update({
        "status": "active", "status_source_url": "https://one.example/events",
        "status_source_type": "own_site", "status_excerpt": "Sunday, December 1, 2026 worship",
        "street_address": "200 Oak Ave", "city": "San Mateo", "state": "CA", "zip": "94401",
        "address_source_url": "https://one.example/contact", "address_source_type": "own_site",
        "address_excerpt": "200 Oak Ave, San Mateo", "address_is_worship_location": "yes",
        "checked_at": "2026-12-01T00:00:00Z", "notes": "",
        "entity_type": "congregation", "duplicate_of_church_id": "", "match_confidence": "",
        **{c: "" for c in ("kids_program_verbatim", "kids_source_url", "kids_source_type", "kids_excerpt")},
    })
    return clean


def test_clean_answer_clears_old_duplicate_and_carried_identity_fields(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "entity_type": "congregation", "duplicate_of_church_id": "77",
           "match_confidence": "low", "notes": ""}
    _write(ret / "results_WP1000.csv", CARRY_ID_COLS, [old])
    _write_check(ret, "results_WP1000.csv", [
        {"row_key": "1", "group": g, "verdict": "verified", "http_status": "200", "match_mode": "exact",
         "checked_at": "2026-10-20T00:00:00Z", "fact_fingerprint": bs.fact_fingerprint(old, g)}
        for g in ("status", "address", "phone", "service", "kids")
    ])
    clean = _clean_directory_answer(old)
    _write(ret / "results_WP1001.csv", CARRY_ID_COLS, [clean])
    _write_check(ret, "results_WP1001.csv", [])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["status"] == "active" and row["street_address"] == "200 Oak Ave"
    assert row["entity_type"] == "congregation"
    assert row["duplicate_of_church_id"] == ""
    assert row["match_confidence"] == ""


@pytest.mark.parametrize("patch", [
    {"status": "active", "status_source_url": "", "status_excerpt": ""},
    {"street_address": "200 Oak Ave", "address_source_url": "", "address_excerpt": ""},
])
def test_old_duplicate_is_kept_when_new_answer_lacks_status_or_address_proof(tmp_path, monkeypatch, patch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    old = {**CARRY_ROW, "entity_type": "congregation", "duplicate_of_church_id": "77",
           "match_confidence": "low", "notes": ""}
    _write(ret / "results_WP1000.csv", CARRY_ID_COLS, [old])
    later = {c: "" for c in CARRY_ID_COLS}
    later.update({"church_id": "1", "status": "unresolved", "entity_type": "congregation",
                  "checked_at": "2026-12-01T00:00:00Z", "notes": ""})
    later.update(patch)
    _write(ret / "results_WP1001.csv", CARRY_ID_COLS, [later])
    bs.build_results({"1": "WP1000"})
    row = list(csv.DictReader((seeds / "muse_results.csv").open(encoding="utf-8")))[0]
    assert row["duplicate_of_church_id"] == "77"
    assert row["match_confidence"] == "low"


CARRY_CAND_COLS = [
    "candidate_ref", "task", "candidate_name", "city", "state", "zip", "status",
    "status_source_url", "status_source_type", "status_excerpt", "street_address",
    "address_source_url", "address_source_type", "address_excerpt",
    "address_is_worship_location", "phone", "phone_source_url", "phone_source_type",
    "phone_excerpt", "service_times_verbatim", "service_source_url", "service_source_type",
    "service_excerpt", "possible_match_id", "match_confidence", "checked_at", "notes",
]
CAND_ROW = {
    "candidate_ref": "WP9001-001", "task": "WP9001", "candidate_name": "Grace Church",
    "city": "Sacramento", "state": "CA", "zip": "95814", "status": "active",
    "status_source_url": "https://grace.example/events", "status_source_type": "own_site",
    "status_excerpt": "Sunday, November 1, 2026 worship", "street_address": "10 Main St",
    "address_source_url": "https://grace.example/contact", "address_source_type": "own_site",
    "address_excerpt": "10 Main St, Sacramento", "address_is_worship_location": "yes",
    "phone": "(916) 555-0100", "phone_source_url": "https://grace.example/contact",
    "phone_source_type": "own_site", "phone_excerpt": "Call (916) 555-0100",
    "service_times_verbatim": "Sunday 10:00 am", "service_source_url": "https://grace.example/visit",
    "service_source_type": "own_site", "service_excerpt": "Sunday 10:00 am worship",
    "possible_match_id": "76688", "match_confidence": "high",
    "checked_at": "2026-10-20T00:00:00Z", "notes": "",
}


def test_clean_candidate_answer_clears_possible_match_and_match_confidence(tmp_path, monkeypatch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    _write(ret / "new_candidates_WP9000.csv", CARRY_CAND_COLS, [dict(CAND_ROW)])
    clean = {c: "" for c in CARRY_CAND_COLS}
    clean.update({
        "candidate_ref": "WP9001-001", "task": "WP9001", "candidate_name": "Grace Church",
        "city": "Sacramento", "state": "CA", "zip": "95814", "status": "active",
        "status_source_url": "https://grace.example/events", "status_source_type": "own_site",
        "status_excerpt": "Sunday, December 1, 2026 worship", "street_address": "10 Main St",
        "address_source_url": "https://grace.example/contact", "address_source_type": "own_site",
        "address_excerpt": "10 Main St, Sacramento", "address_is_worship_location": "yes",
        "possibly_unused_placeholder": "", "checked_at": "2026-12-01T00:00:00Z", "notes": "",
    })
    clean.pop("possibly_unused_placeholder")
    _write(ret / "new_candidates_WP9001.csv", CARRY_CAND_COLS, [clean])
    bs.build_candidates()
    row = list(csv.DictReader((seeds / "muse_candidates.csv").open(encoding="utf-8")))[0]
    assert row["status"] == "active" and row["street_address"] == "10 Main St"
    assert row["possible_match_church_id"] == "" and row["possible_match_candidate_id"] == ""
    assert row["match_confidence"] == ""


@pytest.mark.parametrize("patch", [
    {"status": "unresolved", "status_source_url": "", "status_excerpt": ""},
    {"street_address": "10 Main St", "address_source_url": "", "address_excerpt": ""},
])
def test_old_candidate_possible_match_kept_without_status_and_address_proof(tmp_path, monkeypatch, patch):
    ret, seeds = _carry_env(tmp_path, monkeypatch)
    _write(ret / "new_candidates_WP9000.csv", CARRY_CAND_COLS, [dict(CAND_ROW)])
    later = {c: "" for c in CARRY_CAND_COLS}
    later.update({
        "candidate_ref": "WP9001-001", "task": "WP9001", "candidate_name": "Grace Church",
        "city": "Sacramento", "state": "CA", "zip": "95814",
        "checked_at": "2026-12-01T00:00:00Z", "notes": "",
    })
    later.update(patch)
    _write(ret / "new_candidates_WP9001.csv", CARRY_CAND_COLS, [later])
    bs.build_candidates()
    row = list(csv.DictReader((seeds / "muse_candidates.csv").open(encoding="utf-8")))[0]
    assert row["possible_match_church_id"] == "76688"
    assert row["match_confidence"] == "high"


def test_seed_column_check_detects_stale_checked_at_headers(tmp_path, monkeypatch):
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    expected = bs.expected_seed_columns()
    for name, cols in expected.items():
        (seeds / name).write_text(",".join(cols) + "\n", encoding="utf-8")
    monkeypatch.setattr(bs, "SEEDS", seeds)
    assert bs.stale_seed_columns() == []
    assert bs.main(["--check-seed-columns"]) == 0
    for name, dropped in (("muse_results.csv", "status_checked_at"),
                          ("muse_candidates.csv", "facebook_checked_at")):
        cols = [c for c in expected[name] if c != dropped]
        (seeds / name).write_text(",".join(cols) + "\n", encoding="utf-8")
    assert bs.stale_seed_columns() == ["muse_results.csv", "muse_candidates.csv"]
    assert bs.main(["--check-seed-columns"]) == 1

def test_history_bounds_keep_the_first_failure_after_the_last_success():
    entries = [
        ("2026-10-01T12:00:00Z", "verified"),
        ("2026-11-01T12:00:00Z", "fetch_failed"),
        ("2026-11-15T12:00:00Z", "fetch_failed"),
    ]
    assert bs._history_bounds(entries, "fetch_failed") == (
        "2026-11-01T12:00:00Z", "2026-10-01T12:00:00Z")
    assert bs._history_bounds(entries, "verified") == ("", "2026-10-01T12:00:00Z")
    # A new success resets the streak for a later failure.
    entries2 = entries + [("2026-12-01T12:00:00Z", "verified"),
                          ("2026-12-10T12:00:00Z", "not_found")]
    assert bs._history_bounds(entries2, "not_found") == (
        "2026-12-10T12:00:00Z", "2026-12-01T12:00:00Z")


def test_classify_source_types_own_denomination_and_aggregator():
    own = bs.classify_source_types({
        "official_url": "https://www.church.example/",
        "address_source_type": "other",
        "address_source_url": "https://church.example/visit",
        "status_source_type": "own_site",
        "status_source_url": "https://www.church.example/",
    })
    assert own == {"address_source_type": "own_site"}
    denom = bs.classify_source_types({
        "official_url": "https://local.churchofjesuschrist.org/en/us/tx/fort-worth",
        "address_source_type": "other",
        "address_source_url": "https://local.churchofjesuschrist.org/en/us/tx/fort-worth/",
        "status_source_type": "denomination",
        "status_source_url": "https://local.churchofjesuschrist.org/en/units/us/tx/fort-worth",
    })
    assert denom == {"address_source_type": "denomination"}
    # B2/R5: shared and denomination hosts never pass on host alone; path must match.
    assert bs.classify_source_types({
        "official_url": "https://local.churchofjesuschrist.org/en/us/tx/fort-worth",
        "address_source_type": "other",
        "address_source_url": "https://local.churchofjesuschrist.org/en/units/us/tx/fort-worth",
    }) == {}
    assert bs.classify_source_types({
        "official_url": "https://sites.google.com/view/grace-church",
        "address_source_type": "other",
        "address_source_url": "https://sites.google.com/view/another-church",
    }) == {}
    assert bs.classify_source_types({
        "official_url": "https://sites.google.com/view/grace-church/",
        "address_source_type": "other",
        "address_source_url": "https://www.sites.google.com/view/grace-church?authuser=0",
    }) == {"address_source_type": "own_site"}
    assert bs.classify_source_types({
        "official_url": "https://pccweb.ca/grace/",
        "address_source_type": "other",
        "address_source_url": "https://pccweb.ca/other/",
    }) == {}
    aggregator = bs.classify_source_types({
        "official_url": "https://church.example/",
        "address_source_type": "other",
        "address_source_url": "https://catholicconnect.io/church",
    })
    assert aggregator == {}
    assert bs.classify_source_types({
        "official_url": "https://church.example/",
        "address_source_type": "other",
        "address_source_url": "https://mn.gov/adresources/church",
    }) == {}
