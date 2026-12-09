"""Card 4: offline candidate identity report. Synthetic candidates/archives only."""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import stat

from scripts import build_candidate_identity_report as report
from scripts import route_identity_conflicts_to_muse as router

CAND_HEADER = ["candidate_id", "candidate_name", "city", "state", "street_address",
               "official_url", "phone", "duplicate_of_church_id", "status"]
REF_HEADER = ["church_id", "name", "city", "state", "street_address", "website", "phone"]
STAMP = "2026-12-01T00:00:00Z"


def _write(path: Path, header: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=header, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _candidate(cid, name, street, city, state, phone, url, duplicate="") -> dict:
    return {"candidate_id": cid, "candidate_name": name, "city": city, "state": state,
            "street_address": street, "official_url": url, "phone": phone,
            "duplicate_of_church_id": duplicate, "status": "active"}


def _node(name, url, street, city, state, phone) -> dict:
    return {"@type": "Church", "name": name, "url": url, "telephone": phone,
            "address": {"streetAddress": street, "addressLocality": city,
                        "addressRegion": state}}


def _jsonld(node: dict) -> str:
    return ("<html><body><script type=\"application/ld+json\">"
            + json.dumps(node) + "</script></body></html>")


def _plain(name, street, city, state, tel="", extra="") -> str:
    link = f'<a href="tel:{tel}">call</a>' if tel else ""
    return (f"<html><body><h1>{name}</h1><footer>{name} &middot; {street}, {city} {state} "
            f"&middot; {link}</footer>{extra}</body></html>")


def _write_archive(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _index(path: Path, entries: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return path


def _scenario(tmp_path) -> tuple[Path, Path, Path, Path]:
    """candidates, index, directory refs, and the archive dir; mixed C0-C7."""
    archives = tmp_path / "archives"
    _write_archive(archives / "c1.html", _jsonld(_node(
        "Alpha Church", "https://alpha.example/", "1 Alpha Way", "Alpha Town", "CA",
        "650-555-0100")))
    _write_archive(archives / "c2.html", _plain(
        "Beta Church", "123 Elsewhere Rd", "Other Town", "CA", tel="+1 650-555-0199"))
    _write_archive(archives / "c6.html", _plain(
        "Gamma Church", "500 5th Avenue", "New York", "NY"))
    _write_archive(archives / "c7.html", _plain(
        "Delta Church", "1 Delta Way", "Delta Town", "CA", tel="+1 650-555-0100"))
    _write_archive(archives / "c8.html", _plain(
        "Epsilon Church", "500 Directory Ave", "Dir Town", "CA"))
    _write_archive(archives / "c9a.html", _plain(
        "Zeta Church", "1 Zeta Way", "Zeta Town", "CA"))
    _write_archive(archives / "c9b.html",
                   '<html><body><h1>Contact</h1><a href="tel:6505550100">call</a></body></html>')
    candidates = tmp_path / "candidates.csv"
    _write(candidates, CAND_HEADER, [
        _candidate("C-1", "Alpha Church", "1 Alpha Way", "Alpha Town", "CA",
                   "+1 (650) 555-0100", "https://alpha.example"),
        _candidate("C-2", "Beta Church", "1 Beta Way", "Beta Town", "CA",
                   "+1 (650) 555-0100", "https://beta.example"),
        _candidate("C-3", "Theta Church", "1 Theta Way", "Theta Town", "CA", "",
                   "https://theta.example"),
        _candidate("C-4", "Iota Church", "1 Iota Way", "Iota Town", "CA", "", ""),
        _candidate("C-5", "Kappa Church", "1 Kappa Way", "Kappa Town", "CA", "",
                   "https://kappa.example", duplicate="7"),
        _candidate("C-6", "Gamma Church", "1 Gamma Way", "Gamma Town", "CA", "",
                   "https://gamma.example"),
        _candidate("C-7", "Delta Church", "1 Delta Way", "Delta Town", "CA",
                   "+1 (650) 555-0100", "https://city.gov/parks"),
        _candidate("C-8", "Epsilon Church", "1 Epsilon Way", "Epsilon Town", "CA", "",
                   "https://epsilon.example"),
        _candidate("C-9", "Zeta Church", "1 Zeta Way", "Zeta Town", "CA",
                   "+1 (650) 555-0100", "https://zeta.example"),
        _candidate("C-10", "Eta Church", "1 Eta Way", "Eta Town", "CA", "",
                   "https://eta.example"),
    ])
    index = _index(tmp_path / "index.jsonl", [
        {"subject_id": "C-1", "html_path": "archives/c1.html",
         "source_url": "https://alpha.example/", "fetched_at": STAMP},
        {"subject_id": "C-2", "html_path": "archives/c2.html",
         "source_url": "https://beta.example/", "fetched_at": STAMP},
        {"subject_id": "C-6", "html_path": "archives/c6.html",
         "source_url": "https://gamma.example/", "fetched_at": STAMP},
        {"subject_id": "C-7", "html_path": "archives/c7.html",
         "source_url": "https://city.gov/parks", "fetched_at": STAMP},
        {"subject_id": "C-8", "html_path": "archives/c8.html",
         "source_url": "https://epsilon.example/", "fetched_at": STAMP},
        {"subject_id": "C-9", "pages": [
            {"html_path": "archives/c9a.html", "source_url": "https://zeta.example/",
             "fetched_at": STAMP},
            {"html_path": "archives/c9b.html", "source_url": "https://zeta.example/contact",
             "fetched_at": STAMP}]},
        {"subject_id": "C-10", "html_path": "archives/missing.html",
         "source_url": "https://eta.example/", "fetched_at": STAMP},
    ])
    refs = tmp_path / "directory_refs.csv"
    _write(refs, REF_HEADER, [{"church_id": "dir-1", "name": "Directory Host Church",
                               "city": "Dir Town", "state": "CA",
                               "street_address": "500 Directory Ave",
                               "website": "https://directory.example", "phone": ""}])
    return candidates, index, refs, archives


def _args(candidates, index, refs, out, *, min_corpus="1", extra=()):
    return ["--candidates", str(candidates), "--archive-index", str(index),
            "--directory-refs", str(refs), "--output-dir", str(out),
            "--min-corpus-size", min_corpus, *extra]


# ----- end-to-end ----------------------------------------------------------------

def test_end_to_end_mixed_report(tmp_path, capsys):
    candidates, index, refs, _ = _scenario(tmp_path)
    out = tmp_path / "report"
    assert report.main(_args(candidates, index, refs, out)) == 0
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert summary["candidates_total"] == 10
    assert summary["excluded_duplicates"] == 1
    assert summary["candidates_with_website"] == 8
    assert summary["archived"] == 6 and summary["unarchived"] == 2
    assert summary["match"] == 2 and summary["conflict"] == 3
    assert summary["reject"] == 1 and summary["no_comparable"] == 0
    assert summary["conflict_class"] == {
        "none": 2, "two_channel_contradiction": 1, "cross_state_or_country_mismatch": 1,
        "multi_church_collision": 1, "non_congregation_site": 1,
        "unarchived_or_invalid": 2}
    assert summary["evidence_source"] == {"jsonld": 1, "plain_html": 5}
    assert summary["disposition"] == {"auto_accept": 2, "auto_reject": 1,
                                      "muse_review": 3, "discard": 2}
    assert summary["checker_version"] == report.VERSION
    assert summary["input_sha256"] == hashlib.sha256(candidates.read_bytes()).hexdigest()
    assert captured.err == ""
    for text in ("Alpha Church", "1 Alpha Way", "650-555-0100", "https://alpha.example",
                 str(candidates), str(out)):
        assert text not in captured.out and text not in captured.err

    for name in ("manifest.jsonl", "evidence.jsonl", "muse_conflicts.jsonl", "report.md"):
        assert (out / name).is_file()
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(out).st_mode) == 0o700
        assert all(stat.S_IMODE(os.stat(path).st_mode) == 0o600
                   for path in out.iterdir())
    manifest = [json.loads(line) for line in (out / "manifest.jsonl").read_text().splitlines()]
    statuses = {row["candidate_id"]: row["archive_status"] for row in manifest}
    assert statuses["C-3"] == "unarchived" and statuses["C-10"] == "unarchived"
    assert statuses["C-5"] == "excluded_duplicate" and statuses["C-1"] == "archived"
    assert len([row for row in manifest if row["candidate_id"] == "C-9"][0]["pages"]) == 2
    markdown = (out / "report.md").read_text()
    assert "Coverage: **archived 6/8" in markdown
    assert "unverified (unarchived)" in markdown
    assert "not a population accuracy estimate" in markdown
    for column in ("false_positive", "false_negative", "wrong_campus", "stale",
                   "unsupported_classification"):
        assert column in markdown
    assert "class:two_channel_contradiction" in markdown
    assert "source:jsonld" in markdown


def test_muse_conflicts_file_feeds_card3_router(tmp_path, capsys):
    candidates, index, refs, _ = _scenario(tmp_path)
    out = tmp_path / "report"
    assert report.main(_args(candidates, index, refs, out)) == 0
    capsys.readouterr()
    muse = [json.loads(line) for line in (out / "muse_conflicts.jsonl").read_text().splitlines()]
    assert {row["subject_id"] for row in muse} == {"C-2", "C-6", "C-8"}
    assert all(row["disposition"] == "muse_review" and row["subject_type"] == "candidate"
               for row in muse)
    routed = tmp_path / "routed"
    assert router.main(["--routing", str(out / "muse_conflicts.jsonl"),
                        "--out-dir", str(routed), "--outbox-dir", str(tmp_path / "outbox")]) == 0
    routed_summary = json.loads(capsys.readouterr().out)
    assert routed_summary["total_conflicts"] == 3
    assert routed_summary["candidate_rows"] == 3


def test_archive_index_csv_and_church_id_map(tmp_path, capsys):
    archives = tmp_path / "archives"
    _write_archive(archives / "c.html", _jsonld(_node(
        "Alpha Church", "https://alpha.example/", "1 Alpha Way", "Alpha Town", "CA",
        "650-555-0100")))
    candidates = tmp_path / "candidates.csv"
    _write(candidates, CAND_HEADER, [_candidate(
        "C-1", "Alpha Church", "1 Alpha Way", "Alpha Town", "CA",
        "+1 (650) 555-0100", "https://alpha.example")])
    index = tmp_path / "index.csv"
    _write(index, ["church_id", "html_path", "source_url", "fetched_at"],
           [{"church_id": "77", "html_path": "archives/c.html",
             "source_url": "https://alpha.example/", "fetched_at": STAMP}])
    mapping = tmp_path / "map.csv"
    _write(mapping, ["candidate_id", "church_id"],
           [{"candidate_id": "C-1", "church_id": "77"}])
    refs = tmp_path / "refs.csv"
    _write(refs, REF_HEADER, [{"church_id": "dir-1", "name": "Other",
                               "city": "Other Town", "state": "CA",
                               "street_address": "9 Other Way",
                               "website": "https://other.example", "phone": ""}])
    out = tmp_path / "report"
    assert report.main(["--candidates", str(candidates), "--archive-index", str(index),
                        "--directory-refs", str(refs), "--output-dir", str(out),
                        "--church-id-map", str(mapping), "--min-corpus-size", "1"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["archived"] == 1 and summary["match"] == 1
    assert summary["unarchived"] == 0


# ----- errors and corpus completeness ---------------------------------------------

def test_existing_output_dir_is_refused_without_damage(tmp_path, capsys):
    candidates, index, refs, _ = _scenario(tmp_path)
    out = tmp_path / "report"
    out.mkdir()
    (out / "keep.txt").write_text("original")
    assert report.main(_args(candidates, index, refs, out)) == 1
    assert (out / "keep.txt").read_text() == "original"
    assert sorted(path.name for path in out.iterdir()) == ["keep.txt"]
    captured = capsys.readouterr()
    assert captured.out == "" and "Traceback" not in captured.err


def test_full_directory_corpus_is_required(tmp_path, capsys):
    candidates, index, refs, _ = _scenario(tmp_path)
    out = tmp_path / "report"
    assert report.main(["--candidates", str(candidates), "--archive-index", str(index),
                        "--output-dir", str(out), "--min-corpus-size", "1"]) == 1
    error = capsys.readouterr().err
    assert "directory reference corpus" in error
    assert "C-1" not in error and "Alpha Church" not in error
    assert not out.exists()


def test_small_directory_corpus_is_refused_unless_allowed(tmp_path, capsys):
    candidates, index, refs, _ = _scenario(tmp_path)
    out = tmp_path / "report"
    assert report.main(["--candidates", str(candidates), "--archive-index", str(index),
                        "--directory-refs", str(refs), "--output-dir", str(out)]) == 1
    assert "directory reference corpus" in capsys.readouterr().err
    assert not out.exists()

    assert report.main(["--candidates", str(candidates), "--archive-index", str(index),
                        "--directory-refs", str(refs), "--output-dir", str(out),
                        "--min-corpus-size", "1"]) == 0
    assert "partial reference corpus" not in capsys.readouterr().err


def test_partial_corpus_opt_in_warns_in_markdown(tmp_path, capsys):
    candidates, index, refs, _ = _scenario(tmp_path)
    out = tmp_path / "report"
    assert report.main(["--candidates", str(candidates), "--archive-index", str(index),
                        "--output-dir", str(out), "--allow-partial-corpus"]) == 0
    captured = capsys.readouterr()
    assert "partial reference corpus" in captured.err
    markdown = (out / "report.md").read_text()
    assert "WARNING: partial reference corpus" in markdown
    assert "WARNING" in markdown and "underestimated" in markdown


def test_missing_candidate_column_fails_safely(tmp_path, capsys):
    candidates = tmp_path / "candidates.csv"
    _write(candidates, ["candidate_id", "candidate_name"], [{"candidate_id": "C-1",
                                                             "candidate_name": "Alpha Church"}])
    index = _index(tmp_path / "index.jsonl", [])
    out = tmp_path / "report"
    assert report.main(["--candidates", str(candidates), "--archive-index", str(index),
                        "--output-dir", str(out)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "official_url" in captured.err
    assert "Alpha Church" not in captured.err and str(candidates) not in captured.err


def test_recorded_redirect_and_same_church_rows_end_to_end(tmp_path, capsys):
    archives = tmp_path / "archives"
    _write_archive(archives / "r1.html", _plain(
        "Lambda Church", "1 Lambda Way", "Lambda Town", "CA", tel="+1 650-555-0101"))
    _write_archive(archives / "r2.html", _plain(
        "Unrelated Shop", "9 Market Street", "Far City", "CA"))
    _write_archive(archives / "d1.html", _plain(
        "Mu Church", "1 Mu Way", "Mu Town", "CA", tel="+1 650-555-0102"))
    candidates = tmp_path / "candidates.csv"
    _write(candidates, CAND_HEADER, [
        _candidate("R-1", "Lambda Church", "1 Lambda Way", "Lambda Town", "CA",
                   "+1 (650) 555-0101", "https://old-lambda.example"),
        _candidate("R-2", "Nu Church", "1 Nu Way", "Nu Town", "CA", "",
                   "https://old-nu.example"),
        _candidate("D-1", "Mu Church", "", "Mu Town", "CA", "+1 (650) 555-0102",
                   "https://mu.example"),
        _candidate("D-2", "Mu Church", "", "Mu Town", "CA", "650.555.0102",
                   "https://www.mu.example/"),
    ])
    index = _index(tmp_path / "index.jsonl", [
        {"subject_id": "R-1", "pages": [{"html_path": "archives/r1.html",
                                         "source_url": "https://new-lambda.example/",
                                         "requested_url": "https://old-lambda.example/",
                                         "fetched_at": STAMP}]},
        {"subject_id": "R-2", "pages": [{"html_path": "archives/r2.html",
                                         "source_url": "https://shop.example/",
                                         "requested_url": "https://old-nu.example/",
                                         "fetched_at": STAMP}]},
        {"subject_id": "D-1", "html_path": "archives/d1.html",
         "source_url": "https://mu.example/", "fetched_at": STAMP},
        {"subject_id": "D-2", "html_path": "archives/d1.html",
         "source_url": "https://mu.example/", "fetched_at": STAMP},
    ])
    refs = tmp_path / "directory_refs.csv"
    _write(refs, REF_HEADER, [{"church_id": "dir-1", "name": "Directory Host Church",
                               "city": "Dir Town", "state": "CA",
                               "street_address": "500 Directory Ave",
                               "website": "https://directory.example", "phone": ""}])
    out = tmp_path / "report"
    assert report.main(_args(candidates, index, refs, out)) == 0
    capsys.readouterr()
    rows = {row["candidate_id"]: row["decision"] for row in
            (json.loads(line) for line in (out / "evidence.jsonl").read_text().splitlines())
            if "decision" in row}
    assert rows["R-1"]["conflict_class"] == "none"
    assert rows["R-2"]["reason"] == "cross_host_unrelated_redirect"
    assert rows["D-1"]["conflict_class"] == "none" and rows["D-1"]["site_shared_by"] == 1
    assert rows["D-2"]["conflict_class"] == "none"
