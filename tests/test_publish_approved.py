"""scripts/publish_approved.py: publish only what the owner approved from one reviewed run."""
from __future__ import annotations

import datetime as dt
import json
import os

import pytest

from scripts import publish_approved as pa

RUN = set()


def decision(subject, reasons=(), kind="insert", changes=None):
    return {"kind": kind, "subject": subject, "church_id": None if kind == "insert" else 1,
            "changes": changes or [["name", "fill", None, "N"]], "reasons": sorted(reasons)}


@pytest.mark.parametrize("reasons, expected", [
    ((), "A"), (("low_match_confidence",), "B"), (("shared_address",), "C"),
    (("shared_address", "low_match_confidence"), "C"), (("possible_match",), None),
    (("replace",), None), (("identity_evidence_missing",), None)])
def test_sections_follow_row_level_reasons(reasons, expected):
    assert pa.section(decision("x", reasons), RUN) == expected


def test_run_level_reasons_do_not_move_a_row_out_of_a_section():
    run = {"d1_write", "auto_limit"}
    assert pa.section(decision("x", run | {"low_match_confidence"}), run) == "B"


def test_only_two_kinds_of_update_are_approvable():
    def update(subject, changes, reasons=()):
        return decision(subject, reasons, kind="update", changes=changes)
    denomination = [["denomination", "replace", "Roman Catholic", "Catholic"]]
    scope = [["scope_status", "fill", None, "pending"]]
    assert pa.section(update("M-1", denomination, ["replace"]), RUN) == "D"   # Muse row (candidate ref)
    assert pa.section(update("1", scope), RUN) == "E"                       # directory row (church_id)
    assert pa.section(update("1", denomination, ["replace"]), RUN) is None  # directory denomination
    assert pa.section(update("M-1", scope), RUN) is None
    assert pa.section(update("1", [["scope_status", "replace", "pending", "out_of_scope"]], ["replace"]), RUN) is None
    assert pa.section(update("M-1", denomination + [["phone", "fill", None, "1"]], ["replace"]), RUN) is None
    assert pa.section(update("M-1", [["latitude", "replace", 1.0, 2.0]], ["replace"]), RUN) is None
    # Inserts still never carry a D-1 field.
    assert pa.section(decision("x", changes=scope), RUN) is None


# ── Full-review rows approved one by one (no database) ────────────────────────

def _offline_run(tmp_path):
    """A reviewed run with one A insert, one E update and two full-review updates."""
    from scripts import publish_verified as publisher
    run_id = "pub-offline"
    plan = [
        {"kind": "insert", "subject": "ap-a", "church_id": None,
         "changes": [["name", "fill", None, "Alpha"]], "row": {"name": "Alpha"}},
        {"kind": "update", "subject": "7", "church_id": 7,
         "changes": [["scope_status", "fill", None, "pending"]], "row": {}},
        {"kind": "update", "subject": "8", "church_id": 8,
         "changes": [["service_times", "fill", None, "Sun 10am"], ["phone", "fill", None, "1"]], "row": {}},
        {"kind": "update", "subject": "9", "church_id": 9,
         "changes": [["address", "replace", "Main St", "1 Main St"]], "row": {}},
    ]
    diff = publisher.write_diff(plan, run_id, tmp_path)
    sha = pa._digest(diff.read_bytes())
    reasons = {"ap-a": [], "7": [], "8": [], "9": ["replace"]}
    rows = [{**{k: e[k] for k in ("kind", "subject", "church_id", "changes")},
             "reasons": sorted(reasons[e["subject"]] + ["d1_write"])} for e in plan]
    (tmp_path / "plan.json").write_text(json.dumps({"run_id": run_id, "diff_sha256": sha, "plan": plan}))
    (tmp_path / "rows.json").write_text(json.dumps({"run_id": run_id, "diff_sha256": sha, "rows": rows}))
    (tmp_path / "run.json").write_text(json.dumps({
        "run_id": run_id, "diff_sha256": sha, "run_reasons": ["d1_write"], "publish_log": [],
        "observed_at": dt.datetime.now(dt.timezone.utc).isoformat()}))
    return tmp_path


def test_full_review_rows_are_approved_by_name_only(tmp_path):
    d = _offline_run(tmp_path)
    approval = pa.approve(d, {"A"}, full_review=frozenset({"8", "9"}))
    assert (approval["A"], approval["full_review"], approval["approved"]) == (1, 2, 3)
    stored = json.loads((d / "approval.json").read_text())
    assert stored["full_review_subjects"] == ["8", "9"] and stored["subjects"] == ["8", "9", "ap-a"]
    _, entries = pa.verified_entries(d, 96)
    assert sorted(e["subject"] for e in entries) == ["8", "9", "ap-a"]  # section E row 7 not approved


def test_full_review_file_may_name_only_full_review_rows_of_the_run(tmp_path):
    d = _offline_run(tmp_path)
    with pytest.raises(SystemExit, match="section E; approve it with --sections"):
        pa.approve(d, set(), full_review=frozenset({"7"}))
    with pytest.raises(SystemExit, match="not a row of this run"):
        pa.approve(d, set(), full_review=frozenset({"8", "404"}))
    with pytest.raises(SystemExit, match="both approved and excluded"):
        pa.approve(d, {"E"}, exclude=frozenset({"8"}), full_review=frozenset({"8"}))
    assert not (d / "approval.json").exists()


@pytest.mark.parametrize("tamper, message", [
    ("subject_without_listing", "not in an approved section"),   # full-review row slipped into subjects
    ("listing_a_section_row", "not a full-review row"),          # a section row relabelled as reviewed
    ("listing_not_in_subjects", "missing from the approved subjects"),
])
def test_apply_rechecks_full_review_approval(tmp_path, tamper, message):
    d = _offline_run(tmp_path)
    pa.approve(d, {"A"}, full_review=frozenset({"8"}))
    approval = json.loads((d / "approval.json").read_text())
    if tamper == "subject_without_listing":
        approval["subjects"].append("9")
    elif tamper == "listing_a_section_row":
        approval["subjects"].append("7")
        approval["full_review_subjects"].append("7")
    else:
        approval["full_review_subjects"].append("9")
    (d / "approval.json").write_text(json.dumps(approval))
    with pytest.raises(SystemExit, match=message):
        pa.verified_entries(d, 96)


def test_read_subjects_skips_comments_and_refuses_repeats(tmp_path):
    f = tmp_path / "s.txt"
    f.write_text("# reviewed 2026-12-11\n8\n\n9  # address adds a house number\n")
    assert pa.read_subjects(f) == frozenset({"8", "9"})
    f.write_text("8\n8\n")
    with pytest.raises(SystemExit, match="twice"):
        pa.read_subjects(f)


def test_d1_set_aside_row_publishes_only_when_named_in_full_review(tmp_path):
    """A gate row with a D-1 write is outside every section; full-review names it."""
    from scripts import publish_verified as publisher
    run_id = "pub-d1-offline"
    plan = [
        {"kind": "insert", "subject": "ap-d1", "church_id": None,
         "changes": [["name", "fill", None, "Alpha"]], "row": {"name": "Alpha"}},
        {"kind": "update", "subject": "7", "church_id": 7,
         "changes": [["scope_status", "replace", "out_of_scope", "pending"]], "row": {}},
    ]
    diff = publisher.write_diff(plan, run_id, tmp_path)
    sha = pa._digest(diff.read_bytes())
    rows = [
        {"kind": "insert", "subject": "ap-d1", "church_id": None,
         "changes": plan[0]["changes"], "reasons": []},
        {"kind": "update", "subject": "7", "church_id": 7,
         "changes": plan[1]["changes"], "reasons": ["d1_write"]},
    ]
    (tmp_path / "plan.json").write_text(json.dumps({"run_id": run_id, "diff_sha256": sha, "plan": plan}))
    (tmp_path / "rows.json").write_text(json.dumps({"run_id": run_id, "diff_sha256": sha,
                                                    "rows": rows, "d1_held": [{"subject": "7"}]}))
    (tmp_path / "run.json").write_text(json.dumps({
        "run_id": run_id, "diff_sha256": sha, "run_reasons": [], "publish_log": [],
        "observed_at": dt.datetime.now(dt.timezone.utc).isoformat(), "d1_held": 1}))
    approval = pa.approve(tmp_path, {"A"})
    assert approval["approved"] == 1
    with pytest.raises(SystemExit, match="nothing to approve"):
        pa.approve(tmp_path, {"E"})  # not written; approval.json already exists though
    _, entries = pa.verified_entries(tmp_path, 96)
    assert [e["subject"] for e in entries] == ["ap-d1"]
    (tmp_path / "approval.json").unlink()
    pa.approve(tmp_path, set(), full_review=frozenset({"7"}))
    _, entries = pa.verified_entries(tmp_path, 96)
    assert [e["subject"] for e in entries] == ["7"]


def test_an_address_with_city_update_remains_full_review():
    row = {
        "kind": "update", "church_id": 7, "subject": "7", "reasons": ["replace"],
        "changes": [["address", "replace", "1 Old St", "2 New St"],
                    ["city", "replace", "Old Town", "New Town"]],
    }
    assert pa.section(row, set()) is None


# ── Real SQL: the full path from a gate dry run to production rows ─────────────

def _url():
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("isolated Postgres DATABASE_URL required")
    url = os.environ["DATABASE_URL"]
    assert "test" in url
    return url


@pytest.fixture
def reviewed_run(tmp_path, monkeypatch):
    """A gate dry run over three new congregations (A, B, C-pair) and one D-1 write."""
    import psycopg
    from scripts import publish_gate as g
    url = _url()
    with psycopg.connect(url, autocommit=True) as con:
        con.execute("CREATE SCHEMA analytics")
        last_log = con.execute("SELECT coalesce(max(id), 0) FROM publish_log").fetchone()[0]
        directory_id = con.execute("INSERT INTO churches (name, source) VALUES ('Approved fixture directory', 'osm') "
                                   "RETURNING church_id").fetchone()[0]
        con.execute("INSERT INTO churches (name, source, external_id, denomination, address, city, state, zip_code, "
                    "latitude, longitude) VALUES ('Epsilon Parish', 'muse', 'ap-d', 'Roman Catholic', '5 E St', "
                    "'Town', 'CA', '94000', 37.5, -122.1)")
        try:
            con.execute("CREATE TABLE analytics.mart_publish_churches (church_id bigint, scope_status text)")
            con.execute("INSERT INTO analytics.mart_publish_churches VALUES (%s, 'out_of_scope')", (directory_id,))
            con.execute("CREATE TABLE analytics.mart_publish_new (external_id text, name text, denomination text, "
                        "address text, city text, state text, zip_code text, latitude double precision, "
                        "longitude double precision, checked_at timestamptz, status_source_url text, "
                        "status_source_type text)")
            new = [("ap-a", "Alpha Church", "1 A St"), ("ap-b", "Beta Church", "2 B St"),
                   ("ap-c1", "Gamma Church", "3 C St"), ("ap-c2", "Delta Church", "3 C St")]
            for ref, name, address in new + [("ap-d", "Epsilon Parish", "5 E St")]:
                con.execute("INSERT INTO analytics.mart_publish_new VALUES (%s, %s, %s, %s, 'Town', 'CA', '94000', "
                            "37.5, -122.1, '2026-11-20T18:00:00Z', 'https://example.org/' || %s, 'website')",
                            (ref, name, "Catholic" if ref == "ap-d" else None, address, ref))
            con.execute("CREATE TABLE analytics.stg_muse_results (church_id bigint, entity_type text, muse_status text, "
                        "status_source_type text, status_source_url text, address_source_type text, "
                        "address_source_url text, duplicate_of_church_id bigint, current_name text, "
                        "street_address text, phone text, official_url text, source_file text, "
                        "personal_phone_withheld text)")
            con.execute("CREATE TABLE analytics.stg_muse_candidates (candidate_id text, possible_match_church_id bigint, "
                        "possible_match_candidate_id text, match_confidence text, personal_phone_withheld text)")
            for ref, conf in [("ap-a", "high"), ("ap-b", "low"), ("ap-c1", "high"), ("ap-c2", "high")]:
                con.execute("INSERT INTO analytics.stg_muse_candidates VALUES (%s, NULL, NULL, %s, 'no')", (ref, conf))
            monkeypatch.setenv("PUBLISH_DATABASE_URL", url)
            monkeypatch.setenv("ANALYTICS_DATABASE_URL", url)
            monkeypatch.setattr(g, "fetch_health", lambda _: {"read_only": False})
            receipt, results = tmp_path / "receipt.json", tmp_path / "run_results.json"
            receipt.write_text(json.dumps({"as_of_date": "2026-11-20"}))
            results.write_text(json.dumps({"results": [{"status": "pass"}]}))
            directory = tmp_path / "private"
            summary = g.dry_run(directory, receipt, results)
            assert summary["publish_gate"] == "pending"  # rows B, C and D wait for a person
            assert summary["publish_reason_d1_write"] == 0   # a pending fill does not hold the others
            monkeypatch.setattr(g, "fetch_health", lambda _: {"read_only": False})
            yield con, url, directory, directory_id
        finally:
            con.execute("DROP SCHEMA analytics CASCADE")
            con.execute("DELETE FROM church_fact_sources WHERE church_id IN "
                        "(SELECT church_id FROM churches WHERE external_id LIKE 'ap-%%')")
            con.execute("DELETE FROM publish_log WHERE id > %s", (last_log,))
            con.execute("DELETE FROM churches WHERE external_id LIKE 'ap-%%' OR church_id = %s", (directory_id,))


def _muse(con):
    """The congregations this fixture publishes (ap-d was published before the run)."""
    return dict(con.execute("SELECT external_id, name FROM churches WHERE source = 'muse' "
                            "AND external_id LIKE 'ap-%%' AND external_id <> 'ap-d'").fetchall())


def _updated(con, directory_id):
    return (con.execute("SELECT denomination, verified_by FROM churches WHERE external_id = 'ap-d'").fetchone(),
            con.execute("SELECT scope_status FROM churches WHERE church_id = %s", (directory_id,)).fetchone()[0])


def test_publishes_exactly_the_approved_sections_and_reverts(reviewed_run):
    from scripts import publish_verified as publisher
    con, url, directory, directory_id = reviewed_run
    assert pa.approve(directory, {"A", "C"})["approved"] == 3
    checked = pa.apply_approved(directory, url, write=False, max_age_hours=96)
    assert checked["to_write"] == 3 and _muse(con) == {}
    done = pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert done["inserted"] == 3
    assert _muse(con) == {"ap-a": "Alpha Church", "ap-c1": "Gamma Church", "ap-c2": "Delta Church"}
    run_id = json.loads((directory / "run.json").read_text())["run_id"]
    row = con.execute("SELECT verified_at, verified_by, latitude FROM churches WHERE external_id = 'ap-a'").fetchone()
    assert row == (dt.datetime(2026, 11, 20, 18, tzinfo=dt.timezone.utc), "muse+recheck", 37.5)
    assert con.execute("SELECT count(*) FROM church_fact_sources WHERE run_id = %s AND field = 'active'",
                       (run_id,)).fetchone()[0] == 3
    # The D-1 write, the denomination update and the unapproved B row were not touched.
    assert _updated(con, directory_id) == (("Roman Catholic", None), None)
    # A resumed apply finds nothing left to do.
    again = pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert again["already_done"] == 3 and again["to_write"] == 0
    import psycopg
    with psycopg.connect(url, autocommit=True) as prod:
        assert publisher.revert(prod, run_id)["deleted"] == 3
    assert _muse(con) == {}
    with pytest.raises(SystemExit, match="reverted"):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)


@pytest.mark.parametrize("tamper, message", [
    ("plan_value", "reproduce the reviewed diff"),
    ("approval_run", "same reviewed diff"),
    ("approval_subject", "not in an approved section"),
    ("diff", "not the reviewed diff"),
])
def test_refuses_anything_but_the_reviewed_diff(reviewed_run, tamper, message):
    con, url, directory, _ = reviewed_run
    pa.approve(directory, {"A"})
    if tamper == "plan_value":
        plan = json.loads((directory / "plan.json").read_text())
        entry = next(e for e in plan["plan"] if e["subject"] == "ap-a")
        entry["changes"][0][3] = "Changed Name"
        entry["row"]["name"] = "Changed Name"
        (directory / "plan.json").write_text(json.dumps(plan))
    elif tamper in ("approval_run", "approval_subject"):
        approval = json.loads((directory / "approval.json").read_text())
        if tamper == "approval_run":
            approval["run_id"] = "pub-other"
        else:
            approval["subjects"].append("ap-b")  # section B was not approved
        (directory / "approval.json").write_text(json.dumps(approval))
    else:
        diff = next(directory.glob("publish_diff_*.csv"))
        diff.write_text(diff.read_text() + "extra\n")
    with pytest.raises(SystemExit, match=message):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert _muse(con) == {}


def test_refuses_when_production_moved_on(reviewed_run):
    con, url, directory, _ = reviewed_run
    pa.approve(directory, {"A"})
    con.execute("INSERT INTO publish_log (run_id, church_id, field, action) VALUES ('other-run', 0, '*', 'revert')")
    with pytest.raises(SystemExit, match="since this dry run"):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert _muse(con) == {}


def test_refuses_a_stale_dry_run_or_read_only_production(reviewed_run, monkeypatch):
    from scripts import publish_gate as g
    con, url, directory, _ = reviewed_run
    pa.approve(directory, {"A"})
    with pytest.raises(SystemExit, match="old"):
        pa.verified_entries(directory, 96, now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=97))
    monkeypatch.setattr(g, "fetch_health", lambda _: {"read_only": True})
    with pytest.raises(SystemExit, match="READ_ONLY"):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)
    monkeypatch.setattr(g, "fetch_health", lambda _: None)
    with pytest.raises(SystemExit, match="unavailable"):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert _muse(con) == {}


def test_refuses_a_congregation_another_run_published(reviewed_run):
    con, url, directory, _ = reviewed_run
    pa.approve(directory, {"A"})
    con.execute("INSERT INTO churches (name, source, external_id) VALUES ('Alpha Church', 'muse', 'ap-a')")
    with pytest.raises(SystemExit, match="another run"):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)


def test_publishes_approved_updates_and_reverts(reviewed_run):
    import psycopg
    from scripts import publish_verified as publisher
    con, url, directory, directory_id = reviewed_run
    approval = pa.approve(directory, {"D", "E"})
    assert (approval["D"], approval["E"], approval["approved"]) == (1, 1, 2)
    done = pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert done["updated"] == 2 and _muse(con) == {}
    # A visible church has no Muse evidence in this fixture, so the Clear test
    # routes the proposed hidden label to pending instead of out_of_scope.
    assert _updated(con, directory_id) == (("Catholic", "muse+recheck"), "pending")
    again = pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert again["already_done"] == 2 and again["to_write"] == 0
    run_id = json.loads((directory / "run.json").read_text())["run_id"]
    with psycopg.connect(url, autocommit=True) as prod:
        publisher.revert(prod, run_id)
    assert _updated(con, directory_id) == (("Roman Catholic", None), None)


def test_excluded_subjects_stay_out(reviewed_run):
    con, url, directory, directory_id = reviewed_run
    approval = pa.approve(directory, {"E"}, frozenset({str(directory_id)}))
    assert approval["approved"] == 0 and approval["excluded"] == 1
    assert pa.apply_approved(directory, url, write=True, max_age_hours=96)["to_write"] == 0
    assert _updated(con, directory_id)[1] is None


def test_exclusion_must_name_a_row_of_an_approved_section(reviewed_run):
    _, _, directory, _ = reviewed_run
    with pytest.raises(SystemExit, match="not in an approved section"):
        pa.approve(directory, {"E"}, frozenset({"ap-a"}))


def test_update_refused_when_production_moved_on(reviewed_run):
    con, url, directory, directory_id = reviewed_run
    pa.approve(directory, {"D", "E"})
    con.execute("UPDATE churches SET denomination = 'Hand edited' WHERE external_id = 'ap-d'")
    with pytest.raises(SystemExit, match="changed since the review"):
        pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert _updated(con, directory_id) == (("Hand edited", None), None)


def test_a_held_label_is_listed_and_publishes_only_by_name(reviewed_run, tmp_path):
    """Real SQL: a Clear row is held, sections leave it alone, a named approval writes it."""
    from scripts import publish_gate as g
    con, url, _, directory_id = reviewed_run
    returns = tmp_path / "returns"
    returns.mkdir()
    (returns / "results_fixture.csv").write_text(
        f"church_id,notes\n{directory_id},Own site describes a shop.\n", encoding="utf-8")
    con.execute("UPDATE analytics.mart_publish_churches SET scope_status = 'not_a_congregation'")
    con.execute("INSERT INTO analytics.stg_muse_results (church_id, entity_type, muse_status, status_source_type, "
                "status_source_url, source_file) VALUES (%s, 'business', 'active', 'own_site', "
                "'https://example.org/', 'results_fixture.csv')", (directory_id,))
    directory = tmp_path / "held"
    summary = g.dry_run(directory, tmp_path / "receipt.json", tmp_path / "run_results.json", returns_dir=returns)
    assert summary["publish_reason_scope_clear_held"] == 1 and summary["publish_reason_d1_write"] == 0
    listed = json.loads((directory / "rows.json").read_text())["scope_clear"]
    assert [h["church_id"] for h in listed["held"]] == [directory_id]
    assert json.loads((directory / "run.json").read_text())["scope_clear"]["held"] == 1
    assert pa.approve(directory, {"A", "B", "E"})["E"] == 0
    pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert _updated(con, directory_id)[1] is None
    (directory / "approval.json").unlink()
    pa.approve(directory, set(), full_review=frozenset({str(directory_id)}))
    pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert _updated(con, directory_id)[1] == "not_a_congregation"


def test_a_d1_set_aside_is_listed_and_publishes_only_by_name(reviewed_run, tmp_path):
    """Real SQL: a scope_status replacement is listed as d1_held, outside E, and
    a named full-review approval writes it."""
    from scripts import publish_gate as g
    con, url, _, _ = reviewed_run
    d1_id = con.execute(
        "INSERT INTO churches (name, source, external_id, scope_status) "
        "VALUES ('D1 fixture', 'osm', 'ap-d1-fixture', 'out_of_scope') RETURNING church_id").fetchone()[0]
    con.execute("INSERT INTO analytics.mart_publish_churches VALUES (%s, 'pending')", (d1_id,))
    receipt, results = tmp_path / "d1-receipt.json", tmp_path / "d1-results.json"
    receipt.write_text(json.dumps({"as_of_date": "2026-11-20"}))
    results.write_text(json.dumps({"results": [{"status": "pass"}]}))
    directory = tmp_path / "d1run"
    summary = g.dry_run(directory, receipt, results)
    assert summary["publish_reason_d1_write"] == 1
    rows = json.loads((directory / "rows.json").read_text())
    assert [h["church_id"] for h in rows["d1_held"]] == [d1_id]
    assert rows["d1_held"][0]["fields"] == ["scope_status"]
    assert json.loads((directory / "run.json").read_text())["d1_held"] == 1
    pa.approve(directory, {"A", "B", "E"})
    pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert con.execute("SELECT scope_status FROM churches WHERE church_id = %s", (d1_id,)).fetchone()[0] == "out_of_scope"
    (directory / "approval.json").unlink()
    pa.approve(directory, set(), full_review=frozenset({str(d1_id)}))
    pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert con.execute("SELECT scope_status FROM churches WHERE church_id = %s", (d1_id,)).fetchone()[0] == "pending"


def test_a_visible_label_fill_stays_routine_section_e(reviewed_run, tmp_path):
    """Real SQL: filling no label with in_scope_labeled has no d1_write reason,
    is section E in publish_approved and intake_counts, and publishes with E."""
    from zoneinfo import ZoneInfo
    from scripts import publish_gate as g
    from muse_handoff.mac import intake_counts
    con, url, _, _ = reviewed_run
    vis_id = con.execute(
        "INSERT INTO churches (name, source, external_id, scope_status) "
        "VALUES ('Visible fill fixture', 'osm', 'ap-vf-fixture', NULL) RETURNING church_id").fetchone()[0]
    con.execute("INSERT INTO analytics.mart_publish_churches VALUES (%s, 'in_scope_labeled')", (vis_id,))
    today = dt.datetime.now(dt.timezone.utc).astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()
    receipt, results = tmp_path / "vf-receipt.json", tmp_path / "vf-results.json"
    receipt.write_text(json.dumps({"as_of_date": today}))
    results.write_text(json.dumps({"results": [{"status": "pass"}]}))
    directory = tmp_path / "vfrun"
    summary = g.dry_run(directory, receipt, results)
    assert summary["publish_reason_d1_write"] == 0
    rows = json.loads((directory / "rows.json").read_text())
    assert rows["d1_held"] == []
    row = next(r for r in rows["rows"] if r["subject"] == str(vis_id))
    assert row["changes"] == [["scope_status", "fill", None, "in_scope_labeled"]]
    assert row["reasons"] == [] and row["decision"] == "auto"
    run = json.loads((directory / "run.json").read_text())
    assert run["run_reasons"] == [] and run["d1_held"] == 0
    assert pa.section(row, set(run["run_reasons"])) == "E"
    assert intake_counts._section(row, set(run["run_reasons"])) == "E"
    assert intake_counts._counts(directory)["E"] == 2
    approval = pa.approve(directory, {"E"})
    assert approval["E"] == 2
    pa.apply_approved(directory, url, write=True, max_age_hours=96)
    assert con.execute("SELECT scope_status FROM churches WHERE church_id = %s", (vis_id,)).fetchone()[0] == "in_scope_labeled"


def test_direct_publisher_keeps_visible_label_fill_routine(reviewed_run, monkeypatch, capsys, tmp_path):
    from scripts import publish_verified as publisher
    con, url, _, directory_id = reviewed_run
    con.execute("DELETE FROM analytics.mart_publish_new")
    vis_id = con.execute(
        "INSERT INTO churches (name, source, external_id, scope_status) "
        "VALUES ('Visible fill direct', 'osm', 'ap-vf-direct', NULL) RETURNING church_id").fetchone()[0]
    con.execute("INSERT INTO analytics.mart_publish_churches VALUES (%s, 'in_scope_labeled')", (vis_id,))
    monkeypatch.setattr(publisher, "ANALYTICS_URL", url)
    publisher.main(["--apply", "--json-summary", "--diff-dir", str(tmp_path / "direct-vf")])
    counts = json.loads(capsys.readouterr().out)
    assert counts["set_aside_hiding"] == 1 and counts["set_aside_d1"] == 0
    assert counts["update_rows"] == 1
    assert con.execute("SELECT scope_status FROM churches WHERE church_id = %s", (vis_id,)).fetchone()[0] == "in_scope_labeled"
    assert con.execute("SELECT scope_status FROM churches WHERE church_id = %s", (directory_id,)).fetchone()[0] is None


def test_the_direct_publisher_never_hides_a_visible_church(reviewed_run, monkeypatch, capsys, tmp_path):
    from scripts import publish_verified as publisher
    con, url, _, directory_id = reviewed_run
    con.execute("DELETE FROM analytics.mart_publish_new")
    monkeypatch.setattr(publisher, "ANALYTICS_URL", url)
    publisher.main(["--apply", "--json-summary", "--diff-dir", str(tmp_path / "direct")])
    counts = json.loads(capsys.readouterr().out)
    assert counts["set_aside_hiding"] == 1 and counts["update_rows"] == 0
    assert _updated(con, directory_id)[1] is None
