"""Check a private JSONL manifest against local archived HTML; no network calls.

Each row: subject_id and reference, plus either one page (`html_path`,
`source_url`, `fetched_at`) or `pages: [{html_path, source_url, fetched_at}, ...]`
for an in-scope multi-page site. Optional `subject_type` is `church` (default)
or `candidate`. Reference fields are documented in
backend.scrapers_v2.identity; several distinct addresses in the pages abstain
instead of picking one. Duplicate subjects are rejected rather than silently
replacing evidence. This is the offline PR 2 adapter; runtime integration and
Muse dispatch are separate consumers, not implied by generating this report.

Pass `--routing-output PRIVATE.jsonl` to also emit the C0-C7 conflict routing
records. That file is created with `O_EXCL` and mode 0600, and stdout only gains
aggregate routing counts: no subject id, URL, name, phone or address is printed.

Run: python -m scripts.check_website_identity --input PRIVATE.jsonl --output PRIVATE.jsonl
Only aggregate counts reach stdout; errors do not echo input or file contents.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys

from backend.scrapers_v2.identity import check_identity_pages
from backend.scrapers_v2.identity_routing import (
    CorpusIndex,
    RoutingDecision,
    build_corpus_index,
    classify_identity,
)


def _pages(manifest: Path, row: dict) -> list[dict]:
    """The row's archived pages, one (legacy shape) or several."""
    if "pages" in row:
        rows = row["pages"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("invalid pages")
    else:
        rows = [{key: row[key] for key in ("html_path", "source_url", "fetched_at")}]
    pages = []
    for page in rows:
        if not isinstance(page, dict):
            raise ValueError("invalid page")
        for key in ("source_url", "fetched_at", "html_path"):
            if not isinstance(page.get(key), str) or not page[key]:
                raise ValueError("missing provenance")
        raw_path = Path(page["html_path"])
        if not raw_path.is_absolute():
            raw_path = manifest.parent / raw_path
        entry = {"raw_html": raw_path.read_bytes(), "source_url": page["source_url"],
                 "fetched_at": page["fetched_at"]}
        if isinstance(page.get("requested_url"), str) and page["requested_url"]:
            entry["requested_url"] = page["requested_url"]
        pages.append(entry)
    return pages


def _rows(manifest: Path) -> list[dict]:
    rows = []
    seen = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        subject = row["subject_id"]
        if not isinstance(subject, str) or not subject or subject in seen:
            raise ValueError("invalid or repeated subject")
        seen.add(subject)
        if not isinstance(row["reference"], dict):
            raise ValueError("invalid reference")
        rows.append(row)
    return rows


def _evaluate(manifest: Path, with_routing: bool) -> tuple[list[dict], list[RoutingDecision] | None]:
    """Compute every report (and routing decision) before writing anything."""
    rows = _rows(manifest)
    corpus: CorpusIndex | None = None
    if with_routing:
        corpus = build_corpus_index(
            [{**row["reference"], "subject_id": row["subject_id"],
              "subject_type": row.get("subject_type", "church")} for row in rows])
    reports: list[dict] = []
    decisions: list[RoutingDecision] | None = [] if with_routing else None
    for row in rows:
        subject = row["subject_id"]
        reference = row["reference"]
        result = check_identity_pages(_pages(manifest, row), reference)
        reports.append({"subject_id": subject, **result.report()})
        if decisions is not None:
            subject_type = row.get("subject_type", "church")
            if not isinstance(subject_type, str):
                raise ValueError("invalid subject type")
            decisions.append(classify_identity(subject, subject_type, result, reference, corpus))
    return reports, decisions


def build_report(manifest: Path) -> list[dict]:
    """The private identity report rows (kept for existing callers)."""
    return _evaluate(manifest, False)[0]


def _write_private(path: Path, rows: list[dict]) -> None:
    """Exclusive-create a 0600 private JSONL; never overwrite earlier evidence."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--routing-output", type=Path, default=None,
                        help="optional private 0600 JSONL of C0-C7 routing records")
    args = parser.parse_args(argv)
    try:
        reports, decisions = _evaluate(args.input, args.routing_output is not None)
        # Validate every destination first so a refusal cannot leave a partial set.
        if args.output.exists() or (args.routing_output and args.routing_output.exists()):
            raise FileExistsError("refusing to overwrite an existing report")
        # Exclusive create avoids destroying an earlier evidence bundle or input.
        with args.output.open("x", encoding="utf-8") as out:
            for row in reports:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
        if args.routing_output is not None:
            _write_private(args.routing_output, [decision.private_record() for decision in decisions])
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Identity report failed; check private inputs and output destination.", file=sys.stderr)
        return 1
    counts = Counter(row["verdict"] for row in reports)
    summary = {"subjects": len(reports), **{key: counts[key] for key in
               ("match", "conflict", "no_comparable")}}
    if decisions is not None:
        summary["routing"] = RoutingDecision.public_summary(decisions)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
