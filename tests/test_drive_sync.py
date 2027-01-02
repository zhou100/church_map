"""muse_handoff/drive_sync.py: the Drive work queue between ChurchMap and Muse (no network)."""
import csv
import errno
import hashlib
import importlib.util
import plistlib
import sqlite3
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ds = _load("drive_sync", _ROOT / "muse_handoff" / "drive_sync.py")
bs = _load("build_seeds_for_drive", _ROOT / "analytics" / "scripts" / "build_seeds.py")


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def queue(tmp_path, monkeypatch):
    drive, outbox, ret = tmp_path / "drive", tmp_path / "outbox", tmp_path / "returns"
    for d in (drive / "returns", outbox, ret):
        d.mkdir(parents=True)
    monkeypatch.setattr(ds, "DRIVE", drive)
    monkeypatch.setattr(ds, "OUTBOX", outbox)
    monkeypatch.setattr(ds, "RET", ret)
    monkeypatch.setattr(ds, "STATUS", outbox / "status.csv")
    ds.save_status({"WP-0001": dict(wp_id="WP-0001", title="Marin", state="queued", published_at="x")})
    wp = drive / "returns" / "WP-0001"
    wp.mkdir()
    return drive, ret, wp


def _deliver(wp, body="candidate_ref,task\nWP0001-001,WP0001\n", done=None):
    (wp / "new_candidates.csv").write_text(body, encoding="utf-8")
    (wp / "run_log.md").write_text("log", encoding="utf-8")
    (wp / "DONE.md").write_text(done or (f"new_candidates.csv rows=1 sha256={_sha(wp / 'new_candidates.csv')}\n"
                                         f"run_log.md sha256={_sha(wp / 'run_log.md')}\npartial: no\n"),
                                encoding="utf-8")


def test_parse_done_reads_names_hashes_and_partial():
    a, b = "a" * 64, "b" * 64
    files, partial = ds.parse_done(f"- `new_candidates.csv` — 87 rows — sha256 {a}\nrun_log.md {b}\nPartial: yes\n")
    assert files == {"new_candidates.csv": a, "run_log.md": b} and partial
    assert ds.parse_done(f"old_new_candidates.csv {a}\n") == ({}, False)


def test_started_is_seen_but_nothing_is_read_before_done(queue):
    drive, ret, wp = queue
    (wp / "STARTED.md").write_text("2026-10-21T20:00:00Z")
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "started"
    (wp / "new_candidates.csv").write_text("half written")
    assert ds.pull_package(wp, status, recheck=False) == "started"
    assert not list(ret.glob("*.csv"))


def test_a_file_that_does_not_match_done_is_waited_for(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    (wp / "new_candidates.csv").write_text("still syncing", encoding="utf-8")
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False).startswith("waiting")
    assert status["WP-0001"]["state"] == "queued" and not (ret / "new_candidates_WP0001.csv").exists()


def test_failed_validation_goes_back_as_feedback_and_is_not_ingested(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (False, "ERROR WP0001-001 task='X' not allowed\n"))
    _deliver(wp)
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "needs_fix"
    assert "task='X'" in (drive / "feedback" / "WP-0001.md").read_text()
    assert not (ret / "new_candidates_WP0001.csv").exists()
    # The same DONE.md is not re-processed; a rewritten one is.
    assert ds.pull_package(wp, status, recheck=False).endswith("(no new DONE.md)")
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp, body="candidate_ref,task\nWP0001-001,WP0001\nWP0001-002,WP0001\n")
    assert ds.pull_package(wp, status, recheck=False) == "pending_build"
    assert not (drive / "feedback" / "WP-0001.md").exists()


def test_ingested_package_lands_where_build_seeds_finds_it(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "pending_build"
    ds.save_status(status)
    assert (ret / "new_candidates_WP0001.csv").exists() and (ret / "run_log_WP0001.md").exists()
    assert (drive / "status.csv").read_text() == (ds.OUTBOX / "status.csv").read_text()
    monkeypatch.setattr(bs, "RET", ret)
    assert bs.package_files("new_candidates") == [("new_candidates_WP0001.csv", "WP0001")]
    assert bs.received_at("new_candidates_WP0001.csv") == status["WP-0001"]["delivered_at"]


def test_unknown_package_is_left_alone(queue):
    drive, ret, wp = queue
    other = drive / "returns" / "WP-0099"
    other.mkdir()
    _deliver(other)
    assert "unknown package" in ds.pull_package(other, ds.load_status(), recheck=False)


def test_known_list_uses_the_pins_around_the_named_cities(tmp_path):
    db = tmp_path / "dir.db"
    con = sqlite3.connect(db)
    con.execute("create table Churches (church_id integer, name text, city text, state text, address text, "
                "website text, latitude real, longitude real)")
    con.executemany("insert into Churches values (?,?,?,?,?,?,?,?)", [
        (1, "St A", "San Rafael", "CA", "1 A St", "", 37.97, -122.53),
        (2, "B Church", "Larkspur", "CA", "2 B St", "", 37.98, -122.54),   # mislabeled neighbour, inside the box
        (3, "C Church", "Fresno", "CA", "3 C St", "", 36.74, -119.78),     # far away
        (4, "D Church", "San Rafael", "NM", "", "", 35.11, -107.88),       # same name, other state
    ])
    con.commit()
    con.close()
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    cols = ["candidate_id", "task", "candidate_name", "current_name_native", "city", "street_address",
            "official_url", "facebook_page_url", "status"]
    with (seeds / "muse_candidates.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerow(dict(candidate_id="F-001", task="F", candidate_name="E Church", current_name_native="",
                        city="San Rafael", street_address="", official_url="", facebook_page_url="", status="active"))
    known = ds.known_congregations("CA", ["San Rafael"], db, seeds)
    assert sorted(k["known_id"] for k in known) == ["1", "2", "F-001"]


def test_new_discovery_numbers_packages_and_writes_the_task(tmp_path, monkeypatch, queue):
    monkeypatch.setattr(ds, "known_congregations", lambda *a: [])
    args = type("A", (), dict(title="Marin County", state="CA", cities="San Rafael=25, Novato=20", note="",
                              other="Any other Marin city=10", db="", seeds=""))
    ds.cmd_new_discovery(args)  # WP-0001 is taken in status.csv
    task = (ds.OUTBOX / "WP-0002" / "TASK.md").read_text()
    assert "task = WP0002" in task and "| Novato | 20 |" in task and "| Any other Marin city | 10 |" in task
    with pytest.raises(SystemExit):
        ds.parse_caps("San Rafael")


# --- lead-checking packages (IRS leads) -----------------------------------------------

def _leads_pkg(outbox, n=3):
    pkg = outbox / "WP-0003"
    pkg.mkdir(parents=True)
    ds.write_csv(pkg / "leads.csv", ds.LEAD_COLS, [dict(lead_id=f"WP0003-{i:03d}") for i in range(1, n + 1)])


def _outcomes(path, rows):
    ds.write_csv(path, ds.OUTCOME_COLS, rows)


def test_every_lead_needs_exactly_one_known_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    _leads_pkg(tmp_path)
    out = tmp_path / "o.csv"
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="no_trace"), dict(lead_id="WP0003-001", outcome="no_trace"),
                    dict(lead_id="WP0003-002", outcome="gone"), dict(lead_id="WP0003-009", outcome="no_trace")])
    errs = "\n".join(ds.check_leads("WP-0003", out, None))
    assert "WP0003-001: 2 outcome rows" in errs and "WP0003-003: no outcome row" in errs
    assert "outcome='gone'" in errs and "WP0003-009: not a lead" in errs


def test_active_lead_needs_evidence_and_a_candidate_row(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    _leads_pkg(tmp_path, n=2)
    out, cands = tmp_path / "o.csv", tmp_path / "c.csv"
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="active", evidence_url="https://a.example"),
                    dict(lead_id="WP0003-002", outcome="already_known", evidence_url="https://b.example")])
    ds.write_csv(cands, ["candidate_ref"], [dict(candidate_ref="WP0003-901")])
    errs = "\n".join(ds.check_leads("WP-0003", out, cands))
    assert "WP0003-001: outcome active but no new_candidates row" in errs
    assert "WP0003-002: outcome already_known needs known_id" in errs
    ds.write_csv(cands, ["candidate_ref"], [dict(candidate_ref="WP0003-001")])
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="active", evidence_url="https://a.example"),
                    dict(lead_id="WP0003-002", outcome="already_known", known_id="77001")])
    assert ds.check_leads("WP-0003", out, cands) == []


il = _load("irs_leads", _ROOT / "analytics" / "scripts" / "irs_leads.py")


def test_irs_matching_by_street_or_near_identical_name_in_the_same_city():
    idx = il.Index()
    idx.add("osm:1", "First Baptist Church of San Rafael", "San Rafael", "1 A Street", "94901")
    idx.add("osm:2", "St. Mary's Catholic Church", "Oakland", "", "")
    assert idx.match("FIRST BAPTIST CHURCH", "SAN RAFAEL", "", "") == ("name", "osm:1")
    assert idx.match("SOMETHING ELSE INC", "SAN RAFAEL", "1 A ST", "94901-1234") == ("street", "osm:1")
    assert idx.match("SAINT MARYS CATHOLIC CHURCH", "OAKLAND", "", "") == ("name", "osm:2")
    assert idx.match("FIRST BAPTIST CHURCH", "NOVATO", "", "") is None


def test_irs_filters_keep_congregations_and_drop_mailboxes(tmp_path):
    cols = ["EIN", "NAME", "STREET", "CITY", "ZIP", "SUBSECTION", "FOUNDATION", "NTEE_CD", "ACTIVITY",
            "GROUP", "RULING"]
    rows = [("1", "GRACE CHURCH", "10 MAIN ST", "OAKLAND", "94601", "03", "10", "", "001000000", "0000", "1980"),
            ("2", "GRACE CHURCH", "PO BOX 5", "OAKLAND", "94601", "03", "10", "", "", "0000", "1980"),
            ("3", "BETH ISRAEL", "1 A ST", "OAKLAND", "94601", "03", "10", "X30", "", "0000", "1980"),
            ("4", "GRACE CHURCH", "10 MAIN ST", "OAKLAND", "94601", "04", "10", "X20", "", "0000", "1980"),
            ("5", "HOPE CHRISTIAN SCHOOL", "2 B ST", "OAKLAND", "94601", "03", "10", "X20", "", "0000", "1980")]
    with (tmp_path / "bmf.csv").open("w", newline="", encoding="latin-1") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerows(rows)
    got = {r["EIN"]: r for r in il.bmf_churches(tmp_path / "bmf.csv")}
    assert set(got) == {"1", "2", "5"}  # non-Christian NTEE and non-501(c)(3) dropped
    assert got["2"]["mailbox"] and not got["1"]["mailbox"]
    assert got["1"]["congregation_like"] and not got["5"]["congregation_like"]


def test_late_stamps_do_not_block_a_delivery(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (False, "ERROR X-1 checked_at 2026-10-21T19:23:21Z is after "
                                                          "the file was received (19:19Z)\n"))
    _deliver(wp)
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "pending_build"
    assert "marked unreliable" in status["WP-0001"]["note"]
    monkeypatch.setattr(ds, "validate", lambda *a: (False, "ERROR X-1 checked_at late is after the file was "
                                                          "received\nERROR X-2 missing required city\n"))
    _deliver(wp, body="candidate_ref,task\nWP0001-001,WP0001\nWP0001-002,WP0001\n")
    assert ds.pull_package(wp, status, recheck=False) == "needs_fix"
    assert "missing required city" in (drive / "feedback" / "WP-0001.md").read_text()


# --- Review of 69293de --------------------------------------------------------------

def test_results_are_validated_against_the_manifest_in_the_dashed_package_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    (tmp_path / "WP-0001").mkdir()
    (tmp_path / "WP-0001" / "manifest.csv").write_text("church_id\n1\n")
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return type("P", (), dict(returncode=0, stdout="", stderr=""))()
    monkeypatch.setattr(ds.subprocess, "run", run)
    ok, out = ds.validate("results", tmp_path / "r.csv", "2026-10-21T00:00:00Z", "WP-0001")
    assert ok and str(tmp_path / "WP-0001" / "manifest.csv") in seen["cmd"]


def test_a_failed_build_is_retried_until_it_succeeds(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    args = type("A", (), dict(again=[], no_recheck=True, no_build=False, no_geocode=True))
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    monkeypatch.setattr(ds, "rebuild", lambda: "dbt build failed")
    assert ds.cmd_pull(args) == 1
    row = ds.load_status()["WP-0001"]
    assert row["state"] == "build_failed" and "dbt build failed" in row["build_error"]
    # DONE.md is unchanged, yet the next pull rebuilds and only then marks it ingested.
    calls = []
    monkeypatch.setattr(ds, "rebuild", lambda: calls.append(1) or "")
    assert ds.cmd_pull(args) == 0
    row = ds.load_status()["WP-0001"]
    assert calls and row["state"] == "ingested" and row["build_error"] == ""


def test_a_failed_geocode_keeps_the_ingest_and_is_retried_on_every_pull(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    args = type("A", (), dict(again=[], no_recheck=True, no_build=False, no_geocode=False))
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    monkeypatch.setattr(ds, "rebuild", lambda: "")
    monkeypatch.setattr(ds, "geocode", lambda: "geocode_incremental.py failed")
    assert ds.cmd_pull(args) == 1
    assert ds.load_status()["WP-0001"]["state"] == "ingested"
    # Nothing new delivered: the next pull still runs the Census step.
    calls = []
    monkeypatch.setattr(ds, "geocode", lambda: calls.append(1) or "")
    assert ds.cmd_pull(args) == 0 and calls


def _pull_args():
    return type("A", (), dict(again=[], no_recheck=True, no_build=False, no_geocode=True))


def test_pull_retries_a_transient_drive_edeadlk(queue, monkeypatch):
    """The Drive File Provider's EDEADLK must not lose a delivery (issue #158)."""
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    real_copy = ds.shutil.copyfile
    failed = []

    def flaky_copy(src, dst, *args, **kwargs):
        if len(failed) < 2:
            failed.append(Path(dst))
            raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(dst))
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(ds.shutil, "copyfile", flaky_copy)
    sleeps = []
    monkeypatch.setattr(ds.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(ds, "rebuild", lambda: "")
    assert ds.cmd_pull(_pull_args()) == 0
    assert len(failed) == 2 and sleeps == [ds.FS_RETRY_DELAY, ds.FS_RETRY_DELAY * 2]
    assert (ret / "new_candidates_WP0001.csv").exists()
    assert ds.load_status()["WP-0001"]["state"] == "ingested"


def test_pull_retries_a_transient_edeadlk_on_stat(queue, monkeypatch):
    """The observed failure was stat/exists, not only the copy itself."""
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    real_stat = Path.stat
    failed = []

    def flaky_stat(self, *args, **kwargs):
        if len(failed) < 2 and str(self).startswith(str(drive)):
            failed.append(self)
            raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    sleeps = []
    monkeypatch.setattr(ds.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(ds, "rebuild", lambda: "")
    assert ds.cmd_pull(_pull_args()) == 0
    assert len(failed) == 2 and sleeps == [ds.FS_RETRY_DELAY, ds.FS_RETRY_DELAY * 2]
    assert ds.load_status()["WP-0001"]["state"] == "ingested"


def test_intake_launchagent_uses_standard_gui_io():
    template = _ROOT / "muse_handoff/mac/launchd/com.churchmap.intake.plist.template"
    job = plistlib.loads(template.read_bytes())
    assert job["ProcessType"] == "Standard"
    assert job["LowPriorityIO"] is False
    assert job["LimitLoadToSessionType"] == "Aqua"
    assert job["RunAtLoad"] is True


@pytest.mark.parametrize("relative", ["README_FOR_MUSE.md", "reference/BRIEF_v3.md"])
def test_pull_ingests_despite_reference_deadlock(queue, monkeypatch, capsys, relative):
    drive, ret, wp = queue
    _deliver(wp)
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    monkeypatch.setattr(ds, "rebuild", lambda: "")
    target = drive / relative
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"old")
    read = Path.read_bytes
    sleeps = []

    def blocked(path):
        if path == target:
            raise OSError(errno.EDEADLK, "private diagnostic", str(path))
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", blocked)
    monkeypatch.setattr(ds.time, "sleep", sleeps.append)
    assert ds.cmd_pull(_pull_args()) == 0
    assert sleeps == [2, 4, 6, 8, 10]
    warning = capsys.readouterr().err
    assert "warning: reference sync deferred" in warning
    assert "private diagnostic" not in warning and str(target) not in warning
    assert ds.load_status()["WP-0001"]["state"] == "ingested"
    assert (ret / "new_candidates_WP0001.csv").exists()


def test_pull_propagates_reference_permission_error(queue, monkeypatch):
    def denied(src, dst):
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(ds, "copy_if_changed", denied)
    with pytest.raises(PermissionError):
        ds.cmd_pull(_pull_args())


def test_pull_fails_after_a_persistent_drive_edeadlk(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    attempts = []

    real_copy = ds.shutil.copyfile

    def dead_copy(src, dst, *args, **kwargs):
        if Path(src).parent != wp:
            return real_copy(src, dst, *args, **kwargs)
        attempts.append(Path(dst))
        raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(dst))

    monkeypatch.setattr(ds.shutil, "copyfile", dead_copy)
    sleeps = []
    monkeypatch.setattr(ds.time, "sleep", lambda seconds: sleeps.append(seconds))
    with pytest.raises(OSError) as exc:
        ds.cmd_pull(_pull_args())
    assert exc.value.errno == errno.EDEADLK
    assert len(attempts) == ds.FS_RETRY_ATTEMPTS
    assert sleeps == [ds.FS_RETRY_DELAY * n for n in range(1, ds.FS_RETRY_ATTEMPTS)]


def test_a_non_transient_oserror_is_not_retried(monkeypatch):
    sleeps = []
    monkeypatch.setattr(ds.time, "sleep", lambda seconds: sleeps.append(seconds))
    calls = []

    def denied():
        calls.append(1)
        raise OSError(errno.EACCES, "Permission denied")

    with pytest.raises(OSError) as exc:
        ds._retry_fs(denied)
    assert exc.value.errno == errno.EACCES
    assert len(calls) == 1 and sleeps == []


def _geocode_fixture(tmp_path, monkeypatch, results):
    """geocode() with Census mocked; rebuild() returns each of `results` in turn."""
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    out = tmp_path / "analytics/exports/geocode_output.csv"
    out.parent.mkdir(parents=True)
    out.write_text("geo_id\n")
    calls = []
    monkeypatch.setattr(ds, "rebuild", lambda: calls.append(1) or results[len(calls) - 1])
    ok = type("P", (), dict(returncode=0))()
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: ok)
    return out, calls, ok


def test_geocode_rebuilds_only_when_the_last_build_read_another_output(tmp_path, monkeypatch):
    out, calls, ok = _geocode_fixture(tmp_path, monkeypatch, ["", "", ""])
    assert ds.geocode() == "" and len(calls) == 1  # never built: build once
    assert ds.geocode() == "" and len(calls) == 1  # same output as the last build
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: (out.write_text("geo_id\nchurch:1\n"), ok)[1])
    assert ds.geocode() == "" and len(calls) == 2


def test_a_rebuild_that_failed_after_new_pins_is_retried_with_unchanged_output(tmp_path, monkeypatch):
    # Review of e734ff1: comparing with the output before the run returned success on the
    # second pull and the failed build was never redone.
    out, calls, ok = _geocode_fixture(tmp_path, monkeypatch, ["", "dbt build failed", ""])
    assert ds.geocode() == ""
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: (out.write_text("geo_id\nchurch:1\n"), ok)[1])
    assert ds.geocode() == "dbt build failed" and len(calls) == 2
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: ok)  # nothing new from Census
    assert ds.geocode() == "" and len(calls) == 3
    assert ds.geocode() == "" and len(calls) == 3


def test_a_successful_rebuild_records_the_output_it_read(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    out = tmp_path / "analytics/exports/geocode_output.csv"
    out.parent.mkdir(parents=True)
    out.write_text("geo_id\n")
    ok, bad = type("P", (), dict(returncode=0))(), type("P", (), dict(returncode=1))()
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: bad if "build" in cmd else ok)
    assert ds.rebuild() == "dbt build failed" and not ds.built_marker().exists()
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: ok)
    assert ds.rebuild() == "" and ds.built_marker().read_text().strip() == f"{ds.sha256(out)}|unbound"


def test_geocode_restores_missing_dbt_views_and_retries_once(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    out = tmp_path / "analytics/exports/geocode_output.csv"
    out.parent.mkdir(parents=True)
    out.write_text("geo_id\n")
    ok = type("P", (), dict(returncode=0, stdout="", stderr=""))()
    missing = type("P", (), dict(
        returncode=1,
        stdout="",
        stderr='psycopg.errors.UndefinedTable: relation "analytics.int_location_readiness" does not exist\n',
    ))()
    runs = []
    rebuilds = []

    def run(cmd, **kw):
        runs.append([str(c) for c in cmd])
        return missing if len(runs) == 1 else ok

    def fake_rebuild():
        rebuilds.append(1)
        ds.built_marker().write_text(ds.geocode_build_key() + "\n", encoding="utf-8")
        return ""

    monkeypatch.setattr(ds.subprocess, "run", run)
    monkeypatch.setattr(ds, "rebuild", fake_rebuild)

    assert ds.geocode() == ""
    assert len(runs) == 2, "the failed geocode must be retried after the rebuild"
    assert len(rebuilds) == 1


def test_geocode_does_not_rebuild_on_an_unrelated_geocode_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    out = tmp_path / "analytics/exports/geocode_output.csv"
    out.parent.mkdir(parents=True)
    out.write_text("geo_id\n")
    bad = type("P", (), dict(returncode=1, stdout="", stderr="Census request failed\n"))()
    calls = []
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: calls.append(1) or bad)
    monkeypatch.setattr(ds, "rebuild", lambda: pytest.fail("rebuild must not run for an unrelated error"))
    assert ds.geocode() == "geocode_incremental.py failed"
    assert len(calls) == 1


def test_rebuild_runs_website_probe_between_seed_builds_and_survives_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    exports = tmp_path / "analytics/exports"
    exports.mkdir(parents=True)
    script = tmp_path / "analytics/scripts/probe_websites.py"
    script.parent.mkdir(parents=True)
    script.write_text("")
    commands = []
    ok = type("P", (), dict(returncode=0))()
    bad = type("P", (), dict(returncode=1))()

    def run(cmd, **kw):
        cmd = [str(c) for c in cmd]
        commands.append((cmd, kw))
        if any(c.endswith("probe_websites.py") for c in cmd):
            return bad
        return ok

    monkeypatch.setattr(ds.subprocess, "run", run)
    assert ds.rebuild() == ""
    def label(cmd):
        if any(str(c).endswith("probe_websites.py") for c in cmd):
            return "probe"
        if any(str(c).endswith("build_seeds.py") for c in cmd):
            return "seeds"
        if any(str(c).endswith("dbt") for c in cmd):
            return "dbt"
        if any(str(c).endswith("dedup_review.py") for c in cmd):
            return "dedup"
        return "other"
    names = [label(cmd) for cmd, _ in commands]
    assert names == ["seeds", "probe", "seeds", "dbt", "dedup"]
    probe_call = next(kw for cmd, kw in commands if label(cmd) == "probe")
    assert probe_call.get("timeout", 0) > 0
    probe_cmd = next(cmd for cmd, _ in commands if label(cmd) == "probe")
    assert "--time-budget-seconds" in probe_cmd
    budget = float(probe_cmd[probe_cmd.index("--time-budget-seconds") + 1])
    assert 0 < budget < probe_call["timeout"]

    commands.clear()
    def timeout(cmd, **kw):
        commands.append(([str(c) for c in cmd], kw))
        if any(str(c).endswith("probe_websites.py") for c in cmd):
            raise ds.subprocess.TimeoutExpired(cmd, kw.get("timeout", 1))
        return ok
    monkeypatch.setattr(ds.subprocess, "run", timeout)
    assert ds.rebuild() == ""
    assert [label(cmd) for cmd, _ in commands] == ["seeds", "probe", "seeds", "dbt", "dedup"]


def test_rebuild_children_use_analytics_venv_python_under_launchd(tmp_path, monkeypatch):
    # launchd starts intake_incremental.sh with system python3; the probe and seed
    # builder must still run with the checkout's analytics venv interpreter.
    import os
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    venv = tmp_path / "analytics/.venv/bin/python"
    venv.parent.mkdir(parents=True)
    venv.write_text("#!/bin/sh\n")
    exports = tmp_path / "analytics/exports"
    exports.mkdir(parents=True)
    out = exports / "geocode_output.csv"
    out.write_text("geo_id\n")
    script = tmp_path / "analytics/scripts/probe_websites.py"
    script.parent.mkdir(parents=True)
    script.write_text("")
    commands = []
    ok = type("P", (), dict(returncode=0))()
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: commands.append([str(c) for c in cmd]) or ok)
    monkeypatch.delenv("CHURCHMAP_ANALYTICS_PYTHON", raising=False)
    assert ds.rebuild() == ""
    for cmd in commands:
        if any(c.endswith(("build_seeds.py", "probe_websites.py", "dedup_review.py")) for c in cmd):
            assert cmd[0] == str(venv), cmd
    # an explicit override still wins (used by tests/other hosts)
    monkeypatch.setenv("CHURCHMAP_ANALYTICS_PYTHON", "/opt/churchmap/python")
    commands.clear()
    assert ds.rebuild() == ""
    assert all(cmd[0] == "/opt/churchmap/python" for cmd in commands if any(c.endswith("build_seeds.py") for c in cmd))


def test_rebuild_refreshes_published_columns_before_dbt_and_survives_read_failure(tmp_path, monkeypatch):
    """N1: production refresh runs before dbt; a failed read never stops the build."""
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    venv = tmp_path / "analytics/.venv/bin/python"
    venv.parent.mkdir(parents=True)
    venv.write_text("#!/bin/sh\n")
    exports = tmp_path / "analytics/exports"
    exports.mkdir(parents=True)
    scripts = tmp_path / "analytics/scripts"
    scripts.mkdir(parents=True)
    (scripts / "probe_websites.py").write_text("")
    (scripts / "refresh_published.py").write_text("")
    commands = []
    bad = type("P", (), dict(returncode=1))()
    ok = type("P", (), dict(returncode=0))()

    def run(cmd, **kw):
        parts = [str(c) for c in cmd]
        commands.append(parts)
        return bad if any(c.endswith("refresh_published.py") for c in parts) else ok

    monkeypatch.setattr(ds.subprocess, "run", run)
    assert ds.rebuild() == ""
    labels = []
    for cmd in commands:
        if any(c.endswith("refresh_published.py") for c in cmd):
            labels.append("refresh")
        elif any(c.endswith("build_seeds.py") for c in cmd):
            labels.append("seeds")
        elif any(c.endswith("probe_websites.py") for c in cmd):
            labels.append("probe")
        elif any(c.endswith("dbt") for c in cmd):
            labels.append("dbt")
        elif any(c.endswith("dedup_review.py") for c in cmd):
            labels.append("dedup")
    assert labels == ["seeds", "probe", "seeds", "refresh", "dbt", "dedup"]


def test_a_receipt_fixed_after_a_build_without_binding_rebuilds_with_the_same_output(tmp_path, monkeypatch):
    # Review of 0b692bf: the output was replaced but the interrupted write left the old
    # receipt. The next build finds no binding (no pins) and marks the output built. A
    # later run republishes the same output with its receipt: the output bytes are the
    # same, but the binding is new, so it must rebuild, or the pins stay missing.
    import json
    exports = tmp_path / "analytics/exports"
    exports.mkdir(parents=True)
    inp, out, receipt = exports / "geocode_input_aaaa.csv", exports / "geocode_output.csv", \
        exports / "geocode_reconciliation.json"
    inp.write_text("geo_id,street,city,state,zip\ncandidate:X-1,100 Main St,San Mateo,CA,94401\n")
    out.write_text("geo_id,status,latitude,longitude\ncandidate:X-1,ok,37.5,-122.3\n")
    receipt.write_text(json.dumps({"input_sha256": ds.sha256(inp), "output_sha256": "0" * 64}))  # stale
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    calls = []
    monkeypatch.setattr(ds, "rebuild", lambda: calls.append(ds.geocode_build_key()) or "")
    ok = type("P", (), dict(returncode=0))()
    monkeypatch.setattr(ds.subprocess, "run", lambda cmd, **kw: ok)
    assert ds.geocode() == "" and calls == [f"{ds.sha256(out)}|unbound"]
    receipt.write_text(json.dumps({"input_sha256": ds.sha256(inp), "output_sha256": ds.sha256(out)}))  # fixed
    assert ds.geocode() == "" and calls[-1] == f"{ds.sha256(out)}|{ds.sha256(inp)}" and len(calls) == 2
    assert ds.geocode() == "" and len(calls) == 2  # built with this binding: nothing to do


def test_a_failed_recheck_leaves_the_delivery_to_be_retried(queue, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **k: type("P", (), dict(returncode=1))())
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=True).startswith("waiting: source re-check failed")
    assert status["WP-0001"].get("done_sha256", "") == ""


def _pull_batch_args():
    return type("A", (), dict(again=[], no_recheck=False, no_batch_recheck=False,
                              no_build=False, no_geocode=True))


def _recheck_and_build_driver(monkeypatch, failures):
    """Stub subprocess.run for recheck_sources.py and record re-check/build calls."""
    rechecks, builds = [], []
    pending = list(failures)

    def run(cmd, **kw):
        cmd = [str(c) for c in cmd]
        assert any(c.endswith("recheck_sources.py") for c in cmd), cmd
        rechecks.append(cmd)
        rc = pending.pop(0) if pending else 0
        return type("P", (), dict(returncode=rc))()

    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    monkeypatch.setattr(ds, "rebuild", lambda: builds.append(1) or "")
    monkeypatch.setattr(ds.subprocess, "run", run)
    return rechecks, builds


def test_a_failed_batch_recheck_is_retried_before_marking_ingested(queue, monkeypatch):
    drive, ret, wp = queue
    rechecks, builds = _recheck_and_build_driver(monkeypatch, [1, 0])
    _deliver(wp)
    args = _pull_batch_args()
    assert ds.cmd_pull(args) == 1
    assert len(rechecks) == 1 and builds == []
    assert ds.load_status()["WP-0001"]["state"] == "pending_build"
    # The same delivery is still unverified: the next pull must re-check it before building.
    assert ds.cmd_pull(args) == 0
    assert len(rechecks) == 2 and len(builds) == 1
    assert str(ret / "new_candidates_WP0001.csv") in rechecks[-1]
    assert ds.load_status()["WP-0001"]["state"] == "ingested"


def test_a_same_name_revision_is_rechecked_before_marking_ingested(queue, monkeypatch):
    drive, ret, wp = queue
    rechecks, builds = _recheck_and_build_driver(monkeypatch, [0, 1, 0])
    args = _pull_batch_args()
    _deliver(wp, body="candidate_ref,task\nWP0001-001,WP0001\n")
    assert ds.cmd_pull(args) == 0
    assert len(rechecks) == 1 and len(builds) == 1
    # Same output file name, revised content and DONE.md fingerprint.
    _deliver(wp, body="candidate_ref,task\nWP0001-001,WP0001\nWP0001-002,WP0001\n")
    assert ds.cmd_pull(args) == 1
    assert len(builds) == 1 and ds.load_status()["WP-0001"]["state"] == "pending_build"
    assert len(rechecks) == 2
    assert str(ret / "new_candidates_WP0001.csv") in rechecks[-1]
    assert "WP0001-002" in (ret / "new_candidates_WP0001.csv").read_text()
    assert ds.cmd_pull(args) == 0
    assert len(rechecks) == 3 and len(builds) == 2
    assert ds.load_status()["WP-0001"]["state"] == "ingested"


# --- service-fix packages -------------------------------------------------------------

vr = _load("validate_returns_for_drive", _ROOT / "muse_handoff" / "validate_returns.py")


def test_service_fix_validator_names_the_times_the_excerpt_does_not_state(tmp_path, capsys):
    cols = ["subject_type", "subject_id", "service_times_verbatim", "service_languages", "service_source_url",
            "service_source_type", "service_excerpt", "checked_at", "notes"]
    rows = [dict(subject_type="church", subject_id="1", service_times_verbatim="Sunday English Mass 10 AM",
                 service_source_url="https://a.example/mass", service_source_type="own_site",
                 service_excerpt="Sunday Mass 10 AM; Sunday Mass 11 AM (Spanish)", checked_at="2026-10-21T10:00:00Z"),
            dict(subject_type="candidate", subject_id="C-1", service_times_verbatim="Sunday Mass 11 AM (Spanish)",
                 service_source_url="https://b.example/", service_source_type="own_site",
                 service_excerpt="Sunday Mass 11 AM (Spanish)", checked_at="2026-10-21T10:00:00Z")]
    ds.write_csv(tmp_path / "s.csv", cols, rows)
    vr.problems.clear()
    assert vr.main(["x", "--service-fixes", str(tmp_path / "s.csv")]) == 1
    out = capsys.readouterr().out
    assert "church:1" in out and "does not state: Sun 10:00 worship English" in out and "C-1 " not in out


def test_every_service_fix_input_row_must_come_back(queue, monkeypatch):
    drive, ret, wp = queue
    ds.write_csv(ds.OUTBOX / "WP-0001" / "service_fix_input.csv", ds.FIX_INPUT_COLS,
                 [dict(subject_type="church", subject_id="1"), dict(subject_type="candidate", subject_id="C-1")])
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    (wp / "service_fixes.csv").write_text("subject_type,subject_id\nchurch,1\n", encoding="utf-8")
    (wp / "DONE.md").write_text(f"service_fixes.csv sha256={_sha(wp / 'service_fixes.csv')}\n", encoding="utf-8")
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "needs_fix"
    assert "candidate:C-1: no row" in (drive / "feedback" / "WP-0001.md").read_text()


# --- Review of b8898c8 --------------------------------------------------------------

def test_a_lead_package_must_return_lead_outcomes(queue, monkeypatch):
    drive, ret, wp = queue
    ds.write_csv(ds.OUTBOX / "WP-0001" / "leads.csv", ds.LEAD_COLS, [dict(lead_id="WP0001-001")])
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)  # new_candidates.csv only
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "needs_fix"
    assert "Missing: this package asks for one outcome per `lead_id`" in (drive / "feedback" / "WP-0001.md").read_text()


def test_a_service_fix_package_must_return_service_fixes(queue, monkeypatch):
    drive, ret, wp = queue
    ds.write_csv(ds.OUTBOX / "WP-0001" / "service_fix_input.csv", ds.FIX_INPUT_COLS,
                 [dict(subject_type="church", subject_id="1")])
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    assert ds.pull_package(wp, ds.load_status(), recheck=False) == "needs_fix"
    assert "## `service_fixes.csv`" in (drive / "feedback" / "WP-0001.md").read_text()


def test_lead_outcomes_alone_are_accepted_without_a_recheck(queue, monkeypatch):
    drive, ret, wp = queue
    ds.write_csv(ds.OUTBOX / "WP-0001" / "leads.csv", ds.LEAD_COLS, [dict(lead_id="WP0001-001")])
    _outcomes(wp / "lead_outcomes.csv", [dict(lead_id="WP0001-001", outcome="no_trace")])
    (wp / "DONE.md").write_text(f"lead_outcomes.csv sha256={_sha(wp / 'lead_outcomes.csv')}\npartial: no\n",
                                encoding="utf-8")
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    monkeypatch.setattr(ds.subprocess, "run", lambda *a, **k: pytest.fail("nothing cited, nothing to re-check"))
    assert ds.pull_package(wp, ds.load_status(), recheck=True) == "pending_build"



def test_out_of_scope_by_name_needs_a_note_not_a_url(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    _leads_pkg(tmp_path, n=1)
    out = tmp_path / "o.csv"
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="out_of_scope")])
    assert "needs evidence_url, or notes" in "\n".join(ds.check_leads("WP-0003", out, None))
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="out_of_scope", notes="A Baha'i Spiritual Assembly (N8).")])
    assert ds.check_leads("WP-0003", out, None) == []
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="closed", notes="merged, per a podcast")])
    assert "outcome closed needs evidence_url" in "\n".join(ds.check_leads("WP-0003", out, None))



def test_a_lead_outcome_cannot_rest_on_a_directory_listing(tmp_path, monkeypatch):
    # Brief S5: a churchfinder listing doesn't show a congregation meets today.
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    _leads_pkg(tmp_path, n=1)
    out = tmp_path / "o.csv"
    _outcomes(out, [dict(lead_id="WP0003-001", outcome="closed",
                         evidence_url="https://www.churchfinder.com/churches/ca/oakland/grace")])
    assert "evidence_url is a church directory" in "\n".join(ds.check_leads("WP-0003", out, None))

# --- Re-check packages: every unresolved new congregation, one row back per ref ----------

def test_recheck_selects_unresolved_new_congregations_closest_to_the_map_first(tmp_path):
    cols = ["candidate_id", "task", "candidate_name", "city", "status", "street_address", "official_url",
            "duplicate_of_church_id", "possible_match_church_id", "possible_match_candidate_id"]
    rows = [dict(candidate_id="A-1", task="D", status="unresolved", street_address="", official_url=""),
            dict(candidate_id="A-2", task="D", status="unresolved", street_address="1 Main", official_url="x"),
            dict(candidate_id="A-3", task="D", status="active", street_address="1 Main", official_url="x"),
            dict(candidate_id="A-4", task="D", status="unresolved", duplicate_of_church_id="7"),
            dict(candidate_id="A-5", task="D", status="unresolved", possible_match_church_id="8"),
            dict(candidate_id="A-6", task="D", status="unresolved", possible_match_candidate_id="C-1"),
            dict(candidate_id="A-7", task="F", status="unresolved", street_address="", official_url="y")]
    with (tmp_path / "muse_candidates.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, restval="")
        w.writeheader()
        w.writerows(rows)
    out = ds.recheck_rows(tmp_path)
    assert [r["candidate_ref"] for r in out] == ["A-2", "A-7", "A-1"]
    assert out[1]["origin_task"] == "F" and list(out[0]) == ds.RECHECK_INPUT_COLS



def test_recheck_of_unverified_active_sends_back_only_what_muse_can_fix(tmp_path):
    cols = ["candidate_id", "task", "status", "status_source_type", "street_address", "official_url",
            "duplicate_of_church_id", "possible_match_church_id", "possible_match_candidate_id"]
    rows = [dict(candidate_id="B-1", task="WP0020", status="active", status_source_type="own_site"),
            dict(candidate_id="B-2", task="WP0020", status="active", status_source_type="own_site"),
            dict(candidate_id="B-3", task="WP0020", status="active", status_source_type="own_site"),
            dict(candidate_id="B-4", task="WP0021", status="active", status_source_type="other"),
            dict(candidate_id="B-5", task="WP0020", status="unresolved", status_source_type="own_site"),
            dict(candidate_id="B-6", task="WP0009", status="active", status_source_type="own_site")]
    checks = [("B-1", "not_found"), ("B-2", "fetch_failed"), ("B-3", "verified"), ("B-4", "verified"),
              ("B-5", "not_found"), ("B-6", "robots_blocked")]
    for name, fields, data in [("muse_candidates.csv", cols, rows),
                               ("source_checks.csv", ["subject_type", "subject_id", "fact_group", "verdict"],
                                [dict(subject_type="candidate", subject_id=i, fact_group="status", verdict=v)
                                 for i, v in checks])]:
        with (tmp_path / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, restval="")
            w.writeheader()
            w.writerows(data)
    out = ds.recheck_rows(tmp_path, unverified_active=True)
    # fetch_failed is our checker's problem; verified own-site quotes are done.
    assert {r["candidate_ref"]: r["activity_check"] for r in out} == {
        "B-1": "not_found", "B-4": "other_source", "B-6": "robots_blocked"}
    assert list(out[0]) == ds.ACTIVITY_INPUT_COLS
    assert [r["candidate_ref"] for r in ds.recheck_rows(tmp_path, {"WP0020", "WP0021"}, True)] == ["B-1", "B-4"]
    assert [r["candidate_ref"] for r in ds.recheck_rows(tmp_path, {"WP0020"})] == ["B-5"]

def test_recheck_return_needs_exactly_the_input_refs_under_this_task(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    (tmp_path / "WP-0014").mkdir()
    ds.write_csv(tmp_path / "WP-0014" / "recheck_input.csv", ds.RECHECK_INPUT_COLS,
                 [dict(candidate_ref="D-001"), dict(candidate_ref="WP0006-001")])
    out = tmp_path / "new_candidates.csv"
    ds.write_csv(out, ["candidate_ref", "task"], [dict(candidate_ref="D-001", task="WP0014"),
                                                   dict(candidate_ref="WP0006-001", task="WP0014")])
    assert ds.check_recheck("WP-0014", out) == []
    ds.write_csv(out, ["candidate_ref", "task"], [dict(candidate_ref="D-001", task="D"),
                                                   dict(candidate_ref="D-001", task="WP0014"),
                                                   dict(candidate_ref="WP0014-001", task="WP0014")])
    errs = "\n".join(ds.check_recheck("WP-0014", out))
    assert "D-001: 2 rows" in errs and "WP0006-001: no row" in errs
    assert "WP0014-001: not in recheck_input.csv" in errs and "task='D', want WP0014" in errs


def test_activity_recheck_rejects_the_robots_blocked_page_again(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    (tmp_path / "WP-0039").mkdir()
    barred, other = "https://a.example/events", "https://a.example/news/1"
    ds.write_csv(tmp_path / "WP-0039" / "recheck_input.csv", ds.ACTIVITY_INPUT_COLS,
                 [dict(candidate_ref="A-1", status_source_url=barred, activity_check="robots_blocked"),
                  dict(candidate_ref="A-2", status_source_url=barred, activity_check="not_found")])
    out = tmp_path / "new_candidates.csv"
    cols = ["candidate_ref", "task", "status", "status_source_url"]
    ds.write_csv(out, cols, [dict(candidate_ref="A-1", task="WP0039", status="active", status_source_url=barred),
                             dict(candidate_ref="A-2", task="WP0039", status="active", status_source_url=barred)])
    errs = ds.check_recheck("WP-0039", out)
    assert len(errs) == 1 and errs[0].startswith("ERROR A-1: status_source_url is the page robots.txt")
    # The same page written differently is still the same page (PR #58 review).
    for same in ("https://a.example/events#october-25", "HTTPS://A.Example/events", " https://a.example/events "):
        ds.write_csv(out, cols, [dict(candidate_ref="A-1", task="WP0039", status="active", status_source_url=same),
                                 dict(candidate_ref="A-2", task="WP0039", status="unresolved")])
        assert len(ds.check_recheck("WP-0039", out)) == 1, same
    # A row cut short after status gives None for the URL: no crash, no false match.
    out.write_text("candidate_ref,task,status,status_source_url\nA-1,WP0039,active\nA-2,WP0039,unresolved,\n",
                   encoding="utf-8")
    assert ds.check_recheck("WP-0039", out) == []
    # Another page, or the same page left unresolved, is fine.
    ds.write_csv(out, cols, [dict(candidate_ref="A-1", task="WP0039", status="active", status_source_url=other),
                             dict(candidate_ref="A-2", task="WP0039", status="unresolved", status_source_url=barred)])
    assert ds.check_recheck("WP-0039", out) == []


def test_an_interrupted_publication_then_a_delivery_still_ends_with_the_pins(queue, tmp_path, monkeypatch):
    # Review of 0b692bf, end to end through cmd_pull(): publish() was interrupted (new
    # output, stale receipt). The pull first rebuilds for the delivered package, which
    # correctly finds no binding (no pins). The Census step then repairs the receipt with
    # byte-identical output. The pull must rebuild again and end with the pin in the seed.
    import json
    spec = importlib.util.spec_from_file_location(
        "build_seeds_for_pull_test", Path(__file__).resolve().parents[1] / "analytics/scripts/build_seeds.py")
    bs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bs)
    drive, ret, wp = queue
    exports, seeds = tmp_path / "analytics/exports", tmp_path / "seeds"
    exports.mkdir(parents=True)
    seeds.mkdir()
    monkeypatch.setattr(bs, "EXPORTS", exports)
    monkeypatch.setattr(bs, "SEEDS", seeds)
    inp, out, receipt = exports / "geocode_input_aaaa.csv", exports / "geocode_output.csv", \
        exports / "geocode_reconciliation.json"
    inp.write_text("geo_id,street,city,state,zip\ncandidate:X-1,100 Main St,San Mateo,CA,94401\n")
    out.write_text("geo_id,status,latitude,longitude\ncandidate:X-1,ok,37.5,-122.3\n")
    receipt.write_text(json.dumps({"input_sha256": ds.sha256(inp), "output_sha256": "0" * 64}))  # torn write

    seed_builds = []
    ok = type("P", (), dict(returncode=0, stdout="", stderr=""))()

    def run(cmd, **kw):
        cmd = [str(c) for c in cmd]
        if any(c.endswith("build_seeds.py") for c in cmd):
            bs.build_geocodes()
            seed_builds.append(len(list(csv.DictReader((seeds / "geocodes.csv").open(encoding="utf-8")))))
        elif any(c.endswith("geocode_incremental.py") for c in cmd):  # republishes: same output, its receipt
            receipt.write_text(json.dumps({"input_sha256": ds.sha256(inp), "output_sha256": ds.sha256(out)}))
        return ok
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    monkeypatch.setattr(ds.subprocess, "run", run)
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    _deliver(wp)
    args = type("A", (), dict(again=[], no_recheck=True, no_build=False, no_geocode=False))
    assert ds.cmd_pull(args) == 0
    assert ds.load_status()["WP-0001"]["state"] == "ingested"
    assert seed_builds == [0, 0, 1, 1]  # two seed builds per rebuild (probe applies website verifications)
    assert ds.cmd_pull(args) == 0 and seed_builds == [0, 0, 1, 1]  # nothing changed since: no rebuild


# --- v3.9 D12: discovery packages report their sources, not the old directory sweep ----

def test_check_sweep_needs_a_discovery_run_log(tmp_path):
    log = tmp_path / "run_log.md"
    assert ds.check_sweep(log) == "run_log.md is missing"
    log.write_text("  \n", encoding="utf-8")
    assert ds.check_sweep(log) == "run_log.md is empty"
    log.write_text("- Riverside — web search: 5 new leads, 5 reported; denomination locators: 0; "
                   "IRS EO BMF leads: 0\n", encoding="utf-8")
    assert ds.check_sweep(log) == ""


def test_only_discovery_packages_from_wp0020_are_held_to_the_sweep(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "OUTBOX", tmp_path)
    for wp, files in (("WP-0020", ["known_congregations.csv"]), ("WP-0021", ["known_congregations.csv", "leads.csv"]),
                      ("WP-0022", ["recheck_input.csv"])):
        (tmp_path / wp).mkdir()
        for f in files:
            (tmp_path / wp / f).write_text("x\n")
    assert ds.is_discovery("WP-0020") and not ds.is_discovery("WP-0021") and not ds.is_discovery("WP-0022")


def test_the_discovery_template_names_the_allowed_sources_and_forbids_the_old_sites():
    text = ds.DISCOVERY_TASK.format(wp_id="WP-0099", task="WP0099", title="t", city_rows="| A | 1 |", known_n=1,
                                    known_sha="x", note="")
    assert "(v3.9)" in text
    assert "web search" in text and "denomination locators" in text and "IRS EO BMF" in text
    assert "churchfinder.com" in text and "church.oursweb.net" in text
    assert "must not be used" in text
    assert "Start from the church directories" not in text
    assert "church_directory" not in text
    assert "churchfinder: listed N" not in text


def test_muse_docs_state_the_forbidden_sites_and_the_replacement_sources():
    root = Path(__file__).resolve().parents[1]
    docs = [(root / "muse_handoff" / "BRIEF_v3.md").read_text(encoding="utf-8"),
            (root / "muse_handoff" / "drive" / "README_FOR_MUSE.md").read_text(encoding="utf-8"),
            ds.DISCOVERY_TASK.format(wp_id="WP-0099", task="WP0099", title="t",
                                     city_rows="| A | 1 |", known_n=1, known_sha="x", note="")]
    for text in docs:
        assert "must not be used" in text
        assert "web search" in text and "denomination locators" in text and "IRS EO BMF" in text
        assert "Start from the church directories" not in text
        assert "go through the churchfinder.com city" not in text


def test_muse_docs_state_the_two_account_rules_and_lanes():
    root = Path(__file__).resolve().parents[1]
    text = (root / "muse_handoff" / "drive" / "README_FOR_MUSE.md").read_text(encoding="utf-8")
    assert "Two accounts (from 2026-12-23)" in text
    assert "Taken over by new account" in text
    assert "highest-numbered" in text and "lowest-numbered" in text
    assert "The new-account packages include WP-1060, WP-0315, WP-0316, WP-1099, WP-1100 and WP-1232 to WP-1235" in text
    assert "A `needs_fix` package goes back to the account that started it" in text
    assert "concurrency cap applies to each account separately" in text
    assert "Skip a package that already has `STARTED.md`" not in text
    assert "Stop when no package is `queued` or `needs_fix`" not in text


def test_search_extract_rows_are_counted(tmp_path):
    f = tmp_path / "results_WP0001.csv"
    f.write_text("church_id,notes\n"
                 "1,excerpt read from search extract of https://example.org\n"
                 "2,plain\n"
                 "3,search-extract\n", encoding="utf-8")
    assert ds.count_search_extract_rows(f) == 2


def test_the_activity_template_took_every_edit():
    # str.replace is silent when its target drifts; each edit must have landed.
    t = ds.ACTIVITY_TASK
    assert t.startswith("# {wp_id} — re-check congregations:") and "as `active`" in t and "page that failed" in t


def test_a_discovery_delivery_without_a_run_log_goes_back_to_muse(queue, monkeypatch):
    drive, ret, _ = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))  # only the D12 log is under test
    (ds.OUTBOX / "WP-0042").mkdir()
    (ds.OUTBOX / "WP-0042" / "known_congregations.csv").write_text("known_id\n", encoding="utf-8")
    ds.save_status({"WP-0042": dict(wp_id="WP-0042", title="south OC", state="queued", published_at="x")})
    wp = drive / "returns" / "WP-0042"
    wp.mkdir()

    def deliver(sweep, partial="no"):
        _deliver(wp, body="candidate_ref,task\nWP0042-001,WP0042\n")
        (wp / "run_log.md").write_text(sweep, encoding="utf-8")
        (wp / "DONE.md").write_text(f"new_candidates.csv sha256={_sha(wp / 'new_candidates.csv')}\n"
                                    f"run_log.md sha256={_sha(wp / 'run_log.md')}\npartial: {partial}\n",
                                    encoding="utf-8")

    deliver("  \n")
    status = ds.load_status()
    assert ds.pull_package(wp, status, recheck=False) == "needs_fix"
    feedback = (drive / "feedback" / "WP-0042.md").read_text(encoding="utf-8")
    assert "web search, denomination locators, IRS EO BMF leads" in feedback
    deliver("- Irvine — web search: 5 new leads, 4 reported; denomination locators: 1 new lead, "
            "1 reported; IRS EO BMF leads: 0 (v3.9)\n", partial="yes")
    assert ds.pull_package(wp, status, recheck=False) == "pending_build"
    assert "partial delivery; queue the rest" in status["WP-0042"]["note"]
    assert (ret / "new_candidates_WP0042.csv").exists()


# --- verification packages (what a directory record is) --------------------------------

def _directory(path):
    con = sqlite3.connect(path)
    con.execute("create table churches (church_id integer, name text, city text, state text, latitude real, "
                "longitude real, address text, website text, phone text, source text, external_id text, "
                "denomination text)")
    con.executemany("insert into churches values (?,?,?,?,?,?,?,?,?,?,?,?)", [
        (96132, "Prairie Lane CRC", "Omaha", "NE", 41.2, -96.0, "1 Main St", "http://2uomaha.org", "", "osm", "n1",
         "Christian Reformed"),
        (631, "Temple Beth Shalom", "Town", "FL", None, None, None, None, None, "osm", "n2", "Reform")])
    con.commit()
    con.close()


def test_new_verify_writes_input_manifest_and_task(tmp_path, queue):
    _directory(tmp_path / "dir.db")
    ds.write_csv(tmp_path / "rows.csv", ["church_id", "handling", "why", "website_reading"], [
        dict(church_id="96132", handling="full", why="listed website may be another congregation's",
             website_reading="Unitarian Universalist"),
        dict(church_id="631", handling="scope_check_only", why="tradition", website_reading="Reform Judaism")])
    args = type("A", (), dict(title="identity and scope", rows=str(tmp_path / "rows.csv"),
                              db=str(tmp_path / "dir.db"), note="Owner request 2026-11-25."))
    ds.cmd_new_verify(args)  # WP-0001 is taken in status.csv
    pkg = ds.OUTBOX / "WP-0002"
    inputs = ds.read_csv(pkg / "verify_input.csv")
    assert [(r["church_id"], r["handling"], r["directory_denomination"], r["website_reading"]) for r in inputs] == [
        ("96132", "full", "Christian Reformed", "Unitarian Universalist"), ("631", "scope_check_only", "Reform", "Reform Judaism")]
    manifest = ds.read_csv(pkg / "manifest.csv")
    assert list(manifest[0]) == bs.MANIFEST_COLS  # build_seeds reads it into muse_manifest
    assert [(m["church_id"], m["handling"], m["batch"], m["osm_ref"]) for m in manifest] == [
        ("96132", "full", "WP0002", "osm:n1"), ("631", "scope_check_only", "WP0002", "osm:n2")]
    task = (pkg / "TASK.md").read_text()
    assert "| `full` | 1 |" in task and "| `scope_check_only` | 1 |" in task and "| `labeled_minimal` | 0 |" in task
    assert _sha(pkg / "verify_input.csv") in task and _sha(pkg / "manifest.csv") in task
    assert "--manifest outbox/WP-0002/manifest.csv" in task and "Owner request 2026-11-25." in task


@pytest.mark.parametrize("rows, message", [
    ([dict(church_id="631", handling="deep")], "handling"),
    ([dict(church_id="7", handling="full")], "not in the directory"),
    ([dict(church_id="631", handling="full")] * 2, "one row per church_id"),
])
def test_new_verify_refuses_bad_rows(tmp_path, queue, rows, message):
    _directory(tmp_path / "dir.db")
    ds.write_csv(tmp_path / "rows.csv", ["church_id", "handling"], rows)
    args = type("A", (), dict(title="t", rows=str(tmp_path / "rows.csv"), db=str(tmp_path / "dir.db"), note=""))
    with pytest.raises(SystemExit, match=message):
        ds.cmd_new_verify(args)
    assert not (ds.OUTBOX / "WP-0002").exists()


def test_a_verify_manifest_counts_only_once_its_results_are_in(tmp_path, monkeypatch):
    handoff, seeds = tmp_path / "muse_handoff", tmp_path / "seeds"
    (handoff / "outbox" / "WP-0053").mkdir(parents=True)
    (handoff / "returns").mkdir()
    seeds.mkdir()
    monkeypatch.setattr(bs, "HANDOFF", handoff)
    monkeypatch.setattr(bs, "RET", handoff / "returns")
    monkeypatch.setattr(bs, "SEEDS", seeds)
    monkeypatch.setattr(bs, "MANIFESTS", [])
    ds.write_csv(handoff / "outbox" / "WP-0053" / "manifest.csv", bs.MANIFEST_COLS,
                 [dict(church_id="631", handling="scope_check_only", batch="WP0053")])
    assert bs.build_manifest() == {}  # published, not delivered: not in muse_manifest yet
    (handoff / "returns" / "results_WP0053.csv").write_text("church_id\n631\n")
    assert bs.build_manifest() == {"631": "WP0053"}

def test_save_status_merges_so_a_stale_pull_cannot_drop_rows(tmp_path, monkeypatch):
    # The 2026-12-12 overwrite: a pull loaded status before the 685 packages were
    # published, then saved its stale snapshot and dropped them. save_status must
    # merge the on-disk registry instead of replacing it.
    monkeypatch.setattr(ds, "STATUS", tmp_path / "status.csv")
    monkeypatch.setattr(ds, "DRIVE", tmp_path / "drive")
    (tmp_path / "drive").mkdir()
    ds.write_csv(ds.STATUS, ds.STATUS_COLS, [
        dict(wp_id="WP-0001", title="first", state="queued", published_at="t")])
    stale = ds.load_status()  # what a long pull holds in memory
    fresh = ds.load_status()
    for n in range(2, 687):   # a publisher adds 685 packages meanwhile
        fresh[f"WP-{n:04d}"] = dict(wp_id=f"WP-{n:04d}", title="new", state="queued", published_at="t")
    ds.write_csv(ds.STATUS, ds.STATUS_COLS, sorted(fresh.values(), key=lambda r: r["wp_id"]))
    stale["WP-0001"]["state"] = "ingested"
    ds.save_status(stale)
    rows = ds.load_status()
    assert len(rows) == 686
    assert rows["WP-0001"]["state"] == "ingested"
    assert rows["WP-0686"]["state"] == "queued"


# --- successful pulls copy returns and re-checks into the private store --------

def test_a_successful_pull_copies_returns_and_rechecks_to_the_private_store(
        queue, tmp_path, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    (ret / "recheck" / "history").mkdir(parents=True)
    (ret / "recheck" / "new_candidates_WP0001.csv").write_text(
        "row_key,verdict\nWP0001-001,verified\n", encoding="utf-8")
    (ret / "recheck" / "history" / "new_candidates_WP0001.csv").write_text(
        "row_key,verdict,checked_at\nWP0001-001,verified,2026-12-14T00:00:00Z\n", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setenv("CHURCHMAP_PRIVATE_DIR", str(private))
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    monkeypatch.setattr(ds, "rebuild", lambda: "")
    args = type("A", (), dict(again=[], no_recheck=True, no_build=False,
                              no_geocode=True))

    assert ds.cmd_pull(args) == 0
    store = private / "124-analytics" / "returns"
    assert (store / "new_candidates_WP0001.csv").read_text(encoding="utf-8") == \
        (ret / "new_candidates_WP0001.csv").read_text(encoding="utf-8")
    assert (store / "run_log_WP0001.md").is_file()
    assert (store / "recheck" / "new_candidates_WP0001.csv").is_file()
    assert (store / "recheck" / "history" / "new_candidates_WP0001.csv").is_file()


def test_a_failed_pull_does_not_copy_inputs_to_the_private_store(queue, tmp_path, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setenv("CHURCHMAP_PRIVATE_DIR", str(private))
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    monkeypatch.setattr(ds, "rebuild", lambda: "dbt build failed")
    args = type("A", (), dict(again=[], no_recheck=True, no_build=False,
                              no_geocode=True))

    assert ds.cmd_pull(args) == 1
    assert not (private / "124-analytics" / "returns").exists()


def test_pull_allow_missing_inputs_flag_reaches_build_seeds(queue, tmp_path, monkeypatch):
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    _deliver(wp)
    monkeypatch.setattr(ds, "ROOT", tmp_path)
    (tmp_path / "analytics" / "exports").mkdir(parents=True)
    monkeypatch.setattr(ds, "sync_reference", lambda: None)
    seen = []

    def run(cmd, *a, **k):
        seen.append([str(c) for c in cmd])
        return type("P", (), dict(returncode=0))()
    monkeypatch.setattr(ds.subprocess, "run", run)
    args = type("A", (), dict(again=[], no_recheck=True, no_build=False,
                              no_geocode=True, allow_missing_inputs=True))

    assert ds.cmd_pull(args) == 0
    builds = [cmd for cmd in seen if any(c.endswith("build_seeds.py") for c in cmd)]
    assert builds and "--allow-missing-inputs" in builds[0]


def test_pull_rejects_source_replaced_after_manifest_check(queue, monkeypatch):
    """Issue #244: swapping a file between hash check and staging copy must stay waiting."""
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    body_a = "candidate_ref,task\nWP0001-001,WP0001\n"
    body_b = "candidate_ref,task\nWP0001-001,WP0001\nWP0001-002,WP0001\n"
    _deliver(wp, body=body_a)
    real_copy = ds.shutil.copyfile
    swapped = False
    recheck_calls = []

    def swap_before_stage_copy(src, dst, *args, **kwargs):
        nonlocal swapped
        if not swapped and Path(src) == wp / "new_candidates.csv":
            swapped = True
            Path(src).write_text(body_b, encoding="utf-8")
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(ds.shutil, "copyfile", swap_before_stage_copy)

    def fake_recheck(*a, **k):
        recheck_calls.append(a)
        return type("P", (), dict(returncode=0))()

    monkeypatch.setattr(ds.subprocess, "run", fake_recheck)

    status = ds.load_status()
    before_row = dict(status["WP-0001"])
    result = ds.pull_package(wp, status, recheck=True)

    assert result.startswith("waiting:")
    assert status["WP-0001"] == before_row
    assert not (ret / "new_candidates_WP0001.csv").exists()
    assert not (ret / "run_log_WP0001.md").exists()
    assert not ds.received_path().exists()
    assert recheck_calls == []


def test_pull_rejects_file_mutated_mid_copy(queue, monkeypatch):
    """Issue #244: torn/replaced bytes written during copy into staging must stay waiting."""
    drive, ret, wp = queue
    monkeypatch.setattr(ds, "validate", lambda *a: (True, ""))
    body_a = "candidate_ref,task\nWP0001-001,WP0001\n"
    body_torn = "candidate_ref,task\nWP0001-001,WP0001\nWP0001-999,WP0001\n"
    _deliver(wp, body=body_a)
    real_copy = ds.shutil.copyfile
    recheck_calls = []

    def torn_copy(src, dst, *args, **kwargs):
        if Path(src) == wp / "new_candidates.csv":
            # Simulate Drive swapping the file mid-copy: destination receives
            # valid-looking CSV bytes that differ from the pinned DONE.md hash.
            Path(dst).write_text(body_torn, encoding="utf-8")
            return dst
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(ds.shutil, "copyfile", torn_copy)

    def fake_recheck(*a, **k):
        recheck_calls.append(a)
        return type("P", (), dict(returncode=0))()

    monkeypatch.setattr(ds.subprocess, "run", fake_recheck)

    status = ds.load_status()
    before_row = dict(status["WP-0001"])
    result = ds.pull_package(wp, status, recheck=True)

    assert result.startswith("waiting:")
    assert status["WP-0001"] == before_row
    assert not (ret / "new_candidates_WP0001.csv").exists()
    assert not (ret / "run_log_WP0001.md").exists()
    assert not ds.received_path().exists()
    assert recheck_calls == []


def test_failed_batch_recheck_resumes_when_switching_to_per_package_mode(queue, monkeypatch):
    """Issue #187 comment 7920603713: failed batch re-check must resume under --no-batch-recheck."""
    drive, ret, wp = queue
    rechecks, builds = _recheck_and_build_driver(monkeypatch, [1, 0])
    _deliver(wp)

    batch_args = _pull_batch_args()
    assert ds.cmd_pull(batch_args) == 1
    assert len(rechecks) == 1 and builds == []
    assert ds.load_status()["WP-0001"]["state"] == "pending_build"

    per_pkg_args = type("A", (), dict(again=[], no_recheck=False, no_batch_recheck=True,
                                      no_build=False, no_geocode=True))
    rc = ds.cmd_pull(per_pkg_args)
    assert (rc, len(rechecks), len(builds)) == (0, 2, 1)
    assert ds.load_status()["WP-0001"]["state"] == "ingested"


def test_failed_per_package_recheck_resumes_when_switching_to_batch_mode(queue, monkeypatch):
    """Issue #187 comment 7920603713: failed per-package re-check must resume under batch mode."""
    drive, ret, wp = queue
    rechecks, builds = _recheck_and_build_driver(monkeypatch, [1, 0])
    _deliver(wp)

    per_pkg_args = type("A", (), dict(again=[], no_recheck=False, no_batch_recheck=True,
                                      no_build=False, no_geocode=True))
    assert ds.cmd_pull(per_pkg_args) == 1
    assert len(rechecks) == 1 and builds == []
    assert ds.load_status()["WP-0001"]["state"] != "ingested"

    batch_args = _pull_batch_args()
    rc = ds.cmd_pull(batch_args)
    assert (rc, len(rechecks), len(builds)) == (0, 2, 1)
    assert ds.load_status()["WP-0001"]["state"] == "ingested"


def test_missing_received_return_file_is_never_marked_ingested_even_with_allow_missing(queue, monkeypatch):
    """Issue #187 comment 7920603713: deleting a received return file must not skip re-check or mark ingested."""
    drive, ret, wp = queue
    rechecks, builds = _recheck_and_build_driver(monkeypatch, [1, 0])
    build_flags = []
    monkeypatch.setattr(ds, "rebuild", lambda allow_missing_inputs=False: build_flags.append(allow_missing_inputs) or "")
    _deliver(wp)

    batch_args = _pull_batch_args()
    assert ds.cmd_pull(batch_args) == 1
    assert len(rechecks) == 1 and build_flags == []

    # Delete the local ingested return file after received.csv recorded it.
    (ret / "new_candidates_WP0001.csv").unlink()

    # Strict mode: must refuse to build and must not mark ingested.
    assert ds.cmd_pull(batch_args) == 1
    assert build_flags == []
    row = ds.load_status()["WP-0001"]
    assert row["state"] == "pending_build"
    assert "new_candidates_WP0001.csv" in row["build_error"]

    # Explicit --allow-missing-inputs: build may proceed, yet the missing-file
    # package must stay pending_build (not ingested).
    allow_args = type("A", (), dict(again=[], no_recheck=False, no_batch_recheck=False,
                                    no_build=False, no_geocode=True, allow_missing_inputs=True))
    assert ds.cmd_pull(allow_args) == 0
    assert build_flags == [True]
    row = ds.load_status()["WP-0001"]
    assert row["state"] == "pending_build"
    assert row["ingested_at"] == ""
    assert "new_candidates_WP0001.csv" in row["build_error"]
