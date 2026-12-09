"""Card 3: identity conflicts -> Muse verification/recheck packages. Synthetic data only."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat

import pytest

from muse_handoff import drive_sync as ds
from scripts import route_identity_conflicts_to_muse as router

ROOT = Path(__file__).resolve().parents[1]
RESULTS_HEADER = (ROOT / "muse_handoff" / "results_TEMPLATE_v3.csv").read_text(
    encoding="utf-8-sig").splitlines()[0].split(",")
CANDS_HEADER = (ROOT / "muse_handoff" / "new_candidates_TEMPLATE_v3.csv").read_text(
    encoding="utf-8-sig").splitlines()[0].split(",")
STAMP = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write(path: Path, header: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _status_row(wp_id: str, state: str = "queued") -> dict:
    row = {column: "" for column in ds.STATUS_COLS}
    row.update(wp_id=wp_id, title="test package", state=state)
    return row


def _references(path: Path, ids=("7",)) -> Path:
    rows = [{"church_id": cid, "name": f"Example Church {cid}", "city": "Example City",
             "state": "CA", "latitude": "37.0", "longitude": "-122.0",
             "address": f"{cid} Main Street", "website": f"https://example{cid}.org",
             "phone": "", "source": "directory", "external_id": cid, "denomination": "Baptist"}
            for cid in ids]
    _write(path, ds.REFERENCE_COLS, rows)
    return path


def _seeds(tmp_path: Path, candidates=("C-1",)) -> Path:
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    fields = list(dict.fromkeys(ds.RECHECK_INPUT_COLS + ["candidate_id", "task", "status"]))
    rows = [{"candidate_id": ref, "task": "WP0020", "status": "unresolved",
             "candidate_name": f"Synthetic Church {ref}", "city": "Example City",
             "official_url": f"https://example{ref}.org", "street_address": f"{ref} Main Street"}
            for ref in candidates]
    _write(seeds / "muse_candidates.csv", fields, rows)
    return seeds


def _routing(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def _routing_row(subject_id, subject_type, priority, conflict_class, reason,
                 raw="a" * 64, reference_sha="b" * 64, collision_kind="",
                 source_url="https://example.org/contact") -> dict:
    return {"subject_id": subject_id, "subject_type": subject_type,
            "disposition": "muse_review", "muse_priority": priority,
            "conflict_class": conflict_class, "reason": reason,
            "collision_kind": collision_kind, "raw_sha256": raw,
            "reference_sha256": reference_sha, "source_url": source_url}


def _deliver(wp_dir: Path, name: str, header: list[str], rows: list[dict]) -> None:
    wp_dir.mkdir(parents=True, exist_ok=True)
    _write(wp_dir / name, header, rows)
    (wp_dir / "DONE.md").write_text(
        f"# DONE {wp_dir.name}\n{name}  {ds.sha256(wp_dir / name)}\n", encoding="utf-8")


@pytest.fixture
def queue(tmp_path, monkeypatch):
    drive, outbox, ret = tmp_path / "drive", tmp_path / "outbox", tmp_path / "returns"
    for directory in (drive / "returns", outbox, ret):
        directory.mkdir(parents=True)
    monkeypatch.setattr(ds, "DRIVE", drive)
    monkeypatch.setattr(ds, "OUTBOX", outbox)
    monkeypatch.setattr(ds, "RET", ret)
    monkeypatch.setattr(ds, "STATUS", outbox / "status.csv")
    return drive, outbox, ret


# ----- drive_sync: new-verify --reference-csv --------------------------------------

def test_new_verify_reference_csv_without_db(queue, tmp_path):
    drive, outbox, ret = queue
    references = _references(tmp_path / "references.csv")
    rows = tmp_path / "rows.csv"
    _write(rows, ds.VERIFY_INPUT_COLS,
           [{"church_id": "7", "handling": "full", "why": "C2: address_and_phone_contradict"}])
    assert ds.main(["new-verify", "--title", "Identity conflicts", "--rows", str(rows),
                    "--reference-csv", str(references)]) == 0
    package = outbox / "WP-0001"
    inputs = ds.read_csv(package / "verify_input.csv")
    assert inputs[0]["church_id"] == "7" and inputs[0]["state"] == "CA"
    assert inputs[0]["known_street"] == "7 Main Street"
    assert inputs[0]["known_website"] == "https://example7.org"
    assert inputs[0]["why"].startswith("C2:")
    manifest = ds.read_csv(package / "manifest.csv")
    assert list(manifest[0]) == ds.MANIFEST_COLS
    assert manifest[0]["batch"] == "WP0001" and manifest[0]["state"] == "CA"
    assert "verify directory records" in (package / "TASK.md").read_text(encoding="utf-8")

    _deliver(drive / "returns" / "WP-0001", "results.csv", RESULTS_HEADER, [
        {"church_id": "7", "entity_type": "congregation", "status": "unresolved",
         "pin_check": "unknown", "match_confidence": "low", "checked_at": STAMP}])
    status = {"WP-0001": _status_row("WP-0001")}
    assert ds.pull_package(drive / "returns" / "WP-0001", status, recheck=False) == "pending_build"
    assert (ret / "results_WP0001.csv").exists()


def test_new_verify_db_still_works(queue, tmp_path):
    drive, outbox, ret = queue
    db = tmp_path / "directory.db"
    con = sqlite3.connect(db)
    con.execute("create table churches (church_id integer primary key, name text, city text, state text, "
                "latitude real, longitude real, address text, website text, phone text, source text, "
                "external_id text, denomination text)")
    con.execute("insert into churches values (7, 'Example Church', 'Example City', 'CA', 37.0, -122.0, "
                "'7 Main Street', 'https://example7.org', '', 'directory', '7', 'Baptist')")
    con.commit()
    con.close()
    rows = tmp_path / "rows.csv"
    _write(rows, ds.VERIFY_INPUT_COLS, [{"church_id": "7", "handling": "full", "why": "C2: test"}])
    assert ds.main(["new-verify", "--title", "Identity conflicts", "--rows", str(rows),
                    "--db", str(db)]) == 0
    inputs = ds.read_csv(outbox / "WP-0001" / "verify_input.csv")
    assert inputs[0]["name"] == "Example Church" and inputs[0]["known_street"] == "7 Main Street"


# ----- drive_sync: new-recheck --conflict-rows -------------------------------------

def test_new_recheck_conflict_rows_round_trip(queue, tmp_path):
    drive, outbox, ret = queue
    seeds = _seeds(tmp_path)
    conflicts = tmp_path / "conflicts.csv"
    _write(conflicts, ["candidate_ref", "identity_conflict"],
           [{"candidate_ref": "C-1", "identity_conflict": "C4b: matches_other_subject"}])
    assert ds.main(["new-recheck", "--title", "Identity conflicts", "--conflict-rows",
                    str(conflicts), "--size", "50", "--seeds", str(seeds)]) == 0
    package = outbox / "WP-0001"
    inputs = ds.read_csv(package / "recheck_input.csv")
    assert list(inputs[0]) == ds.CONFLICT_RECHECK_COLS
    assert inputs[0]["candidate_ref"] == "C-1"
    assert inputs[0]["identity_conflict"] == "C4b: matches_other_subject"
    assert inputs[0]["candidate_name"] == "Synthetic Church C-1"
    task = (package / "TASK.md").read_text(encoding="utf-8")
    assert "Identity conflict to settle" in task and "Neither the directory value" in task

    _deliver(drive / "returns" / "WP-0001", "new_candidates.csv", CANDS_HEADER, [
        {"candidate_ref": "C-1", "task": "WP0001", "candidate_name": "Synthetic Church C-1",
         "city": "Example City", "status": "unresolved", "found_via": "web_search",
         "match_confidence": "low", "checked_at": STAMP}])
    status = {"WP-0001": _status_row("WP-0001")}
    assert ds.pull_package(drive / "returns" / "WP-0001", status, recheck=False) == "pending_build"
    assert (ret / "new_candidates_WP0001.csv").exists()


def test_conflict_rows_rejects_task_selection(tmp_path):
    conflicts = tmp_path / "conflicts.csv"
    _write(conflicts, ["candidate_ref", "identity_conflict"],
           [{"candidate_ref": "C-1", "identity_conflict": "C4b: x"}])
    with pytest.raises(SystemExit):
        ds.main(["new-recheck", "--title", "x", "--conflict-rows", str(conflicts),
                 "--tasks", "WP0020"])


# ----- router: ordering, splitting, de-duplication -------------------------------

def test_dry_run_orders_priority_and_splits_types(tmp_path, capsys):
    routing = _routing(tmp_path / "routing.jsonl", [
        _routing_row("church-p2", "church", "P2", "cross_state_or_country_mismatch", "other_state_only"),
        _routing_row("cand-p1", "candidate", "P1", "two_channel_contradiction",
                     "address_and_phone_contradict"),
        _routing_row("church-p1", "church", "P1", "multi_church_collision",
                     "matches_other_subject", collision_kind="matches_other_subject"),
        _routing_row("cand-p3", "candidate", "P3", "mixed_or_self_contradictory",
                     "multi_campus_ambiguous"),
        {"subject_id": "noise", "subject_type": "church", "disposition": "auto_accept"},
    ])
    out = tmp_path / "private"
    assert router.main(["--routing", str(routing), "--out-dir", str(out),
                        "--outbox-dir", str(tmp_path / "empty-outbox")]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary == {"total_conflicts": 4, "skipped_already_queued": 0,
                       "skipped_recently_verified": 0, "church_rows": 2,
                       "candidate_rows": 2, "packages_created": 0}
    directory = router._read_csv(out / "directory_conflicts.csv")
    assert [row["church_id"] for row in directory] == ["church-p1", "church-p2"]
    assert directory[0]["why"] == "C4b: matches_other_subject"
    assert directory[1]["why"] == "C3: other_state_only"
    assert all(row["handling"] == "full" for row in directory)
    candidates = router._read_csv(out / "candidate_conflicts.csv")
    assert [row["candidate_ref"] for row in candidates] == ["cand-p1", "cand-p3"]
    assert candidates[0]["identity_conflict"] == "C2: address_and_phone_contradict"


def test_build_packages_splits_by_batch_and_never_publishes(queue, tmp_path, monkeypatch, capsys):
    drive, outbox, ret = queue
    references = _references(tmp_path / "references.csv", ids=("7", "8", "9"))
    seeds = _seeds(tmp_path, candidates=("C-1", "C-2"))
    sentinel = tmp_path / "never-drive"
    monkeypatch.setattr(ds, "DRIVE", sentinel)
    monkeypatch.setattr(ds, "cmd_publish", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("router must never publish")))
    routing = _routing(tmp_path / "routing.jsonl", [
        _routing_row("7", "church", "P1", "two_channel_contradiction", "address_and_phone_contradict"),
        _routing_row("8", "church", "P2", "cross_state_or_country_mismatch", "other_state_only"),
        _routing_row("9", "church", "P3", "multi_church_collision", "shared_site_small_cluster",
                     collision_kind="shared_site_small_cluster"),
        _routing_row("C-1", "candidate", "P1", "multi_church_collision", "matches_other_subject",
                     collision_kind="matches_other_subject"),
        _routing_row("C-2", "candidate", "P2", "cross_state_or_country_mismatch", "foreign_postcode_only"),
    ])
    out = tmp_path / "private"
    assert router.main(["--routing", str(routing), "--out-dir", str(out),
                        "--outbox-dir", str(outbox), "--status-csv", str(outbox / "status.csv"),
                        "--references", str(references), "--seeds", str(seeds),
                        "--batch-size", "2", "--build-packages"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["church_rows"] == 3 and summary["candidate_rows"] == 2
    assert summary["packages_created"] == 3
    packages = sorted(outbox.glob("WP-*"))
    assert len(packages) == 3
    counts = []
    for package in packages:
        for name in ("verify_input.csv", "recheck_input.csv"):
            if (package / name).exists():
                counts.append(len(ds.read_csv(package / name)))
    assert counts == [2, 1, 2]
    assert not sentinel.exists()
    history = [json.loads(line) for line in (out / "dispatched.jsonl").read_text().splitlines()]
    assert {row["subject_id"] for row in history} == {"7", "8", "9", "C-1", "C-2"}
    assert all(row["wp_id"] for row in history)


def test_skips_subject_in_unfinished_package(tmp_path, capsys):
    outbox = tmp_path / "outbox"
    ds.write_csv(outbox / "WP-0001" / "verify_input.csv", ds.VERIFY_INPUT_COLS,
                 [{"church_id": "church-1"}])
    routing = _routing(tmp_path / "routing.jsonl", [
        _routing_row("church-1", "church", "P1", "two_channel_contradiction",
                     "address_and_phone_contradict")])
    assert router.main(["--routing", str(routing), "--out-dir", str(tmp_path / "private"),
                        "--outbox-dir", str(outbox)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["skipped_already_queued"] == 1 and summary["church_rows"] == 0

    ds.write_csv(outbox / "status.csv", ds.STATUS_COLS, [_status_row("WP-0001", "ingested")])
    assert router.main(["--routing", str(routing), "--out-dir", str(tmp_path / "private2"),
                        "--outbox-dir", str(outbox)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["skipped_already_queued"] == 0 and summary["church_rows"] == 1


def test_history_skips_only_unchanged_recent_fingerprints(tmp_path, capsys):
    now = datetime.now(timezone.utc)
    history = tmp_path / "history.jsonl"
    history.write_text(json.dumps({
        "subject_id": "church-1", "raw_sha256": "r1", "reference_sha256": "ref1",
        "dispatched_at": (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n",
        encoding="utf-8")
    routing = _routing(tmp_path / "routing.jsonl", [
        _routing_row("church-1", "church", "P1", "two_channel_contradiction",
                     "address_and_phone_contradict", raw="r1", reference_sha="ref1"),
        _routing_row("church-2", "church", "P1", "two_channel_contradiction",
                     "address_and_phone_contradict", raw="r2", reference_sha="ref1"),
        _routing_row("church-3", "church", "P2", "cross_state_or_country_mismatch",
                     "other_state_only", raw="r3", reference_sha="ref1"),
    ])
    assert router.main(["--routing", str(routing), "--out-dir", str(tmp_path / "private"),
                        "--outbox-dir", str(tmp_path / "outbox"),
                        "--history-jsonl", str(history)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["skipped_recently_verified"] == 1
    assert summary["church_rows"] == 2

    old = now - timedelta(days=120)
    history.write_text(json.dumps({
        "subject_id": "church-1", "raw_sha256": "r1", "reference_sha256": "ref1",
        "dispatched_at": old.strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n", encoding="utf-8")
    assert router.main(["--routing", str(routing), "--out-dir", str(tmp_path / "private2"),
                        "--outbox-dir", str(tmp_path / "outbox"),
                        "--history-jsonl", str(history)]) == 0
    assert json.loads(capsys.readouterr().out)["skipped_recently_verified"] == 0


def test_stdout_and_errors_never_leak_private_fields(tmp_path, capsys):
    routing = _routing(tmp_path / "routing.jsonl", [
        _routing_row("secret-church-id", "church", "P1", "multi_church_collision",
                     "matches_other_subject", collision_kind="matches_other_subject",
                     source_url="https://secret.example/contact")])
    assert router.main(["--routing", str(routing), "--out-dir", str(tmp_path / "private"),
                        "--outbox-dir", str(tmp_path / "outbox")]) == 0
    captured = capsys.readouterr()
    for private in ["secret-church-id", "secret.example", "matches_other_subject", "contact"]:
        assert private not in captured.out
    assert captured.err == ""
    # A dry run must not record a dispatch fingerprint for work never sent.
    assert not (tmp_path / "private" / "dispatched.jsonl").exists()

    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"subject_id": "secret-church-id", broken\n', encoding="utf-8")
    assert router.main(["--routing", str(bad), "--out-dir", str(tmp_path / "private2")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    for private in ["secret-church-id", "broken", str(bad)]:
        assert private not in captured.err


def test_out_dir_is_private_and_never_overwritten(tmp_path, capsys):
    routing = _routing(tmp_path / "routing.jsonl", [
        _routing_row("church-1", "church", "P1", "two_channel_contradiction",
                     "address_and_phone_contradict")])
    out = tmp_path / "private"
    assert router.main(["--routing", str(routing), "--out-dir", str(out),
                        "--outbox-dir", str(tmp_path / "outbox")]) == 0
    capsys.readouterr()
    before = {path.name: path.read_bytes() for path in out.iterdir()}
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(out).st_mode) == 0o700
        assert all(stat.S_IMODE(os.stat(path).st_mode) == 0o600 for path in out.iterdir())
    assert router.main(["--routing", str(routing), "--out-dir", str(out),
                        "--outbox-dir", str(tmp_path / "outbox")]) == 1
    assert {path.name: path.read_bytes() for path in out.iterdir()} == before


def test_split_batches_bounds_and_rejects_zero():
    assert router.split_batches([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    with pytest.raises(ValueError):
        router.split_batches([1], 0)
