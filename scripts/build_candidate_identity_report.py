"""Offline private identity report for Muse candidates; no network, DB or R2 access.

Owner run (private machine, private inputs; nothing here is committed):

    python3 -m scripts.build_candidate_identity_report \
        --candidates /private/muse_candidates.csv \
        --archive-index /private/archive_index.jsonl \
        --directory-refs /private/directory_refs.csv \
        --output-dir /private/candidate_identity_report_2026-12-09

The archive index maps a candidate (`subject_id`/`candidate_id`) or a published
`church_id` (via `--church-id-map`) to one archived local HTML page or a
`pages` list. Only archived pages are evaluated; a candidate without a readable
archive is explicitly counted as unarchived (C7), never as no_comparable.

A full directory reference export is required so `site_shared_by` is not
underestimated; a small corpus is refused unless `--allow-partial-corpus` is
explicitly passed (then the Markdown report warns and marks the corpus partial).

stdout is one aggregate count JSON. All detail (JSONL evidence, Markdown report,
Muse conflicts) is written to a new 0700 directory as 0600 files.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

from backend.scrapers_v2.identity import VERSION, check_identity_pages
from backend.scrapers_v2.identity_routing import (
    build_corpus_index,
    classify_identity,
    missing_archive_decision,
)

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_CANDIDATE_COLUMNS = ("candidate_id", "official_url")
REVIEW_COLUMNS = ("stratum", "reviewed_n", "false_positive", "false_negative", "wrong_campus",
                  "stale", "unsupported_classification", "reviewer", "reviewed_at", "notes")


class SafeError(Exception):
    """An error whose message carries no candidate name, address, phone, URL or path."""


def _get(row: dict, key: str) -> str:
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [{(key or ""): ("" if value is None else value) for key, value in row.items() if key}
                for row in csv.DictReader(handle)]


def _write_private_text(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
        out.write(text)


def _write_private_jsonl(path: Path, rows: list[dict]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _reference(candidate: dict) -> dict:
    return {
        "name": _get(candidate, "candidate_name"),
        "website": _get(candidate, "official_url"),
        "phone": _get(candidate, "phone"),
        # Non-Latin native name, used only for name binding on the page.
        "native_name": _get(candidate, "current_name_native"),
        "address": {
            "streetAddress": _get(candidate, "street_address"),
            "addressLocality": _get(candidate, "city"),
            "addressRegion": _get(candidate, "state"),
        },
    }


def _directory_reference(row: dict) -> dict | None:
    subject = (_get(row, "subject_id") or _get(row, "church_id"))
    if not subject:
        return None
    street = (_get(row, "street_address") or _get(row, "address")
              or _get(row, "streetAddress"))
    return {
        "subject_id": subject,
        "name": _get(row, "name"),
        "website": _get(row, "website") or _get(row, "official_url"),
        "phone": _get(row, "phone"),
        "address": {
            "streetAddress": street,
            "addressLocality": _get(row, "city") or _get(row, "addressLocality"),
            "addressRegion": _get(row, "state") or _get(row, "addressRegion"),
        },
    }


def load_candidates(path: Path) -> tuple[str, list[dict]]:
    """(input sha256, rows) read with the exact CAND_COLS names build_seeds writes."""
    raw = path.read_bytes()
    rows = _read_csv(path)
    missing = [column for column in REQUIRED_CANDIDATE_COLUMNS
               if rows and column not in rows[0]]
    if missing:
        raise SafeError(f"candidates csv lacks column {missing[0]}")
    seen = set()
    for row in rows:
        candidate_id = _get(row, "candidate_id")
        if not candidate_id:
            raise SafeError("candidates csv has a row without candidate_id")
        if candidate_id in seen:
            raise SafeError("candidates csv has a repeated candidate_id")
        seen.add(candidate_id)
    return hashlib.sha256(raw).hexdigest(), rows


def _page_spec(row: dict) -> dict:
    page = {key: _get(row, key) for key in ("html_path", "source_url", "fetched_at")}
    if not page["html_path"] or not page["source_url"] or not page["fetched_at"]:
        raise SafeError("archive index page lacks html_path/source_url/fetched_at")
    # Optional: the URL originally requested when source_url is the final URL
    # after redirects; lets the checker treat a recorded redirect's pages as the site.
    if _get(row, "requested_url"):
        page["requested_url"] = _get(row, "requested_url")
    return page


def load_archive_index(path: Path) -> tuple[dict[str, list[dict]], Path]:
    """subject key -> ordered page specs; relative html_path is under the index's dir."""
    text = path.read_text(encoding="utf-8-sig")
    entries: list[tuple[str, dict]] = []
    if path.suffix.lower() in (".jsonl", ".ndjson") or text.lstrip().startswith("{"):
        for line in text.splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise SafeError("archive index row is not an object")
            key = (_get(row, "subject_id") or _get(row, "candidate_id")
                   or _get(row, "external_id") or _get(row, "church_id"))
            if not key:
                raise SafeError("archive index row has no subject key")
            pages = row.get("pages")
            if pages is None:
                entries.append((key, _page_spec(row)))
            elif isinstance(pages, list) and pages:
                for page in pages:
                    if not isinstance(page, dict):
                        raise SafeError("archive index page is not an object")
                    entries.append((key, _page_spec(page)))
            else:
                raise SafeError("archive index has an empty pages list")
    else:
        for row in _read_csv(path):
            key = (_get(row, "subject_id") or _get(row, "candidate_id")
                   or _get(row, "external_id") or _get(row, "church_id"))
            if not key:
                raise SafeError("archive index row has no subject key")
            entries.append((key, _page_spec(row)))
    index: dict[str, list[dict]] = {}
    for key, page in entries:
        index.setdefault(key, []).append(page)
    return index, path.parent


def load_church_map(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    mapping = {}
    for row in _read_csv(path):
        candidate_id = _get(row, "candidate_id")
        church_id = _get(row, "church_id")
        if candidate_id and church_id:
            mapping[candidate_id] = church_id
    return mapping


def _pages_for(candidate_id: str, index: dict[str, list[dict]],
               church_map: dict[str, str], base: Path) -> tuple[list[dict], list[dict]]:
    """(pages, provenance) or ([], provenance) when the archive is incomplete."""
    keys = [candidate_id]
    if candidate_id in church_map:
        keys.append(church_map[candidate_id])
    specs = next((index[key] for key in keys if key in index), None)
    if not specs:
        return [], []
    pages, provenance = [], []
    for spec in specs:
        html_path = Path(spec["html_path"])
        if not html_path.is_absolute():
            html_path = base / html_path
        try:
            raw = html_path.read_bytes()
        except OSError:
            return [], [{**spec, "reason": "missing_archive_page"}]
        if not raw:
            return [], [{**spec, "reason": "empty_archive"}]
        page = {"raw_html": raw, "source_url": spec["source_url"],
                "fetched_at": spec["fetched_at"]}
        if spec.get("requested_url"):
            page["requested_url"] = spec["requested_url"]
        pages.append(page)
        provenance.append(dict(spec))
    return pages, provenance


def _corpus(directory_refs: list[dict], candidate_refs: list[dict]) -> dict:
    return {"index": build_corpus_index([*directory_refs, *candidate_refs])}


def _code_revision() -> str:
    try:
        result = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=10)
        revision = result.stdout.strip()
        return revision if result.returncode == 0 and len(revision) == 40 else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _markdown(*, argv: list[str], observed_at: str, revision: str, summary: dict,
              corpus: dict, coverage: str, input_hashes: dict, partial: bool) -> str:
    classes = summary["conflict_class"]
    sources = summary["evidence_source"]

    def block(title: str, values: dict) -> str:
        lines = [f"### {title}", "", "| value | count |", "|---|---:|"]
        lines += [f"| `{name}` | {count} |" for name, count in sorted(values.items())]
        return "\n".join(lines)

    review_rows = [
        "| " + " | ".join([stratum] + [""] * (len(REVIEW_COLUMNS) - 1)) + " |"
        for stratum in ([f"class:{name}" for name in sorted(classes)]
                        + [f"source:{name}" for name in sorted(sources)]
                        + ["all_archived"])
    ]
    verdict_counts = {key: summary[key] for key in ("match", "conflict", "reject", "no_comparable")}
    partial_note = (
        "**WARNING: partial reference corpus.** `site_shared_by` and cross-record "
        "collisions may be underestimated; do not treat C1/C4 results as complete."
        if partial else
        "Reference corpus supplied in full for this run.")
    lines = [
        f"# Candidate identity report ({observed_at})",
        "",
        f"Command: `{shlex.join(['python3', '-m', 'scripts.build_candidate_identity_report', *argv])}`",
        "",
        f"- Code revision: `{revision}`",
        f"- Checker version: `{summary['checker_version']}`",
        f"- Inputs (sha256): {json.dumps(input_hashes, sort_keys=True)}",
        f"- Corpus: {corpus['size']} references ({corpus['distinct_hosts']} hosts; "
        f"{corpus['shared_hosts']} hosts shared by >= 2 records). {partial_note}",
        "",
        "## Denominator and coverage",
        "",
        "Selection rule: rows with `duplicate_of_church_id` set are excluded and",
        "counted below; of the remaining rows, `official_url` non-empty is the",
        "evaluated denominator. `possible_match_*` rows are kept (they are candidates).",
        "",
        "| step | count |",
        "|---|---:|",
        f"| rows in muse_candidates.csv | {summary['candidates_total']} |",
        f"| excluded duplicates (`duplicate_of_church_id` set) | {summary['excluded_duplicates']} |",
        f"| candidates with a website (evaluated denominator) | {summary['candidates_with_website']} |",
        f"| archived (usable local HTML) | {summary['archived']} |",
        f"| unarchived (C7, **unverified — not passed**) | {summary['unarchived']} |",
        "",
        f"Coverage: **archived {coverage} of candidates_with_website**. The unarchived",
        "remainders are `unverified (unarchived)`; they are not evidence of a match and",
        "must not be counted as evaluated.",
        "",
        "## Results (archived sample only)",
        "",
        block("Verdict", verdict_counts),
        "",
        block("Conflict class", classes),
        "",
        block("Disposition", summary["disposition"]),
        "",
        block("Evidence source", sources),
        "",
        "## Metric declaration",
        "",
        "These are **regression coverage counts from deterministic rules** over the",
        "archived sample. They are not a population accuracy estimate and cannot",
        "self-certify accuracy. A separate, independently adjudicated stratified sample",
        "is required, including false positives, false negatives, wrong-campus,",
        "stale-source and unsupported-classification cases. Fill one row per stratum:",
        "",
        "| " + " | ".join(REVIEW_COLUMNS) + " |",
        "|" + "|".join(["---"] * len(REVIEW_COLUMNS)) + "|",
        *review_rows,
        "",
        "## Limits",
        "",
        "- Q5=A: no live HTTP, R2 or database access is performed; unarchived candidates",
        "  need an owner-approved archive/fetch step (or the normal post-publish fetch).",
        "- A candidate is evaluated only when every page listed for it is readable and",
        "  non-empty; a missing page is reported as unarchived, never as no_comparable.",
        "- The report is private: do not paste candidate names, URLs, ids or this file",
        "  into public logs, PRs or CI output.",
        "",
    ]
    return "\n".join(lines)


def run(args) -> dict:
    out_dir = Path(args.output_dir)
    if out_dir.exists() or out_dir.is_symlink():
        raise OSError("output directory already exists")
    input_sha, rows = load_candidates(Path(args.candidates))
    index, index_base = load_archive_index(Path(args.archive_index))
    church_map = load_church_map(Path(args.church_id_map) if args.church_id_map else None)

    duplicates = [row for row in rows if _get(row, "duplicate_of_church_id")]
    duplicate_ids = {_get(row, "candidate_id") for row in duplicates}
    evaluated_rows = [row for row in rows if _get(row, "candidate_id") not in duplicate_ids]
    with_website = [row for row in evaluated_rows if _get(row, "official_url")]

    directory_refs: list[dict] = []
    if args.directory_refs:
        for row in _read_csv(Path(args.directory_refs)):
            reference = _directory_reference(row)
            if reference is not None:
                directory_refs.append(reference)
    partial = not directory_refs or len(directory_refs) < args.min_corpus_size
    if not args.allow_partial_corpus and (not directory_refs
                                          or len(directory_refs) < args.min_corpus_size):
        raise SafeError(
            "a full directory reference corpus is required: pass --directory-refs "
            f"with at least --min-corpus-size references (currently {len(directory_refs)}); "
            "use --allow-partial-corpus only for a smoke test")

    candidate_refs = [
        {"subject_id": _get(row, "candidate_id"), "subject_type": "candidate", **_reference(row)}
        for row in with_website]
    corpus = _corpus(directory_refs, candidate_refs)
    corpus_index = corpus["index"]

    evidence, manifest, muse_conflicts = [], [], []
    verdicts: Counter[str] = Counter()
    classes: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    dispositions: Counter[str] = Counter()
    archived = 0
    for row in duplicates:
        evidence.append({"candidate_id": _get(row, "candidate_id"),
                         "archive_status": "excluded_duplicate",
                         "duplicate_of_church_id": _get(row, "duplicate_of_church_id")})
        manifest.append({"candidate_id": _get(row, "candidate_id"),
                         "archive_status": "excluded_duplicate", "pages": []})
    for row in with_website:
        candidate_id = _get(row, "candidate_id")
        reference = _reference(row)
        pages, provenance = _pages_for(candidate_id, index, church_map, index_base)
        manifest.append({"candidate_id": candidate_id,
                         "archive_status": "archived" if pages else "unarchived",
                         "pages": provenance})
        if not pages:
            reason = (provenance[0].get("reason") if provenance else "missing_archive")
            decision = missing_archive_decision(candidate_id, "candidate", reason)
            evidence.append({"candidate_id": candidate_id, "archive_status": "unarchived",
                             "reason": reason, "decision": decision.private_record()})
            classes[decision.conflict_class] += 1
            dispositions[decision.disposition] += 1
            continue
        archived += 1
        result = check_identity_pages(pages, reference)
        decision = classify_identity(candidate_id, "candidate", result, reference, corpus_index)
        evidence.append({"candidate_id": candidate_id, "archive_status": "archived",
                         "pages_checked": len(result.raw_sha256_list),
                         "result": result.report(), "decision": decision.private_record()})
        verdicts[decision.verdict] += 1
        classes[decision.conflict_class] += 1
        sources[result.evidence_source] += 1
        dispositions[decision.disposition] += 1
        if decision.disposition == "muse_review":
            muse_conflicts.append(decision.private_record())

    summary = {
        "candidates_total": len(rows),
        "excluded_duplicates": len(duplicates),
        "candidates_with_website": len(with_website),
        "archived": archived,
        "unarchived": len(with_website) - archived,
        "match": verdicts["match"],
        "conflict": verdicts["conflict"],
        "reject": verdicts["reject"],
        "no_comparable": verdicts["no_comparable"],
        "conflict_class": dict(classes),
        "evidence_source": dict(sources),
        "disposition": dict(dispositions),
        "checker_version": VERSION,
        "input_sha256": input_sha,
    }
    denominator = summary["candidates_with_website"]
    coverage = f"{archived}/{denominator}" + (f" ({archived / denominator:.1%})"
                                              if denominator else "")
    input_hashes = {"candidates": input_sha, "archive_index": _file_sha256(Path(args.archive_index))}
    if args.directory_refs:
        input_hashes["directory_refs"] = _file_sha256(Path(args.directory_refs))
    if args.church_id_map:
        input_hashes["church_id_map"] = _file_sha256(Path(args.church_id_map))
    observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    markdown = _markdown(
        argv=list(getattr(args, "argv", [])), observed_at=observed_at,
        revision=_code_revision(), summary=summary,
        corpus={"size": corpus_index.subject_count,
                "distinct_hosts": len(corpus_index.site_shared_by),
                "shared_hosts": sum(1 for count in corpus_index.site_shared_by.values()
                                    if count >= 2)},
        coverage=coverage, input_hashes=input_hashes, partial=partial)

    out_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass
    _write_private_jsonl(out_dir / "manifest.jsonl", manifest)
    _write_private_jsonl(out_dir / "evidence.jsonl", evidence)
    _write_private_jsonl(out_dir / "muse_conflicts.jsonl", muse_conflicts)
    _write_private_text(out_dir / "report.md", markdown)
    if partial:
        print("partial reference corpus: site_shared_by may be underestimated; "
              "pass --directory-refs with the full directory export", file=sys.stderr)
    return summary


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--candidates", required=True, type=Path,
                        help="private muse_candidates.csv (CAND_COLS)")
    parser.add_argument("--archive-index", required=True, type=Path,
                        help="private JSONL/CSV mapping subject/church id -> local archived pages")
    parser.add_argument("--output-dir", required=True, type=Path,
                        help="new private directory (0700; files 0600)")
    parser.add_argument("--directory-refs", default=None,
                        help="private directory reference CSV for the collision corpus")
    parser.add_argument("--church-id-map", default=None,
                        help="optional CSV: candidate_id,church_id for published candidates")
    parser.add_argument("--min-corpus-size", type=int, default=1000,
                        help="refuse a directory corpus smaller than this (default 1000)")
    parser.add_argument("--allow-partial-corpus", action="store_true",
                        help="smoke test only: proceed without a full directory corpus")
    args = parser.parse_args(argv)
    args.argv = argv
    try:
        summary = run(args)
    except SafeError as exc:
        print(f"Candidate identity report failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, RecursionError):
        print("Candidate identity report failed; check private inputs and output directory.",
              file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
