"""Repeatable search baseline against the public ChurchMap API (#155).

Measures the share of sampled local searches that include at least one church
with a sourced Sunday service time and sourced street address in the first five
results, split by metro.

Read-only against the public `/api/churches` endpoint using the exact automatic
local-search parameters the frontend sends (`auto_radius=1`, `limit=5`). Uses a
fixed, versioned sample (`scripts/data/search_baseline_sample.json`) and a
gentle request rate (`--delay-seconds`, default 0.35s). Never calls `/enrich`,
paid APIs, or the database; outputs counts and shares only, with no target set.

Usage:
    python -m scripts.search_visit_baseline
    python -m scripts.search_visit_baseline --api-url https://churchmap-api.onrender.com --json-out baseline.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import requests

DEFAULT_API_URL = "https://churchmap-api.onrender.com"
DEFAULT_SAMPLE_PATH = Path(__file__).resolve().parent / "data" / "search_baseline_sample.json"
DEFAULT_DELAY_SECONDS = 0.35
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_RETRIES = 2
USER_AGENT = "ChurchMap-SearchBaseline/1.0 (+https://churchmap.yujun.net)"

# Explicit Sunday mention in English or Spanish (e.g., "Sun", "Sundays", "Los domingos").
_SUNDAY_RE = re.compile(r"\b(sun(?:day)?s?|domingos?)\b", re.IGNORECASE)


def _non_blank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def mentions_sunday(service_times: Any) -> bool:
    """True when `service_times` explicitly mentions Sunday (English or Spanish)."""
    return _non_blank(service_times) and bool(_SUNDAY_RE.search(service_times))


def has_sourced_visit_details(church: Mapping[str, Any]) -> bool:
    """True when the list row has both a verified service time and verified address.

    `visit_details` is computed server-side from `church_fact_sources`
    (`checked_at IS NOT NULL` for both `service_times` and `address`). Requiring
    non-blank values guards against empty columns even on older server builds.
    """
    return (
        bool(church.get("visit_details"))
        and _non_blank(church.get("service_times"))
        and _non_blank(church.get("address"))
    )


def has_sourced_sunday_time_and_address(church: Mapping[str, Any]) -> bool:
    """True when the church has verified service time + address AND explicitly names Sunday."""
    return has_sourced_visit_details(church) and mentions_sunday(church.get("service_times"))


def has_any_time_and_address(church: Mapping[str, Any]) -> bool:
    """Secondary diagnostic: non-blank service_times and address regardless of verification."""
    return _non_blank(church.get("service_times")) and _non_blank(church.get("address"))


def build_query_params(search: Mapping[str, Any], top_k: int) -> list[tuple[str, str]]:
    """Query parameters matching Search's automatic local search."""
    params: list[tuple[str, str]] = [
        ("city", str(search["city"])),
        ("state", str(search["state"])),
        ("auto_radius", "1"),
        ("sort", str(search.get("sort") or "nearest")),
        ("limit", str(top_k)),
        ("offset", "0"),
    ]
    for lang in search.get("prefer_language") or []:
        params.append(("prefer_language", str(lang)))
    for kids in search.get("prefer_kids_need") or []:
        params.append(("prefer_kids_need", str(kids)))
    return params


def load_sample(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data.get("searches"), list) or not data["searches"]:
        raise ValueError(f"Sample file {path} must define a non-empty 'searches' list")
    return data, sha256


def fetch_search_page(
    session: requests.Session,
    api_url: str,
    params: Sequence[tuple[str, str]],
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Fetch one page from `/api/churches`, retrying transient 429/5xx errors gently."""
    url = f"{api_url.rstrip('/')}/api/churches"
    last_error: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = session.get(
                url,
                params=list(params),
                timeout=timeout_seconds,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if not isinstance(payload, list):
                    raise ValueError(f"Expected list response, got {type(payload).__name__}")
                headers = {
                    k.lower(): v for k, v in resp.headers.items()
                    if k.lower().startswith("x-search-")
                }
                return payload, headers
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                sleep(min(2.0 ** (attempt + 1), 8.0))
                continue
            raise RuntimeError(f"HTTP {resp.status_code}")
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < max_retries:
                sleep(min(2.0 ** (attempt + 1), 8.0))
                continue
            raise
    raise RuntimeError(f"Request failed: {last_error}")


def evaluate_sample(
    sample: Mapping[str, Any],
    *,
    sample_sha256: str,
    api_url: str,
    fetcher: Callable[[Sequence[tuple[str, str]]], tuple[list[dict[str, Any]], dict[str, str]]],
    delay_seconds: float = DEFAULT_DELAY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Run every search in `sample` and aggregate counts/shares by metro and overall."""
    observed_at = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    top_k = int(sample.get("top_k") or 5)
    searches = sample["searches"]

    per_search: list[dict[str, Any]] = []
    metros: dict[str, dict[str, Any]] = {}

    for idx, search in enumerate(searches):
        if idx > 0 and delay_seconds > 0:
            sleep(delay_seconds)
        params = build_query_params(search, top_k)
        metro_slug = str(search["metro_slug"])
        bucket = metros.setdefault(
            metro_slug,
            {
                "metro_rank": int(search["metro_rank"]),
                "metro_slug": metro_slug,
                "metro_name": str(search["metro_name"]),
                "sampled": 0,
                "completed": 0,
                "errors": 0,
                "sourced_sunday_top5": 0,
                "sourced_any_time_top5": 0,
                "any_time_and_address_top5": 0,
            },
        )
        bucket["sampled"] += 1

        try:
            rows, headers = fetcher(params)
        except Exception as exc:  # noqa: BLE001
            bucket["errors"] += 1
            per_search.append(
                {
                    "id": search["id"],
                    "metro_slug": metro_slug,
                    "city": search["city"],
                    "state": search["state"],
                    "sort": search.get("sort") or "nearest",
                    "prefer_language": list(search.get("prefer_language") or []),
                    "prefer_kids_need": list(search.get("prefer_kids_need") or []),
                    "status": "error",
                    "error": str(exc),
                }
            )
            continue

        top_rows = rows[:top_k]
        sunday_hits = sum(1 for row in top_rows if has_sourced_sunday_time_and_address(row))
        sourced_hits = sum(1 for row in top_rows if has_sourced_visit_details(row))
        any_hits = sum(1 for row in top_rows if has_any_time_and_address(row))

        bucket["completed"] += 1
        if sunday_hits > 0:
            bucket["sourced_sunday_top5"] += 1
        if sourced_hits > 0:
            bucket["sourced_any_time_top5"] += 1
        if any_hits > 0:
            bucket["any_time_and_address_top5"] += 1

        per_search.append(
            {
                "id": search["id"],
                "metro_slug": metro_slug,
                "city": search["city"],
                "state": search["state"],
                "sort": search.get("sort") or "nearest",
                "prefer_language": list(search.get("prefer_language") or []),
                "prefer_kids_need": list(search.get("prefer_kids_need") or []),
                "status": "ok",
                "returned_rows": len(top_rows),
                "radius_miles": headers.get("x-search-radius-miles"),
                "widened": headers.get("x-search-widened"),
                "sourced_sunday_hits_in_top5": sunday_hits,
                "sourced_any_time_hits_in_top5": sourced_hits,
                "any_time_and_address_hits_in_top5": any_hits,
                "has_sourced_sunday_top5": sunday_hits > 0,
                "has_sourced_any_time_top5": sourced_hits > 0,
                "has_any_time_and_address_top5": any_hits > 0,
            }
        )

    metro_rows = sorted(metros.values(), key=lambda m: (m["metro_rank"], m["metro_slug"]))
    for m in metro_rows:
        denom = m["completed"]
        m["sourced_sunday_share"] = round(m["sourced_sunday_top5"] / denom, 4) if denom else None
        m["sourced_any_time_share"] = round(m["sourced_any_time_top5"] / denom, 4) if denom else None
        m["any_time_and_address_share"] = round(m["any_time_and_address_top5"] / denom, 4) if denom else None

    total_sampled = sum(m["sampled"] for m in metro_rows)
    total_completed = sum(m["completed"] for m in metro_rows)
    total_errors = sum(m["errors"] for m in metro_rows)
    total_sunday = sum(m["sourced_sunday_top5"] for m in metro_rows)
    total_sourced = sum(m["sourced_any_time_top5"] for m in metro_rows)
    total_any = sum(m["any_time_and_address_top5"] for m in metro_rows)

    return {
        "observed_at_utc": observed_at.isoformat().replace("+00:00", "Z"),
        "api_url": api_url.rstrip("/"),
        "sample_version": sample.get("version"),
        "sample_sha256": sample_sha256,
        "top_k": top_k,
        "delay_seconds": delay_seconds,
        "target": None,
        "definitions": {
            "grain": f"one sampled /api/churches query (first {top_k} results, auto_radius=1)",
            "sourced_sunday_top5": (
                "at least one of the first 5 results has visit_details=true (checked "
                "church_fact_sources for service_times and address), non-blank address, "
                "and service_times explicitly mentioning Sunday (Sun/Sunday/Domingo)"
            ),
            "sourced_any_time_top5": (
                "at least one of the first 5 results has visit_details=true with non-blank "
                "service_times and address (even if the text omits the word Sunday)"
            ),
            "any_time_and_address_top5": (
                "diagnostic: at least one of the first 5 results has non-blank service_times "
                "and address regardless of verification status"
            ),
        },
        "overall": {
            "sampled": total_sampled,
            "completed": total_completed,
            "errors": total_errors,
            "sourced_sunday_top5": total_sunday,
            "sourced_sunday_share": round(total_sunday / total_completed, 4) if total_completed else None,
            "sourced_any_time_top5": total_sourced,
            "sourced_any_time_share": round(total_sourced / total_completed, 4) if total_completed else None,
            "any_time_and_address_top5": total_any,
            "any_time_and_address_share": round(total_any / total_completed, 4) if total_completed else None,
        },
        "by_metro": metro_rows,
        "searches": per_search,
    }


def _fmt_pct(share: float | None) -> str:
    return "n/a" if share is None else f"{share * 100:.1f}%"


def format_markdown(report: Mapping[str, Any]) -> str:
    overall = report["overall"]
    lines = [
        "# Search visit-details baseline (top 5 results)",
        "",
        f"- **Observed (UTC):** {report['observed_at_utc']}",
        f"- **Public API:** `{report['api_url']}`",
        f"- **Sample:** `{report['sample_version']}` (SHA-256 `{report['sample_sha256'][:12]}`)",
        f"- **Completed searches:** {overall['completed']} / {overall['sampled']}"
        + (f" ({overall['errors']} errors)" if overall["errors"] else ""),
        f"- **Overall (sourced Sunday time + address in top {report['top_k']}):** "
        f"**{overall['sourced_sunday_top5']}/{overall['completed']} ({_fmt_pct(overall['sourced_sunday_share'])})**",
        f"- **Overall (any sourced service time + address in top {report['top_k']}):** "
        f"{overall['sourced_any_time_top5']}/{overall['completed']} ({_fmt_pct(overall['sourced_any_time_share'])})",
        f"- **Overall diagnostic (any non-blank time + address in top {report['top_k']}):** "
        f"{overall['any_time_and_address_top5']}/{overall['completed']} ({_fmt_pct(overall['any_time_and_address_share'])})",
        "- **Target:** none set (baseline only).",
        "",
        "| Rank | Metro | Completed | Sourced Sunday + address | Share | Any sourced time + address | Any time + address |",
        "|---:|---|---:|---:|---:|---:|---:|",
    ]
    for m in report["by_metro"]:
        lines.append(
            f"| {m['metro_rank']} | {m['metro_name']} | {m['completed']}/{m['sampled']} | "
            f"{m['sourced_sunday_top5']}/{m['completed']} | {_fmt_pct(m['sourced_sunday_share'])} | "
            f"{m['sourced_any_time_top5']}/{m['completed']} ({_fmt_pct(m['sourced_any_time_share'])}) | "
            f"{m['any_time_and_address_top5']}/{m['completed']} ({_fmt_pct(m['any_time_and_address_share'])}) |"
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="Public API base URL")
    parser.add_argument("--sample", type=Path, default=DEFAULT_SAMPLE_PATH, help="Path to sample JSON")
    parser.add_argument("--delay-seconds", type=float, default=DEFAULT_DELAY_SECONDS, help="Pause between requests")
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="Per-request HTTP timeout")
    parser.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help="Retries on 429/5xx/network errors")
    parser.add_argument("--json", action="store_true", help="Print JSON report to stdout instead of Markdown")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write full JSON report")
    args = parser.parse_args(argv)

    sample, sha256 = load_sample(args.sample)
    with requests.Session() as session:
        report = evaluate_sample(
            sample,
            sample_sha256=sha256,
            api_url=args.api_url,
            delay_seconds=args.delay_seconds,
            fetcher=lambda params: fetch_search_page(
                session,
                args.api_url,
                params,
                timeout_seconds=args.timeout_seconds,
                max_retries=args.max_retries,
            ),
        )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n")

    if args.json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
