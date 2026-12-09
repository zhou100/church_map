"""Check a private JSONL manifest against local archived HTML; no network calls.

Each row: subject_id and reference, plus either one page (`html_path`,
`source_url`, `fetched_at`) or `pages: [{html_path, source_url, fetched_at}, ...]`
for an in-scope multi-page site. Reference fields are documented in
backend.scrapers_v2.identity; several distinct addresses in the pages abstain
instead of picking one. Duplicate subjects are rejected rather than silently
replacing evidence. This is the offline PR 2 adapter; runtime integration and
Muse dispatch are separate consumers, not implied by generating this report.

Run: python -m scripts.check_website_identity --input PRIVATE.jsonl --output PRIVATE.jsonl
Only aggregate counts reach stdout; errors do not echo input or file contents.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

from backend.scrapers_v2.identity import check_identity_pages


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
        pages.append({"raw_html": raw_path.read_bytes(), "source_url": page["source_url"],
                      "fetched_at": page["fetched_at"]})
    return pages


def build_report(manifest: Path) -> list[dict]:
    reports = []
    seen = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        subject = row["subject_id"]
        if not isinstance(subject, str) or not subject or subject in seen:
            raise ValueError("invalid or repeated subject")
        seen.add(subject)
        reference = row["reference"]
        if not isinstance(reference, dict):
            raise ValueError("invalid reference")
        result = check_identity_pages(_pages(manifest, row), reference)
        reports.append({"subject_id": subject, **result.report()})
    return reports


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        reports = build_report(args.input)
        # Exclusive create avoids destroying an earlier evidence bundle or input.
        with args.output.open("x", encoding="utf-8") as out:
            for row in reports:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Identity report failed; check private inputs and output destination.", file=sys.stderr)
        return 1
    counts = Counter(row["verdict"] for row in reports)
    print(json.dumps({"subjects": len(reports), **{key: counts[key] for key in
                      ("match", "conflict", "no_comparable")}}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
