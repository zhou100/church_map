"""Phase 1 website-discovery sample workflow (#123): sample, check, review, report.

Measures how many no-website churches in the top-20 metros seed (#110) actually
have a findable website, judged by the existing offline website identity checker
(`backend.scrapers_v2.identity` + `backend.scrapers_v2.identity_routing`),
without ever writing to production tables or calling paid search APIs.

Subcommands:

* ``sample`` — Read-only Postgres stratified draw (``REPEATABLE READ READ ONLY``)
  of ``--per-metro`` (default 10) visible no-website churches per priority metro,
  recording each metro's total eligible pool size and the fixed random seed.
  Writes private 0600 JSONL; never modifies the database.

* ``evaluate`` — Reads a private ``sample.jsonl`` (fields: ``church_id, name,
  street, city, state, metro, denomination``, plus optional ``phone``,
  ``native_name``, ``metro_pool_size``) and a private ``candidates.jsonl``
  (fields: ``church_id, queries_run, candidate_urls, agent_note, minutes_spent,
  cost_estimate``, plus optional pre-archived ``pages``). Politely fetches
  public candidate HTML (SSRF-checked on every redirect hop, RFC 9309
  robots.txt, never fetches Facebook/Instagram, 2 s per-host delay), archives
  raw bytes under a private 0700 directory, evaluates every candidate through
  ``check_identity_pages`` + ``classify_identity``, and writes/updates private
  0600 JSONL records. Supports ``--offline`` for pre-archived HTML tests.
  Requires a full directory corpus (``--directory-refs``, from ``sample
  --directory-refs-output``) or an explicit ``--allow-partial-corpus``, which
  marks every result and the report "partial corpus: match% is an upper bound".
  The subject itself (website = candidate URL) is always in the corpus, as in
  phase 2. Each result records corpus size + sha256 and, per candidate, the
  archived page paths (default ``~/churchmap_private/123/archive``) and hashes.

* ``evaluate --rejudge results.jsonl`` — Re-judges every church from the stored
  candidate URLs and archived pages against a (full) corpus; no search, no fetch.
  Writes a new results file; keeps queries, notes, timing, cost and reviews.

* ``select-review`` — Deterministically selects at least ``--count`` (default 50)
  ``match`` records (stratified across metros where available) for manual
  precision review.

* ``report`` — Produces an aggregate-only Markdown report (no church names,
  addresses, phones, IDs or URLs) with pool-size-weighted confirmed / ambiguous
  / none percentages, Cochran 95% CIs, Wilson 95% CI on manual-review precision,
  time and cost per church, per-metro and per-denomination breakdowns, and a
  go / no-go recommendation against issue #123 thresholds (>=25% confirmed,
  >=95% precision).

Privacy: stdout only prints aggregate counts JSON; errors never echo church
names, addresses, phones or URLs. Private JSONL/HTML outputs use mode 0600.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import random
import re
import socket
import statistics
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from backend.db.repository import VISIBLE
from backend.demand_priority import (
    Metro,
    city_key_sql,
    load_metros,
    normalize_city,
    normalize_state,
    priority_json,
    state_key_sql,
)
from backend.scrapers_v2.fetch import (
    HTTP_TIMEOUT_S,
    MAX_PAGE_BYTES,
    PER_DOMAIN_DELAY_S,
    USER_AGENT,
    candidate_links,
    normalize_url,
)
from backend.scrapers_v2.html_text import page_text
from backend.scrapers_v2.identity import (
    VERSION as IDENTITY_VERSION,
    IdentityResult,
    check_identity_pages,
)
from backend.scrapers_v2.identity_routing import (
    CROSS_STATE_OR_COUNTRY_MISMATCH,
    MATCH,
    MIXED_OR_SELF_CONTRADICTORY,
    MULTI_CHURCH_COLLISION,
    NO_COMPARABLE,
    NON_CONGREGATION_SITE,
    TWO_CHANNEL_CONTRADICTION,
    UNARCHIVED_OR_INVALID,
    CorpusIndex,
    RoutingDecision,
    build_corpus_index,
    classify_identity,
    missing_archive_decision,
)
from muse_handoff.validate_returns import DIRECTORY_HOSTS

DEFAULT_PER_METRO = 10
DEFAULT_SEED = 123
DEFAULT_REVIEW_COUNT = 50
DEFAULT_TARGET_SAMPLE_SIZE = 200
DEFAULT_MAX_SUBPAGES = 2
DEFAULT_ARCHIVE_DIR = Path.home() / "churchmap_private" / "123" / "archive"
MAX_REDIRECTS = 5
HOST_CONCURRENCY = 4
ROBOTS_TIMEOUT_S = 10.0

GO_MIN_CONFIRMED_RATE = 0.25
GO_MIN_PRECISION = 0.95
GO_MIN_REVIEWED_MATCHES = 50

NEVER_FETCH_HOSTS = ("facebook.com", "fb.com", "instagram.com", "fbcdn.net")
SUBPAGE_PRIORITY = ("contact", "services", "about")

VALID_REVIEW_VERDICTS = ("true_positive", "false_positive", "uncertain")
VALID_ERROR_TYPES = (
    "wrong_campus",
    "wrong_church",
    "stale_site",
    "directory_or_aggregator",
    "unsupported_claim",
    "other",
)

_JS_SHELL_MARKERS = (
    'id="root"',
    "id='root'",
    'id="app"',
    "id='app'",
    'id="__next"',
    'id="__nuxt"',
    "data-reactroot",
    "enable javascript",
    "javascript is required",
    "please enable javascript",
    "window.__initial_state__",
    "wix-warmup-data",
)
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.I)

# Priority order when choosing a single church-level verdict across multiple
# non-matching candidates: surface concrete conflicts over C6/C7/C1.
_NON_MATCH_PRIORITY = {
    "C2:two_channel_contradiction": 1,
    "C4b:matches_other_subject": 2,
    "C3:cross_state_or_country_mismatch": 3,
    "C4a:shared_site_small_cluster": 4,
    "C5b:multi_campus_ambiguous": 5,
    "C5c:name_mismatch_contact_match": 6,
    "C5a:single_channel_mismatch": 7,
    "C6:no_comparable": 8,
    "C7:unarchived_or_invalid": 9,
    "C1:non_congregation_site": 10,
}


class SafeError(Exception):
    """An error whose message carries no church name, address, phone, URL or secret."""


# ---------------------------------------------------------------------------
# Helpers: privacy-safe IO, normalization, URL safety
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _redact_dsn(dsn: str) -> str:
    return re.sub(r"(://[^:/@]+:)[^@]*@", r"\1***@", dsn)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_bytes(path: Path, data: bytes, *, overwrite: bool = False) -> None:
    _ensure_private_dir(path.parent)
    if overwrite:
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_")
        tmp_path = Path(tmp_name)
        try:
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_path, path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)


def _write_private_jsonl(path: Path, rows: Sequence[Mapping[str, Any]], *, overwrite: bool = False) -> None:
    lines = "".join(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    _write_private_bytes(path, lines.encode("utf-8"), overwrite=overwrite)


def _write_text_atomic(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_")
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise SafeError("JSONL row must be an object")
        rows.append(parsed)
    return rows


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _church_id_key(value: Any) -> str:
    text = _clean_str(value)
    if not text:
        raise SafeError("row missing church_id")
    return text


def _church_id_value(value: Any) -> int | str:
    text = _church_id_key(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if text.isdigit():
        return int(text)
    return text


def _host_of(url: str) -> str:
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    return host.removeprefix("www.") if "." in host else ""


def is_never_fetch_host(host: str) -> bool:
    clean = host.lower().rstrip(".")
    return any(clean == bad or clean.endswith("." + bad) for bad in NEVER_FETCH_HOSTS)


def is_pre_c1_url(url: str) -> bool:
    """True when URL matches identity_routing's URL-level C1 auto-reject rules."""
    host = _host_of(url)
    if not host:
        return False
    if host == "facebook.com" or host.endswith(".facebook.com"):
        return True
    if re.search(r"\.(?:gov|mil)$", host):
        return True
    return any(host == d or host.endswith("." + d) for d in DIRECTORY_HOSTS)


def is_public_host(host: str) -> bool:
    """True iff every DNS result for host is a globally routable IP address."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not addr.is_global:
            return False
    return True


def is_js_rendered_suspected(raw_html: bytes) -> bool:
    """Heuristic flag for thin JS/SPA shells that plain HTTP fetch cannot render."""
    if not raw_html:
        return False
    visible = " ".join(page_text(raw_html).split())
    if len(visible) >= 80:
        return False
    lower = raw_html[:65536].decode("utf-8", errors="ignore").lower()
    if any(marker in lower for marker in _JS_SHELL_MARKERS):
        return True
    return len(visible) < 25 and bool(_SCRIPT_TAG_RE.search(lower))


# ---------------------------------------------------------------------------
# Metro lookup & Read-only Postgres stratified sampler
# ---------------------------------------------------------------------------


def _metro_lookup(metros: Sequence[Metro]) -> tuple[dict[str, Metro], dict[int, Metro]]:
    by_key: dict[str, Metro] = {}
    by_rank: dict[int, Metro] = {}
    for metro in metros:
        by_key[metro.slug.casefold()] = metro
        by_key[metro.name.casefold()] = metro
        by_rank[metro.rank] = metro
    return by_key, by_rank


def canonical_metro_slug(value: Any, metros: Sequence[Metro]) -> str:
    raw = _clean_str(value)
    if not raw:
        return "(unknown)"
    by_key, _ = _metro_lookup(metros)
    matched = by_key.get(raw.casefold())
    return matched.slug if matched is not None else raw


_ELIGIBLE_NO_WEBSITE_SQL = f"""
    WITH demand_metro AS (
        SELECT (m->>'state')     AS state,
               (m->>'city')      AS city_key,
               (m->>'rank')::int AS metro_rank
          FROM jsonb_array_elements(%s::jsonb) AS m
    )
    SELECT c.church_id,
           c.name,
           c.address,
           c.city,
           c.state,
           c.denomination,
           c.phone,
           d.metro_rank
      FROM churches c
      JOIN demand_metro d
        ON {state_key_sql("c.state")} = d.state
       AND {city_key_sql("c.city")} = d.city_key
     WHERE {VISIBLE}
       AND (c.website IS NULL OR BTRIM(c.website) = '')
       AND c.source IS DISTINCT FROM 'muse'  -- published Muse congregations: the candidate owns their facts
     ORDER BY d.metro_rank ASC, c.church_id ASC
"""

_DIRECTORY_REFS_SQL = f"""
    SELECT church_id, name, city, state, address, website, phone
      FROM churches c
     WHERE {VISIBLE}
     ORDER BY church_id ASC
"""


def stratified_sample(
    rows: Iterable[Mapping[str, Any]],
    metros: Sequence[Metro],
    *,
    per_metro: int = DEFAULT_PER_METRO,
    seed: int = DEFAULT_SEED,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically draw up to ``per_metro`` rows per metro with pool sizes."""
    if per_metro < 1:
        raise SafeError("per_metro must be >= 1")
    _, by_rank = _metro_lookup(metros)
    by_slug = {m.slug: m for m in metros}

    buckets: dict[str, list[dict[str, Any]]] = {m.slug: [] for m in metros}
    seen_ids: set[str] = set()
    for row in rows:
        cid_key = _church_id_key(row.get("church_id"))
        if cid_key in seen_ids:
            continue
        seen_ids.add(cid_key)
        rank = row.get("metro_rank")
        metro_obj: Metro | None = None
        if isinstance(rank, int) and rank in by_rank:
            metro_obj = by_rank[rank]
        else:
            slug = canonical_metro_slug(row.get("metro"), metros)
            metro_obj = by_slug.get(slug)
        if metro_obj is None:
            continue
        street = _clean_str(
            row.get("street")
            if row.get("street") is not None
            else row.get("address")
            if row.get("address") is not None
            else row.get("street_address")
        )
        buckets[metro_obj.slug].append(
            {
                "church_id": _church_id_value(row.get("church_id")),
                "name": _clean_str(row.get("name")),
                "street": street or None,
                "city": _clean_str(row.get("city")),
                "state": normalize_state(row.get("state")),
                "metro": metro_obj.slug,
                "denomination": _clean_str(row.get("denomination")) or None,
                "phone": _clean_str(row.get("phone")) or None,
            }
        )

    rng = random.Random(seed)
    sampled: list[dict[str, Any]] = []
    pools_summary: list[dict[str, Any]] = []

    for metro in sorted(metros, key=lambda m: m.rank):
        pool = sorted(buckets[metro.slug], key=lambda item: (str(item["church_id"]).zfill(20),))
        pool_size = len(pool)
        take = min(per_metro, pool_size)
        chosen = rng.sample(pool, take) if take else []
        chosen.sort(key=lambda item: (str(item["church_id"]).zfill(20),))
        for item in chosen:
            sampled.append(
                {
                    **item,
                    "metro_pool_size": pool_size,
                    "sample_seed": seed,
                }
            )
        pools_summary.append(
            {
                "rank": metro.rank,
                "slug": metro.slug,
                "name": metro.name,
                "pool_size": pool_size,
                "sampled": len(chosen),
            }
        )

    return sampled, pools_summary


async def _fetch_eligible_from_db(
    dsn: str,
    metros: Sequence[Metro],
    *,
    include_directory_refs: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, str]:
    from psycopg import AsyncConnection

    con = await AsyncConnection.connect(dsn, prepare_threshold=None)
    try:
        await con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur = await con.execute("SELECT NOW()")
        now_dt = (await cur.fetchone())[0]
        cur = await con.execute(_ELIGIBLE_NO_WEBSITE_SQL, (priority_json(metros),))
        eligible = [
            {
                "church_id": int(church_id),
                "name": name,
                "street": address,
                "city": city,
                "state": state,
                "denomination": denomination,
                "phone": phone,
                "metro_rank": int(metro_rank),
            }
            for church_id, name, address, city, state, denomination, phone, metro_rank in await cur.fetchall()
        ]
        directory_refs: list[dict[str, Any]] | None = None
        if include_directory_refs:
            cur = await con.execute(_DIRECTORY_REFS_SQL)
            directory_refs = [
                {
                    "church_id": str(church_id),
                    "name": name or "",
                    "city": city or "",
                    "state": state or "",
                    "street_address": address or "",
                    "website": website or "",
                    "phone": phone or "",
                }
                for church_id, name, city, state, address, website, phone in await cur.fetchall()
            ]
    finally:
        await con.rollback()
        await con.close()
    sampled_at = now_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return eligible, directory_refs, sampled_at


# ---------------------------------------------------------------------------
# Sample, candidate, and corpus loaders
# ---------------------------------------------------------------------------


def load_sample_jsonl(path: Path, metros: Sequence[Metro] | None = None) -> list[dict[str, Any]]:
    """Load private sample.jsonl (church_id, name, street, city, state, metro, denomination)."""
    loaded_metros = metros if metros is not None else load_metros()
    raw_rows = _read_jsonl(path)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw_rows:
        cid_key = _church_id_key(row.get("church_id"))
        if cid_key in seen:
            raise SafeError("duplicate church_id in sample")
        seen.add(cid_key)
        street = (
            row.get("street")
            if "street" in row
            else row.get("address")
            if "address" in row
            else row.get("street_address")
        )
        pool_raw = row.get("metro_pool_size", row.get("metro_total"))
        pool_size = int(pool_raw) if pool_raw is not None and str(pool_raw).strip() != "" else None
        if pool_size is not None and pool_size < 0:
            raise SafeError("metro_pool_size must be non-negative")
        out.append(
            {
                "church_id": _church_id_value(row.get("church_id")),
                "name": _clean_str(row.get("name")),
                "street": _clean_str(street) or None,
                "city": _clean_str(row.get("city")),
                "state": normalize_state(row.get("state")),
                "metro": canonical_metro_slug(row.get("metro"), loaded_metros),
                "denomination": _clean_str(row.get("denomination")) or None,
                "phone": _clean_str(row.get("phone")) or None,
                "native_name": _clean_str(row.get("native_name")) or None,
                "metro_pool_size": pool_size,
                "sample_seed": row.get("sample_seed"),
            }
        )
    return out


PARTIAL_CORPUS_MARKER = "partial corpus: match% is an upper bound"
DEFAULT_MIN_CORPUS_SIZE = 1000


class SubjectCorpus:
    """Directory reference corpus that always includes the subject being judged.

    Phase 2 judges a discovered website with the subject itself (subject_type
    ``candidate``, website = candidate URL) inside the corpus, so
    ``site_shared_by`` counts the subject too (C1 at >= SHARED_SITE_LIMIT, C4a
    at 2..9). ``for_subject`` returns exactly what
    ``build_corpus_index(directory refs minus the subject's own row + subject)``
    returns, without rebuilding a ~135k-row index for every candidate.
    """

    def __init__(self, directory_refs: Sequence[Mapping[str, Any]], *, sha256: str | None,
                 min_size: int = DEFAULT_MIN_CORPUS_SIZE) -> None:
        self.refs: list[Mapping[str, Any]] = list(directory_refs)
        self.refs_by_id = {str(ref["subject_id"]): ref for ref in self.refs}
        self.base = build_corpus_index(self.refs)  # raises on duplicate subject ids
        self.sha256 = sha256
        self.size = len(self.refs)
        self.partial = self.size == 0 or self.size < min_size

    @classmethod
    def empty(cls) -> "SubjectCorpus":
        return cls([], sha256=None)

    def meta(self) -> dict[str, Any]:
        return {
            "corpus_directory_refs": self.size,
            "corpus_sha256": self.sha256,
            "corpus_partial": self.partial,
            "corpus_note": PARTIAL_CORPUS_MARKER if self.partial else None,
        }

    def for_subject(self, subject_ref: Mapping[str, Any]) -> CorpusIndex:
        subject = {**subject_ref, "subject_type": "candidate"}
        sid = str(subject["subject_id"])
        own = self.refs_by_id.get(sid)
        if own is not None and _host_of(_clean_str(own.get("website"))):
            # The subject's own directory row carries a website; host_org_keys
            # cannot be decremented exactly, so rebuild (rare: the sample is
            # no-website churches).
            return build_corpus_index(
                [ref for ref in self.refs if str(ref["subject_id"]) != sid] + [subject])
        base = self.base
        site = dict(base.site_shared_by)
        addresses = dict(base.address_subjects)
        phones = dict(base.phone_subjects)
        states = dict(base.subject_states)
        hosts = dict(base.subject_hosts)
        orgs = dict(base.host_org_keys)
        if own is not None:
            removed = build_corpus_index([own])
            for mapping, keys in ((addresses, removed.address_subjects), (phones, removed.phone_subjects)):
                for key in keys:
                    left = mapping.get(key, frozenset()) - {sid}
                    if left:
                        mapping[key] = left
                    else:
                        mapping.pop(key, None)
            states.pop(sid, None)
        added = build_corpus_index([subject])
        for host, count in added.site_shared_by.items():
            site[host] = site.get(host, 0) + count
        for mapping, keys in ((addresses, added.address_subjects), (phones, added.phone_subjects)):
            for key, ids in keys.items():
                mapping[key] = mapping.get(key, frozenset()) | ids
        states.update(added.subject_states)
        hosts.update(added.subject_hosts)
        for host, values in added.host_org_keys.items():
            orgs[host] = orgs.get(host, frozenset()) | values
        return CorpusIndex(
            site_shared_by=site,
            address_subjects=addresses,
            phone_subjects=phones,
            subject_states=states,
            subject_hosts=hosts,
            subject_count=base.subject_count - (1 if own is not None else 0) + 1,
            host_org_keys=orgs,
        )


def load_directory_corpus(path: Path, *, min_size: int = DEFAULT_MIN_CORPUS_SIZE) -> SubjectCorpus:
    """Load a private directory reference CSV (for C1 shared site, C4a/C4b)."""
    refs = load_directory_refs(path)
    return SubjectCorpus(refs, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), min_size=min_size)


def load_directory_refs(path: Path) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            subject = _clean_str(row.get("subject_id") or row.get("church_id"))
            if not subject:
                continue
            street = _clean_str(
                row.get("street_address") or row.get("street") or row.get("address") or row.get("streetAddress")
            )
            refs.append(
                {
                    "subject_id": subject,
                    "subject_type": "church",
                    "name": _clean_str(row.get("name")),
                    "website": _clean_str(row.get("website") or row.get("official_url")),
                    "phone": _clean_str(row.get("phone")),
                    "address": {
                        "streetAddress": street,
                        "addressLocality": _clean_str(row.get("city") or row.get("addressLocality")),
                        "addressRegion": _clean_str(row.get("state") or row.get("addressRegion")),
                    },
                }
            )
    return refs


def load_metro_pools(path: Path, metros: Sequence[Metro] | None = None) -> dict[str, int]:
    """Load metro pool sizes from JSON (either {metro: int} or {metros: [{slug, pool_size}]})."""
    loaded_metros = metros if metros is not None else load_metros()
    payload = json.loads(path.read_text(encoding="utf-8"))
    pools: dict[str, int] = {}
    if isinstance(payload, dict) and isinstance(payload.get("metros"), list):
        items = payload["metros"]
        for item in items:
            if not isinstance(item, dict):
                continue
            slug = canonical_metro_slug(item.get("slug") or item.get("name"), loaded_metros)
            pools[slug] = int(item["pool_size"])
        return pools
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            slug = canonical_metro_slug(item.get("slug") or item.get("name"), loaded_metros)
            pools[slug] = int(item["pool_size"])
        return pools
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                pools[canonical_metro_slug(key, loaded_metros)] = int(value)
        return pools
    raise SafeError("unrecognized metro_pools JSON format")


# ---------------------------------------------------------------------------
# Polite public-URL fetcher (SSRF-safe on redirects, RFC 9309 robots, 2s/host)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchedPage:
    requested_url: str
    source_url: str
    fetched_at: str
    http_status: int
    raw_html: bytes | None
    error: str | None
    content_type: str = ""


class PoliteFetcher:
    """Public-URL HTTP fetcher following ChurchMapBot politeness & SSRF rules."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        per_host_delay_s: float = PER_DOMAIN_DELAY_S,
        timeout_s: float = HTTP_TIMEOUT_S,
        max_bytes: int = MAX_PAGE_BYTES,
        public_check: Callable[[str], bool] = is_public_host,
    ) -> None:
        self.client = client
        self.per_host_delay_s = per_host_delay_s
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self.public_check = public_check
        self.robots: dict[str, RobotFileParser] = {}
        self.host_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.last_hit: dict[str, float] = {}
        self.sem = asyncio.Semaphore(HOST_CONCURRENCY)

    async def _polite_fetch_response(
        self, url: str, *, timeout: float, max_bytes: int
    ) -> tuple[int, Mapping[str, str], bytes | None, bool, str | None]:
        """Politely GET one hop with a strict streaming byte cap."""
        host = (urlparse(url).hostname or "").lower()
        async with self.host_locks[host]:
            if self.per_host_delay_s > 0:
                wait = self.per_host_delay_s - (time.monotonic() - self.last_hit.get(host, 0.0))
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                async with self.client.stream("GET", url, timeout=timeout, follow_redirects=False) as resp:
                    headers = dict(resp.headers)
                    is_redirect = resp.is_redirect
                    status = resp.status_code
                    if is_redirect:
                        return status, headers, None, True, None
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            return status, headers, None, False, "page_too_large"
                        chunks.append(chunk)
                    return status, headers, b"".join(chunks), False, None
            finally:
                self.last_hit[host] = time.monotonic()

    async def _is_public(self, host: str) -> bool:
        return await asyncio.to_thread(self.public_check, host)

    async def _robots(self, url: str) -> RobotFileParser:
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        if base not in self.robots:
            self.robots[base] = await self._load_robots(base + "/robots.txt")
        return self.robots[base]

    async def _load_robots(self, robots_url: str) -> RobotFileParser:
        """RFC 9309: follow redirects safely; 4xx allows; 5xx/error/unsafe disallows."""
        rp = RobotFileParser()
        hop = robots_url
        for _ in range(MAX_REDIRECTS + 1):
            ph = urlparse(hop)
            if (
                ph.scheme not in ("http", "https")
                or not ph.hostname
                or ph.username
                or ph.password
                or not await self._is_public(ph.hostname)
            ):
                rp.disallow_all = True
                return rp
            try:
                status, headers, raw, is_redirect, err = await self._polite_fetch_response(
                    hop, timeout=ROBOTS_TIMEOUT_S, max_bytes=512_000
                )
            except httpx.HTTPError:
                rp.disallow_all = True
                return rp
            if is_redirect and headers.get("location"):
                hop = urljoin(hop, headers["location"])
                continue
            if err is not None:
                rp.disallow_all = True
                return rp
            if status == 200:
                body = (raw or b"").decode("utf-8", errors="replace")
                if "\x00" in body:
                    rp.disallow_all = True
                else:
                    rp.parse(body.splitlines())
            elif 400 <= status < 500:
                rp.parse([])
            else:
                rp.disallow_all = True
            return rp
        rp.disallow_all = True
        return rp

    async def fetch(self, url: str) -> FetchedPage:
        """Fetch one URL politely, checking public IP & robots on every redirect hop."""
        fetched_at = _utc_now_iso()
        normalized = normalize_url(url)
        if not normalized:
            return FetchedPage(url, url, fetched_at, 0, None, "invalid_url")
        async with self.sem:
            hop = normalized
            for _ in range(MAX_REDIRECTS + 1):
                parsed = urlparse(hop)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
                    return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, "unsafe_url")
                if is_never_fetch_host(parsed.hostname):
                    return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, "never_fetch_host")
                if not await self._is_public(parsed.hostname):
                    return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, "non_public_host")
                if not (await self._robots(hop)).can_fetch(USER_AGENT, hop):
                    return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, "robots_blocked")
                try:
                    status, headers, raw, is_redirect, err = await self._polite_fetch_response(
                        hop, timeout=self.timeout_s, max_bytes=self.max_bytes
                    )
                except httpx.TimeoutException:
                    return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, "timeout")
                except httpx.HTTPError as exc:
                    return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, f"http_error:{type(exc).__name__}")
                if is_redirect and headers.get("location"):
                    hop = urljoin(hop, headers["location"])
                    continue
                if err is not None:
                    return FetchedPage(
                        normalized,
                        hop,
                        _utc_now_iso(),
                        status,
                        None,
                        err,
                        headers.get("content-type", ""),
                    )
                if status != 200:
                    return FetchedPage(
                        normalized,
                        hop,
                        _utc_now_iso(),
                        status,
                        None,
                        f"http_{status}",
                        headers.get("content-type", ""),
                    )
                return FetchedPage(
                    normalized,
                    hop,
                    _utc_now_iso(),
                    status,
                    raw,
                    None,
                    headers.get("content-type", ""),
                )
            return FetchedPage(normalized, hop, _utc_now_iso(), 0, None, "too_many_redirects")


# ---------------------------------------------------------------------------
# Offline identity evaluation adapter (delegates strictly to identity + routing)
# ---------------------------------------------------------------------------


def build_reference(sample_row: Mapping[str, Any], candidate_url: str) -> dict[str, Any]:
    """Build the identity checker's reference dict for one (church, candidate_url)."""
    return {
        "subject_id": _church_id_key(sample_row.get("church_id")),
        "name": _clean_str(sample_row.get("name")),
        "website": candidate_url,
        "phone": _clean_str(sample_row.get("phone")),
        "native_name": _clean_str(sample_row.get("native_name")),
        "address": {
            "streetAddress": _clean_str(sample_row.get("street")),
            "addressLocality": _clean_str(sample_row.get("city")),
            "addressRegion": normalize_state(sample_row.get("state")),
        },
    }


def routing_verdict_label(decision: RoutingDecision) -> str:
    """Map one RoutingDecision onto the canonical issue #123 checker_verdict label."""
    if decision.verdict == "match" and decision.conflict_class == MATCH and decision.disposition == "auto_accept":
        return "match"
    cc = decision.conflict_class
    if cc == NON_CONGREGATION_SITE:
        return "C1:non_congregation_site"
    if cc == TWO_CHANNEL_CONTRADICTION:
        return "C2:two_channel_contradiction"
    if cc == CROSS_STATE_OR_COUNTRY_MISMATCH:
        return "C3:cross_state_or_country_mismatch"
    if cc == MULTI_CHURCH_COLLISION:
        if decision.collision_kind == "matches_other_subject" or decision.reason == "matches_other_subject":
            return "C4b:matches_other_subject"
        return "C4a:shared_site_small_cluster"
    if cc == MIXED_OR_SELF_CONTRADICTORY:
        if decision.reason == "single_channel_mismatch":
            return "C5a:single_channel_mismatch"
        if decision.reason == "name_mismatch_contact_match":
            return "C5c:name_mismatch_contact_match"
        return "C5b:multi_campus_ambiguous"
    if cc == NO_COMPARABLE:
        return "C6:no_comparable"
    if cc == UNARCHIVED_OR_INVALID:
        return "C7:unarchived_or_invalid"
    return f"other:{cc}"


def verdict_bucket(checker_verdict: str) -> str:
    """Classify a church-level checker_verdict into confirmed / ambiguous / none."""
    if checker_verdict == "match":
        return "confirmed"
    if checker_verdict in ("no candidate", "C1:non_congregation_site"):
        return "none"
    return "ambiguous"


def evaluate_candidate_pages(
    sample_row: Mapping[str, Any],
    candidate_url: str,
    pages: Sequence[Mapping[str, Any]],
    *,
    corpus: SubjectCorpus | None = None,
    fetch_error: str | None = None,
) -> dict[str, Any]:
    """Evaluate one candidate URL with archived page bytes through the offline checker.

    The subject (website = candidate URL) is always part of the corpus, merged
    with the directory refs; ``corpus=None`` means an empty (partial) corpus.
    """
    subject_id = _church_id_key(sample_row.get("church_id"))
    reference = build_reference(sample_row, candidate_url)
    corpus_index = (corpus or SubjectCorpus.empty()).for_subject(reference)

    # C1 hosts (Facebook, directories, .gov/.mil) are classified without needing HTML.
    if is_pre_c1_url(candidate_url):
        dummy = IdentityResult(
            verdict="no_comparable",
            address_matches=None,
            phone_matches=None,
            reason="pre_fetch_c1_host",
            raw_sha256="",
            reference_sha256="",
            source_url=candidate_url,
            fetched_at=_utc_now_iso(),
        )
        decision = classify_identity(subject_id, "church", dummy, reference, corpus_index)
        return {
            "url": candidate_url,
            "final_url": candidate_url,
            "verdict_label": routing_verdict_label(decision),
            "verdict": decision.verdict,
            "conflict_class": decision.conflict_class,
            "disposition": decision.disposition,
            "reason": decision.reason,
            "address_matches": decision.address_matches,
            "phone_matches": decision.phone_matches,
            "name_bound": decision.name_bound,
            "evidence_source": decision.evidence_source,
            "raw_sha256": decision.raw_sha256,
            "fetched_at": decision.fetched_at,
            "page_count": 0,
            "js_rendered_suspected": False,
            "fetch_error": None,
        }

    if not pages:
        decision = missing_archive_decision(subject_id, "church", reason=fetch_error or "missing_archive")
        return {
            "url": candidate_url,
            "final_url": candidate_url,
            "verdict_label": routing_verdict_label(decision),
            "verdict": decision.verdict,
            "conflict_class": decision.conflict_class,
            "disposition": decision.disposition,
            "reason": decision.reason,
            "address_matches": decision.address_matches,
            "phone_matches": decision.phone_matches,
            "name_bound": decision.name_bound,
            "evidence_source": decision.evidence_source,
            "raw_sha256": "",
            "fetched_at": "",
            "page_count": 0,
            "js_rendered_suspected": False,
            "fetch_error": fetch_error or "missing_archive",
        }

    identity_result = check_identity_pages(list(pages), reference)
    decision = classify_identity(subject_id, "church", identity_result, reference, corpus_index)
    js_suspected = any(is_js_rendered_suspected(bytes(page["raw_html"])) for page in pages)
    return {
        "url": candidate_url,
        "final_url": identity_result.source_url or candidate_url,
        "verdict_label": routing_verdict_label(decision),
        "verdict": decision.verdict,
        "conflict_class": decision.conflict_class,
        "disposition": decision.disposition,
        "reason": decision.reason,
        "address_matches": decision.address_matches,
        "phone_matches": decision.phone_matches,
        "name_bound": decision.name_bound,
        "evidence_source": decision.evidence_source,
        "raw_sha256": decision.raw_sha256,
        "fetched_at": decision.fetched_at,
        "page_count": len(pages),
        "js_rendered_suspected": js_suspected,
        "fetch_error": fetch_error,
    }


def resolve_candidate_evaluations(evaluations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Deterministically combine per-candidate verdicts into one church-level verdict."""
    if not evaluations:
        return {
            "checker_verdict": "no candidate",
            "selected_url": None,
            "conflict_class": None,
            "disposition": None,
            "reason": "no_candidate_urls",
            "js_rendered_suspected": False,
        }

    matches = [ev for ev in evaluations if ev.get("verdict_label") == "match"]
    if matches:
        hosts = {_host_of(str(ev.get("final_url") or ev.get("url") or "")) for ev in matches}
        hosts.discard("")
        if len(hosts) <= 1:
            chosen = matches[0]
            return {
                "checker_verdict": "match",
                "selected_url": chosen.get("final_url") or chosen.get("url"),
                "conflict_class": chosen.get("conflict_class"),
                "disposition": chosen.get("disposition"),
                "reason": chosen.get("reason"),
                "js_rendered_suspected": any(bool(ev.get("js_rendered_suspected")) for ev in evaluations),
            }
        return {
            "checker_verdict": "C5b:multiple_matching_hosts",
            "selected_url": None,
            "conflict_class": MIXED_OR_SELF_CONTRADICTORY,
            "disposition": "muse_review",
            "reason": "multiple_matching_candidate_hosts",
            "js_rendered_suspected": any(bool(ev.get("js_rendered_suspected")) for ev in evaluations),
        }

    best = min(
        evaluations,
        key=lambda ev: _NON_MATCH_PRIORITY.get(str(ev.get("verdict_label") or ""), 99),
    )
    return {
        "checker_verdict": str(best.get("verdict_label") or "C6:no_comparable"),
        "selected_url": None,
        "conflict_class": best.get("conflict_class"),
        "disposition": best.get("disposition"),
        "reason": best.get("reason"),
        "js_rendered_suspected": any(bool(ev.get("js_rendered_suspected")) for ev in evaluations),
    }


def _save_archive_page(archive_dir: Path, church_id: str, index: int, raw: bytes) -> Path:
    digest = hashlib.sha256(raw).hexdigest()[:12]
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", church_id)
    target = archive_dir / safe_id / f"{index:02d}_{digest}.html"
    if not target.exists():
        _write_private_bytes(target, raw, overwrite=True)
    return target


def _page_record(page: Mapping[str, Any], archive_path: str | None) -> dict[str, Any]:
    """What a later --rejudge needs to rebuild one checked page without fetching."""
    record = {
        "archive_path": archive_path,
        "sha256": hashlib.sha256(bytes(page["raw_html"])).hexdigest(),
        "source_url": page["source_url"],
        "fetched_at": page["fetched_at"],
    }
    if page.get("requested_url"):
        record["requested_url"] = page["requested_url"]
    return record


def _annotate(evaluation: dict[str, Any], judged_url: str, page_records: list[dict[str, Any]]) -> dict[str, Any]:
    evaluation["judged_url"] = judged_url
    evaluation["pages"] = page_records
    return evaluation


async def _fetch_candidate_with_subpages(
    fetcher: PoliteFetcher,
    sample_row: Mapping[str, Any],
    candidate_url: str,
    *,
    archive_dir: Path | None,
    church_id: str,
    start_index: int,
    max_subpages: int,
    corpus: SubjectCorpus | None,
) -> tuple[dict[str, Any], int]:
    """Fetch homepage (+ up to max_subpages contact/services/about pages if needed)."""
    if is_pre_c1_url(candidate_url):
        ev = evaluate_candidate_pages(sample_row, candidate_url, [], corpus=corpus)
        return _annotate(ev, candidate_url, []), start_index

    home = await fetcher.fetch(candidate_url)
    if home.error is not None or home.raw_html is None:
        if home.error == "never_fetch_host" and is_pre_c1_url(home.source_url):
            ev = _annotate(evaluate_candidate_pages(sample_row, home.source_url, [], corpus=corpus),
                           home.source_url, [])
            ev["url"] = candidate_url
            ev["final_url"] = home.source_url
            return ev, start_index
        ev = evaluate_candidate_pages(sample_row, candidate_url, [], corpus=corpus, fetch_error=home.error)
        return _annotate(ev, candidate_url, []), start_index

    idx = start_index
    pages: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    def keep(fetched: FetchedPage) -> None:
        nonlocal idx
        assert fetched.raw_html is not None
        page = {
            "raw_html": fetched.raw_html,
            "source_url": fetched.source_url,
            "requested_url": fetched.requested_url,
            "fetched_at": fetched.fetched_at,
        }
        rel = None
        if archive_dir is not None:
            target = _save_archive_page(archive_dir, church_id, idx, fetched.raw_html)
            rel = target.relative_to(archive_dir).as_posix()
        idx += 1
        pages.append(page)
        records.append(_page_record(page, rel))

    keep(home)
    evaluation = evaluate_candidate_pages(sample_row, candidate_url, pages, corpus=corpus)

    # If homepage already matched or is a hard conflict/C1, don't spend extra requests.
    if (
        max_subpages > 0
        and evaluation["verdict_label"] not in ("match", "C1:non_congregation_site", "C2:two_channel_contradiction")
    ):
        html_text = home.raw_html.decode("utf-8", errors="replace")
        links = candidate_links(html_text, home.source_url)
        extra_urls: list[str] = []
        for kind in SUBPAGE_PRIORITY:
            link = links.get(kind)
            if link and link != home.source_url and link not in extra_urls:
                extra_urls.append(link)
            if len(extra_urls) >= max_subpages:
                break
        for sub_url in extra_urls:
            sub = await fetcher.fetch(sub_url)
            if sub.error is None and sub.raw_html is not None:
                keep(sub)
        if len(pages) > 1:
            evaluation = evaluate_candidate_pages(sample_row, candidate_url, pages, corpus=corpus)

    return _annotate(evaluation, candidate_url, records), idx


def _load_prearchived_pages(
    base_dir: Path, raw_pages: Any
) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Group pre-archived local HTML pages by candidate_url for --offline evaluation.

    Each entry is (checker page, rejudge page record with the resolved path).
    """
    grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    if not isinstance(raw_pages, list):
        return grouped
    for page in raw_pages:
        if not isinstance(page, dict):
            raise SafeError("invalid pre-archived page entry")
        html_path = page.get("html_path")
        source_url = page.get("source_url")
        fetched_at = page.get("fetched_at") or _utc_now_iso()
        if not isinstance(html_path, str) or not isinstance(source_url, str):
            raise SafeError("pre-archived page missing html_path or source_url")
        candidate_key = _clean_str(page.get("candidate_url") or page.get("requested_url") or source_url)
        path = Path(html_path)
        if not path.is_absolute():
            path = base_dir / path
        entry: dict[str, Any] = {
            "raw_html": path.read_bytes(),
            "source_url": source_url,
            "fetched_at": str(fetched_at),
        }
        if isinstance(page.get("requested_url"), str) and page["requested_url"]:
            entry["requested_url"] = page["requested_url"]
        grouped[candidate_key].append((entry, _page_record(entry, str(path.resolve()))))
    return grouped


def _dedupe_urls(urls: Any) -> list[str]:
    if not isinstance(urls, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in urls:
        cleaned = _clean_str(item)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def _apply_resolution(record: dict[str, Any], evaluations: list[dict[str, Any]],
                      corpus: SubjectCorpus) -> dict[str, Any]:
    resolved = resolve_candidate_evaluations(evaluations)
    record.update(
        {
            "checker_verdict": resolved["checker_verdict"],
            "selected_url": resolved["selected_url"],
            "conflict_class": resolved["conflict_class"],
            "disposition": resolved["disposition"],
            "reason": resolved["reason"],
            "js_rendered_suspected": resolved["js_rendered_suspected"],
            "checker_version": IDENTITY_VERSION,
            "candidate_evaluations": evaluations,
            **corpus.meta(),
        }
    )
    return record


def _ordered(sample_rows: Sequence[Mapping[str, Any]], merged: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Sample order first, then any extra keys deterministically."""
    ordered: list[dict[str, Any]] = []
    seen_out: set[str] = set()
    for row in sample_rows:
        cid_key = _church_id_key(row["church_id"])
        if cid_key in merged:
            ordered.append(merged[cid_key])
            seen_out.add(cid_key)
    for cid_key in sorted(merged):
        if cid_key not in seen_out:
            ordered.append(merged[cid_key])
    return ordered


async def evaluate_candidates_batch(
    sample_rows: Sequence[Mapping[str, Any]],
    candidate_rows: Sequence[Mapping[str, Any]],
    *,
    corpus: SubjectCorpus | None = None,
    existing_results: Mapping[str, Mapping[str, Any]] | None = None,
    archive_dir: Path | None = None,
    offline: bool = False,
    candidates_base_dir: Path | None = None,
    max_subpages: int = DEFAULT_MAX_SUBPAGES,
    force: bool = False,
    fetcher: PoliteFetcher | None = None,
) -> list[dict[str, Any]]:
    """Evaluate a batch of candidate entries and merge with any existing results.

    ``corpus`` is required: a full directory corpus, or ``SubjectCorpus.empty()``
    when the owner explicitly accepted a partial corpus (every record is then
    marked with PARTIAL_CORPUS_MARKER).
    """
    if corpus is None:
        raise SafeError("a directory reference corpus is required (or an explicit partial corpus)")
    sample_by_id = {_church_id_key(row["church_id"]): row for row in sample_rows}
    merged: dict[str, dict[str, Any]] = {
        _church_id_key(cid): dict(row) for cid, row in (existing_results or {}).items()
    }

    owns_client = fetcher is None and not offline
    client: httpx.AsyncClient | None = None
    active_fetcher = fetcher
    if owns_client:
        client = httpx.AsyncClient(headers={"User-Agent": USER_AGENT})
        active_fetcher = PoliteFetcher(client)

    try:
        for cand in candidate_rows:
            cid_key = _church_id_key(cand.get("church_id"))
            if cid_key not in sample_by_id:
                raise SafeError("candidate church_id not present in sample")
            if cid_key in merged and not force:
                continue
            sample_row = sample_by_id[cid_key]
            queries_run = [str(q) for q in (cand.get("queries_run") or []) if str(q).strip()]
            candidate_urls = _dedupe_urls(cand.get("candidate_urls"))
            agent_note = _clean_str(cand.get("agent_note"))
            minutes_raw = cand.get("minutes_spent")
            minutes_spent = float(minutes_raw) if minutes_raw is not None and str(minutes_raw).strip() != "" else None
            cost_raw = cand.get("cost_estimate", 0.0)
            cost_estimate = float(cost_raw) if cost_raw is not None and str(cost_raw).strip() != "" else 0.0

            evaluations: list[dict[str, Any]] = []
            if candidate_urls:
                if offline:
                    pre = _load_prearchived_pages(candidates_base_dir or Path("."), cand.get("pages"))
                    for url in candidate_urls:
                        entries = pre.get(url) or pre.get(normalize_url(url) or url) or []
                        pages = [page for page, _ in entries]
                        ev = evaluate_candidate_pages(
                            sample_row,
                            url,
                            pages,
                            corpus=corpus,
                            fetch_error=None if pages else "missing_offline_archive",
                        )
                        evaluations.append(_annotate(ev, url, [rec for _, rec in entries]))
                else:
                    assert active_fetcher is not None
                    page_idx = 0
                    for url in candidate_urls:
                        ev, page_idx = await _fetch_candidate_with_subpages(
                            active_fetcher,
                            sample_row,
                            url,
                            archive_dir=archive_dir,
                            church_id=cid_key,
                            start_index=page_idx,
                            max_subpages=max_subpages,
                            corpus=corpus,
                        )
                        evaluations.append(ev)

            prior_review = merged.get(cid_key, {}).get("manual_review")
            record: dict[str, Any] = {
                "church_id": sample_row["church_id"],
                "metro": sample_row["metro"],
                "denomination": sample_row.get("denomination"),
                "metro_pool_size": sample_row.get("metro_pool_size"),
                "queries_run": queries_run,
                "candidate_urls": candidate_urls,
                "agent_note": agent_note,
                "minutes_spent": minutes_spent,
                "cost_estimate": cost_estimate,
                "evaluated_at": _utc_now_iso(),
            }
            _apply_resolution(record, evaluations, corpus)
            if prior_review is not None:
                record["manual_review"] = prior_review
            merged[cid_key] = record
    finally:
        if client is not None:
            await client.aclose()

    return _ordered(sample_rows, merged)


def _rejudge_pages(ev: Mapping[str, Any], archive_dir: Path | None) -> tuple[list[dict[str, Any]], str | None]:
    """(checker pages, error) rebuilt from one stored candidate evaluation; never fetches."""
    records = ev.get("pages")
    if records is None:
        # Written before page records existed: cannot re-judge archived pages.
        return [], ("rejudge_pages_not_recorded" if int(ev.get("page_count") or 0) > 0
                    else ev.get("fetch_error"))
    if not records:
        return [], ev.get("fetch_error")
    pages: list[dict[str, Any]] = []
    for rec in records:
        rel = rec.get("archive_path")
        if not rel:
            return [], "rejudge_page_not_archived"
        path = Path(rel)
        if not path.is_absolute():
            if archive_dir is None:
                return [], "rejudge_missing_archive"
            path = archive_dir / path
        try:
            raw = path.read_bytes()
        except OSError:
            return [], "rejudge_missing_archive"
        if hashlib.sha256(raw).hexdigest() != rec.get("sha256"):
            return [], "rejudge_archive_hash_mismatch"
        page = {"raw_html": raw, "source_url": rec["source_url"], "fetched_at": rec["fetched_at"]}
        if rec.get("requested_url"):
            page["requested_url"] = rec["requested_url"]
        pages.append(page)
    return pages, None


def rejudge_results(
    results: Sequence[Mapping[str, Any]],
    sample_rows: Sequence[Mapping[str, Any]],
    *,
    corpus: SubjectCorpus,
    archive_dir: Path | None,
) -> list[dict[str, Any]]:
    """Re-run the identity checker on stored candidates and archived pages, no search or fetch.

    Keeps the agent's queries, notes, timing, cost and any manual review; replaces
    every verdict and the corpus provenance. A page that is missing or whose bytes
    no longer match the recorded sha256 makes that candidate C7.
    """
    sample_by_id = {_church_id_key(row["church_id"]): row for row in sample_rows}
    merged: dict[str, dict[str, Any]] = {}
    for prior in results:
        cid_key = _church_id_key(prior.get("church_id"))
        if cid_key not in sample_by_id:
            raise SafeError("result church_id not present in sample")
        if cid_key in merged:
            raise SafeError("duplicate church_id in results")
        sample_row = sample_by_id[cid_key]
        evaluations: list[dict[str, Any]] = []
        for old in prior.get("candidate_evaluations") or []:
            url = str(old.get("url") or "")
            judged = str(old.get("judged_url") or url)
            pages, error = _rejudge_pages(old, archive_dir)
            ev = evaluate_candidate_pages(sample_row, judged, pages, corpus=corpus,
                                          fetch_error=None if pages else error)
            ev["url"] = url
            if not pages and judged != url:
                ev["final_url"] = judged
            evaluations.append(_annotate(ev, judged, list(old.get("pages") or [])))
        record = dict(prior)
        record["previous_checker_verdict"] = prior.get("checker_verdict")
        record["previous_corpus_sha256"] = prior.get("corpus_sha256")
        record["rejudged_at"] = _utc_now_iso()
        merged[cid_key] = _apply_resolution(record, evaluations, corpus)
    return _ordered(sample_rows, merged)


# ---------------------------------------------------------------------------
# Manual review selection (>=50 matches, stratified across metros)
# ---------------------------------------------------------------------------


def select_review_subset(
    results: Sequence[Mapping[str, Any]],
    *,
    count: int = DEFAULT_REVIEW_COUNT,
    seed: int = DEFAULT_SEED,
) -> list[dict[str, Any]]:
    """Deterministically select up to ``count`` match records, balanced by metro."""
    if count < 1:
        raise SafeError("count must be >= 1")
    matches = [dict(row) for row in results if row.get("checker_verdict") == "match"]
    if len(matches) <= count:
        return sorted(matches, key=lambda r: (str(r.get("metro") or ""), str(r["church_id"]).zfill(20)))

    by_metro: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in matches:
        by_metro[str(row.get("metro") or "(unknown)")].append(row)

    rng = random.Random(seed)
    for metro_key in sorted(by_metro):
        by_metro[metro_key].sort(key=lambda r: str(r["church_id"]).zfill(20))
        rng.shuffle(by_metro[metro_key])

    # Round-robin across metros so every metro with matches is represented.
    selected: list[dict[str, Any]] = []
    metro_keys = sorted(by_metro)
    while len(selected) < count:
        progressed = False
        for metro_key in metro_keys:
            if by_metro[metro_key] and len(selected) < count:
                selected.append(by_metro[metro_key].pop(0))
                progressed = True
        if not progressed:
            break

    selected.sort(key=lambda r: (str(r.get("metro") or ""), str(r["church_id"]).zfill(20)))
    return selected


# ---------------------------------------------------------------------------
# Pool-size-weighted statistics & aggregate-only Markdown report
# ---------------------------------------------------------------------------


def _wilson_ci(successes: int, total: int, z: float = 1.959963984540054) -> tuple[float, float] | None:
    if total <= 0:
        return None
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)
    return max(0.0, center - half), min(1.0, center + half)


def _stratified_proportion(
    strata: Sequence[tuple[int, int, int]],
    z: float = 1.959963984540054,
) -> dict[str, Any]:
    """Cochran stratified proportion & FPC 95% CI from (pool_size, n_sampled, k_hits)."""
    valid = [(pool, n, k) for pool, n, k in strata if pool > 0 and n > 0]
    total_pool = sum(pool for pool, _, _ in valid)
    if not valid or total_pool <= 0:
        return {"rate": None, "se": None, "ci_low": None, "ci_high": None, "variance_partial": True}

    rate = 0.0
    var = 0.0
    variance_partial = False
    for pool, n, k in valid:
        w = pool / total_pool
        p_h = k / n
        rate += w * p_h
        if n >= 2:
            fpc = max(0.0, 1.0 - (n / pool)) if pool >= n else 0.0
            s2 = (n / (n - 1)) * p_h * (1.0 - p_h)
            var += (w * w) * fpc * (s2 / n)
        else:
            variance_partial = True

    se = math.sqrt(max(0.0, var))
    ci_low = max(0.0, rate - z * se)
    ci_high = min(1.0, rate + z * se)
    return {
        "rate": rate,
        "se": se,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "variance_partial": variance_partial,
    }


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _normalize_review(raw: Mapping[str, Any]) -> dict[str, Any]:
    verdict = _clean_str(raw.get("verdict")).lower()
    if verdict not in VALID_REVIEW_VERDICTS:
        raise SafeError("invalid manual review verdict")
    error_type = _clean_str(raw.get("error_type")).lower() or None
    if error_type is not None and error_type not in VALID_ERROR_TYPES:
        raise SafeError("invalid manual review error_type")
    return {
        "verdict": verdict,
        "error_type": error_type,
        "reviewer": _clean_str(raw.get("reviewer")) or "reviewer",
        "reviewed_at": _clean_str(raw.get("reviewed_at")) or None,
    }


def compute_report_summary(
    results: Sequence[Mapping[str, Any]],
    *,
    sample_rows: Sequence[Mapping[str, Any]] | None = None,
    metro_pools: Mapping[str, int] | None = None,
    reviews: Sequence[Mapping[str, Any]] | None = None,
    metros: Sequence[Metro] | None = None,
    target_sample_size: int = DEFAULT_TARGET_SAMPLE_SIZE,
    sample_seed: int | str | None = None,
    min_confirmed_rate: float = GO_MIN_CONFIRMED_RATE,
    min_precision: float = GO_MIN_PRECISION,
    min_reviewed_matches: int = GO_MIN_REVIEWED_MATCHES,
) -> dict[str, Any]:
    """Compute all aggregate statistics for Phase 1 report (contains zero PII/URLs)."""
    loaded_metros = metros if metros is not None else load_metros()
    metro_by_slug = {m.slug: m for m in loaded_metros}
    sample_by_id = {_church_id_key(r["church_id"]): r for r in (sample_rows or ())}

    # Collect pool sizes from explicit mapping, sample rows, and result rows.
    pools: dict[str, int] = {}
    for row in (*list(sample_rows or ()), *list(results)):
        slug = canonical_metro_slug(row.get("metro"), loaded_metros)
        raw_pool = row.get("metro_pool_size", row.get("metro_total"))
        if raw_pool is not None and str(raw_pool).strip() != "":
            val = int(raw_pool)
            if val > 0:
                pools[slug] = val
    for key, val in (metro_pools or {}).items():
        slug = canonical_metro_slug(key, loaded_metros)
        if int(val) > 0:
            pools[slug] = int(val)

    review_by_id: dict[str, dict[str, Any]] = {}
    for row in results:
        if isinstance(row.get("manual_review"), Mapping):
            review_by_id[_church_id_key(row["church_id"])] = _normalize_review(row["manual_review"])
    for rev in reviews or ():
        cid = _church_id_key(rev.get("church_id"))
        review_by_id[cid] = _normalize_review(rev)

    # Enrich evaluated records with sample metadata (never exposing names/URLs/IDs in output).
    seen_ids: set[str] = set()
    enriched: list[dict[str, Any]] = []
    inferred_seed = sample_seed
    checker_versions: set[str] = set()
    evaluated_times: list[str] = []
    corpora: set[tuple[str, int]] = set()
    partial_rows = 0
    unrecorded_corpus_rows = 0

    for row in results:
        cid_key = _church_id_key(row.get("church_id"))
        if cid_key in seen_ids:
            raise SafeError("duplicate church_id in results")
        seen_ids.add(cid_key)
        sample_row = sample_by_id.get(cid_key, {})
        metro = canonical_metro_slug(row.get("metro") or sample_row.get("metro"), loaded_metros)
        denom = _clean_str(row.get("denomination") or sample_row.get("denomination")) or "(unknown)"
        verdict = _clean_str(row.get("checker_verdict")) or "no candidate"
        bucket = verdict_bucket(verdict)
        if inferred_seed is None:
            inferred_seed = row.get("sample_seed") if row.get("sample_seed") is not None else sample_row.get("sample_seed")
        if row.get("checker_version"):
            checker_versions.add(str(row["checker_version"]))
        if row.get("evaluated_at"):
            evaluated_times.append(str(row["evaluated_at"]))
        if "corpus_partial" not in row:
            unrecorded_corpus_rows += 1
        else:
            if row.get("corpus_partial"):
                partial_rows += 1
            corpora.add((str(row.get("corpus_sha256") or "none"), int(row.get("corpus_directory_refs") or 0)))

        js_note = "js" in _clean_str(row.get("agent_note")).lower() and any(
            tok in _clean_str(row.get("agent_note")).lower() for tok in ("js-only", "js only", "spa", "javascript")
        )
        enriched.append(
            {
                "cid_key": cid_key,
                "metro": metro,
                "denomination": denom,
                "checker_verdict": verdict,
                "bucket": bucket,
                "minutes_spent": float(row["minutes_spent"]) if row.get("minutes_spent") is not None else None,
                "cost_estimate": float(row["cost_estimate"]) if row.get("cost_estimate") is not None else 0.0,
                "js_rendered_suspected": bool(row.get("js_rendered_suspected")) or js_note,
                "manual_review": review_by_id.get(cid_key),
            }
        )

    evaluated_n = len(enriched)
    expected_n = len(sample_by_id) if sample_by_id else target_sample_size

    # Group by metro
    metro_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in enriched:
        metro_groups[item["metro"]].append(item)

    evaluated_metros = set(metro_groups.keys())
    all_known_metros = list(metro_by_slug.keys())
    for extra in sorted(evaluated_metros - set(all_known_metros)):
        all_known_metros.append(extra)

    weighted_available = bool(evaluated_metros) and all(pools.get(m, 0) > 0 for m in evaluated_metros)
    total_known_pool = sum(pools.get(m, 0) for m in all_known_metros if pools.get(m, 0) > 0)
    covered_pool = sum(pools.get(m, 0) for m in evaluated_metros if pools.get(m, 0) > 0)

    # Unweighted counts
    bucket_counts = Counter(item["bucket"] for item in enriched)
    verdict_counts = Counter(item["checker_verdict"] for item in enriched)
    js_suspected_count = sum(1 for item in enriched if item["js_rendered_suspected"])

    # Stratified weighted proportions for confirmed / ambiguous / none
    weighted_buckets: dict[str, dict[str, Any]] = {}
    if weighted_available:
        for bucket_name in ("confirmed", "ambiguous", "none"):
            strata = [
                (
                    pools[m],
                    len(metro_groups[m]),
                    sum(1 for item in metro_groups[m] if item["bucket"] == bucket_name),
                )
                for m in sorted(evaluated_metros)
            ]
            weighted_buckets[bucket_name] = _stratified_proportion(strata)
    else:
        for bucket_name in ("confirmed", "ambiguous", "none"):
            weighted_buckets[bucket_name] = {
                "rate": None,
                "se": None,
                "ci_low": None,
                "ci_high": None,
                "variance_partial": True,
            }

    # Observation weights w_i = N_h / n_h (used for verdict & denomination weighted shares)
    obs_weight: dict[str, float] = {}
    if weighted_available:
        for m in evaluated_metros:
            obs_weight[m] = pools[m] / len(metro_groups[m])

    # Per-verdict breakdown
    verdict_rows: list[dict[str, Any]] = []
    for label, count in sorted(verdict_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        w_rate = None
        if weighted_available and covered_pool > 0:
            w_hits = sum(obs_weight[item["metro"]] for item in enriched if item["checker_verdict"] == label)
            w_rate = w_hits / covered_pool
        verdict_rows.append(
            {
                "verdict": label,
                "bucket": verdict_bucket(label),
                "count": count,
                "unweighted_rate": count / evaluated_n if evaluated_n else 0.0,
                "weighted_rate": w_rate,
            }
        )

    # Per-metro breakdown (ordered by metro_demand rank, then extra metros)
    metro_rows: list[dict[str, Any]] = []
    for slug in all_known_metros:
        items = metro_groups.get(slug, [])
        pool_size = pools.get(slug)
        if not items and not pool_size and slug not in metro_by_slug:
            continue
        meta = metro_by_slug.get(slug)
        n = len(items)
        c_cnt = sum(1 for item in items if item["bucket"] == "confirmed")
        a_cnt = sum(1 for item in items if item["bucket"] == "ambiguous")
        no_cnt = sum(1 for item in items if item["bucket"] == "none")
        metro_rows.append(
            {
                "rank": meta.rank if meta else None,
                "slug": slug,
                "name": meta.name if meta else slug,
                "pool_size": pool_size,
                "pool_weight": (pool_size / covered_pool) if (pool_size and covered_pool and n > 0) else None,
                "evaluated": n,
                "confirmed": c_cnt,
                "ambiguous": a_cnt,
                "none": no_cnt,
                "confirmed_rate": (c_cnt / n) if n else None,
                "ambiguous_rate": (a_cnt / n) if n else None,
                "none_rate": (no_cnt / n) if n else None,
            }
        )

    # Per-denomination breakdown (unweighted + domain ratio weighted estimate)
    denom_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in enriched:
        denom_groups[item["denomination"]].append(item)
    denomination_rows: list[dict[str, Any]] = []
    for denom, items in sorted(denom_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        n = len(items)
        c_cnt = sum(1 for item in items if item["bucket"] == "confirmed")
        a_cnt = sum(1 for item in items if item["bucket"] == "ambiguous")
        no_cnt = sum(1 for item in items if item["bucket"] == "none")
        w_confirmed = None
        if weighted_available:
            w_total = sum(obs_weight[item["metro"]] for item in items)
            if w_total > 0:
                w_confirmed = sum(obs_weight[item["metro"]] for item in items if item["bucket"] == "confirmed") / w_total
        denomination_rows.append(
            {
                "denomination": denom,
                "evaluated": n,
                "confirmed": c_cnt,
                "ambiguous": a_cnt,
                "none": no_cnt,
                "confirmed_rate": c_cnt / n,
                "weighted_confirmed_rate": w_confirmed,
            }
        )

    # Manual review precision on `match` records
    match_items = [item for item in enriched if item["checker_verdict"] == "match"]
    reviewed_matches = [item for item in match_items if item["manual_review"] is not None]
    tp = sum(1 for item in reviewed_matches if item["manual_review"]["verdict"] == "true_positive")
    fp = sum(1 for item in reviewed_matches if item["manual_review"]["verdict"] == "false_positive")
    uncertain = sum(1 for item in reviewed_matches if item["manual_review"]["verdict"] == "uncertain")
    reviewed_n = len(reviewed_matches)
    strict_precision = (tp / reviewed_n) if reviewed_n else None
    resolved_n = tp + fp
    resolved_precision = (tp / resolved_n) if resolved_n else None
    precision_ci = _wilson_ci(tp, reviewed_n)
    fp_error_types = Counter(
        item["manual_review"].get("error_type") or "unspecified"
        for item in reviewed_matches
        if item["manual_review"]["verdict"] == "false_positive"
    )

    # Timing and cost
    minutes_vals = [item["minutes_spent"] for item in enriched if item["minutes_spent"] is not None]
    cost_vals = [item["cost_estimate"] for item in enriched]
    timing = {
        "logged_count": len(minutes_vals),
        "total_minutes": sum(minutes_vals) if minutes_vals else 0.0,
        "mean_minutes": statistics.mean(minutes_vals) if minutes_vals else None,
        "median_minutes": statistics.median(minutes_vals) if minutes_vals else None,
        "p90_minutes": _percentile(minutes_vals, 0.90),
    }
    cost = {
        "total_usd": sum(cost_vals),
        "mean_usd": (sum(cost_vals) / evaluated_n) if evaluated_n else None,
    }

    # Primary confirmed rate (weighted if available, else unweighted)
    unweighted_confirmed = (bucket_counts["confirmed"] / evaluated_n) if evaluated_n else None
    primary_confirmed = weighted_buckets["confirmed"]["rate"] if weighted_available else unweighted_confirmed
    adjusted_confirmed = (
        primary_confirmed * strict_precision
        if (primary_confirmed is not None and strict_precision is not None)
        else None
    )

    # Go / No-Go recommendation against issue #123 thresholds
    # Issue #123 asks for at least 50 hand-reviewed `match` records; fewer
    # matches than that cannot support GO, whatever their precision.
    required_reviews = min_reviewed_matches
    corpus_partial = partial_rows > 0 or unrecorded_corpus_rows > 0
    decision_reasons: list[str] = []
    if evaluated_n == 0:
        recommendation = "INCOMPLETE"
        decision_reasons.append("No churches evaluated yet.")
    elif evaluated_n < expected_n:
        recommendation = "INCOMPLETE"
        decision_reasons.append(f"Partial progress: {evaluated_n}/{expected_n} churches evaluated.")
        if primary_confirmed is not None:
            decision_reasons.append(
                f"Provisional confirmed rate {primary_confirmed:.1%} vs {min_confirmed_rate:.0%} threshold."
            )
        if strict_precision is not None:
            decision_reasons.append(
                f"Provisional precision {strict_precision:.1%} ({tp}/{reviewed_n}) vs {min_precision:.0%} threshold."
            )
    elif primary_confirmed is not None and primary_confirmed < min_confirmed_rate:
        recommendation = "NO-GO"
        decision_reasons.append(
            f"Confirmed site rate {primary_confirmed:.1%} is below the {min_confirmed_rate:.0%} Phase 2 threshold; recommend fallback."
        )
        if reviewed_n < required_reviews:
            decision_reasons.append(
                f"Note: only {reviewed_n}/{required_reviews} matches reviewed, but confirmed rate already fails threshold even at 100% precision."
            )
    elif len(match_items) < required_reviews:
        recommendation = "INSUFFICIENT-REVIEWS"
        decision_reasons.append(
            f"Insufficient reviews: only {len(match_items)} `match` records exist, so at most "
            f"{len(match_items)} can be reviewed; issue #123 requires >= {required_reviews} reviewed matches."
        )
    elif reviewed_n < required_reviews:
        recommendation = "INCOMPLETE"
        decision_reasons.append(
            f"Manual review incomplete: {reviewed_n}/{required_reviews} match verdicts reviewed (target >= {min_reviewed_matches})."
        )
    elif strict_precision is None or strict_precision < min_precision:
        recommendation = "NO-GO"
        decision_reasons.append(
            f"Manual-review precision {strict_precision or 0.0:.1%} ({tp}/{reviewed_n}) is below the {min_precision:.0%} threshold."
        )
    elif corpus_partial:
        recommendation = "INCOMPLETE"
        decision_reasons.append(
            f"Thresholds pass, but on a {PARTIAL_CORPUS_MARKER} (or an unrecorded corpus); "
            "re-judge against the full directory corpus (`evaluate --rejudge`) before GO."
        )
    else:
        recommendation = "GO"
        decision_reasons.append(
            f"Confirmed site rate {primary_confirmed:.1%} >= {min_confirmed_rate:.0%} and precision {strict_precision:.1%} ({tp}/{reviewed_n}) >= {min_precision:.0%}."
        )
        ci_lo = weighted_buckets["confirmed"]["ci_low"]
        if ci_lo is not None and ci_lo < min_confirmed_rate:
            decision_reasons.append(
                f"Caution: 95% CI lower bound for confirmed rate ({ci_lo:.1%}) crosses below {min_confirmed_rate:.0%}."
            )
        if precision_ci is not None and precision_ci[0] < min_precision:
            decision_reasons.append(
                f"Caution: Wilson 95% CI lower bound for precision ({precision_ci[0]:.1%}) crosses below {min_precision:.0%}."
            )

    return {
        "generated_at": _utc_now_iso(),
        "sample_seed": inferred_seed,
        "checker_versions": sorted(checker_versions),
        "evaluated_window": {
            "earliest": min(evaluated_times) if evaluated_times else None,
            "latest": max(evaluated_times) if evaluated_times else None,
        },
        "progress": {
            "evaluated": evaluated_n,
            "expected": expected_n,
            "complete": evaluated_n >= expected_n and expected_n > 0,
            "evaluated_metros": len(evaluated_metros),
            "total_metros": len(loaded_metros),
            "weighted_available": weighted_available,
            "covered_pool": covered_pool,
            "total_known_pool": total_known_pool,
        },
        "corpus": {
            "partial": corpus_partial,
            "partial_rows": partial_rows,
            "unrecorded_rows": unrecorded_corpus_rows,
            "corpora": [{"sha256": sha, "directory_refs": size} for sha, size in sorted(corpora)],
        },
        "thresholds": {
            "min_confirmed_rate": min_confirmed_rate,
            "min_precision": min_precision,
            "min_reviewed_matches": min_reviewed_matches,
        },
        "overall": {
            "unweighted": {
                bucket: {
                    "count": bucket_counts[bucket],
                    "rate": (bucket_counts[bucket] / evaluated_n) if evaluated_n else None,
                }
                for bucket in ("confirmed", "ambiguous", "none")
            },
            "weighted": weighted_buckets,
            "precision_adjusted_confirmed_rate": adjusted_confirmed,
            "js_rendered_suspected_count": js_suspected_count,
        },
        "manual_review": {
            "total_matches": len(match_items),
            "reviewed": reviewed_n,
            "required": required_reviews,
            "true_positive": tp,
            "false_positive": fp,
            "uncertain": uncertain,
            "strict_precision": strict_precision,
            "resolved_precision": resolved_precision,
            "wilson_ci_95": list(precision_ci) if precision_ci is not None else None,
            "false_positive_error_types": dict(sorted(fp_error_types.items())),
        },
        "timing": timing,
        "cost": cost,
        "by_verdict": verdict_rows,
        "by_metro": metro_rows,
        "by_denomination": denomination_rows,
        "recommendation": {
            "decision": recommendation,
            "reasons": decision_reasons,
        },
    }


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{100.0 * value:.1f}%"


def _fmt_ci(lo: float | None, hi: float | None) -> str:
    if lo is None or hi is None:
        return "n/a"
    return f"[{100.0 * lo:.1f}%, {100.0 * hi:.1f}%]"


def _fmt_num(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def render_report_markdown(summary: Mapping[str, Any]) -> str:
    """Render an aggregate-only Markdown report (strictly no church names or URLs)."""
    prog = summary["progress"]
    rec = summary["recommendation"]
    thresh = summary["thresholds"]
    overall = summary["overall"]
    rev = summary["manual_review"]
    timing = summary["timing"]
    cost = summary["cost"]

    lines: list[str] = []
    add = lines.append

    add("# Issue #123 Phase 1: Website Discovery Sample Report")
    add("")
    add("> Aggregate summary only — no church names, addresses, phone numbers, IDs, or URLs.")
    add("")
    corpus = summary.get("corpus") or {}
    if corpus.get("partial"):
        add(
            f"> **WARNING — {PARTIAL_CORPUS_MARKER}.** {corpus.get('partial_rows', 0)} result(s) were judged "
            f"without a full directory corpus and {corpus.get('unrecorded_rows', 0)} have no recorded corpus, "
            "so shared denomination sites (C1) and cross-record collisions (C4) may be missed."
        )
        add("")
    corpora = corpus.get("corpora") or []
    if corpora:
        parts = "; ".join(f"{c['directory_refs']:,} directory refs, sha256 `{c['sha256']}`" for c in corpora)
        add(f"Reference corpus: {parts}" + (" (**mixed corpora across results**)" if len(corpora) > 1 else ""))
    else:
        add("Reference corpus: unrecorded")
    add("")
    add("## Recommendation")
    add("")
    add(f"**Decision: `{rec['decision']}`**")
    add("")
    for reason in rec["reasons"]:
        add(f"- {reason}")
    add("")

    add("## Sampling & Run Provenance")
    add("")
    add(f"- Generated (UTC): `{summary['generated_at']}`")
    add(f"- Sample seed: `{summary['sample_seed'] if summary['sample_seed'] is not None else 'unspecified'}`")
    versions = ", ".join(summary["checker_versions"]) if summary["checker_versions"] else IDENTITY_VERSION
    add(f"- Offline identity checker: `{versions}`")
    add(
        f"- Progress: **{prog['evaluated']} / {prog['expected']}** churches evaluated "
        f"across **{prog['evaluated_metros']} / {prog['total_metros']}** priority metros"
    )
    if prog["weighted_available"]:
        pool_note = f"{prog['covered_pool']:,}"
        if prog["total_known_pool"] and prog["total_known_pool"] != prog["covered_pool"]:
            share = prog["covered_pool"] / prog["total_known_pool"]
            pool_note += f" / {prog['total_known_pool']:,} ({share:.1%} of top-20 eligible pool)"
        add(f"- Eligible no-website pool covered (for weighting): **{pool_note}**")
    else:
        add("- Weighting warning: metro pool sizes missing for one or more evaluated metros; showing unweighted figures only.")
    add(
        f"- Decision thresholds (issue #123): confirmed site rate >= **{_fmt_pct(thresh['min_confirmed_rate'])}**, "
        f"manual-review precision >= **{_fmt_pct(thresh['min_precision'])}** "
        f"(>= {thresh['min_reviewed_matches']} reviewed matches)."
    )
    add("")

    add("## Overall Outcome")
    add("")
    add("| Category | Pool-Weighted % | 95% CI (Stratified FPC) | Unweighted n / N | Unweighted % |")
    add("|---|---:|---:|---:|---:|")
    labels = (
        ("confirmed", "Confirmed website (`match` / C0)"),
        ("ambiguous", "Ambiguous (C2–C7 / multi-host match)"),
        ("none", "No website (`no candidate` + C1 non-congregation)"),
    )
    for key, label in labels:
        u = overall["unweighted"][key]
        w = overall["weighted"][key]
        add(
            f"| {label} | {_fmt_pct(w['rate'])} | {_fmt_ci(w['ci_low'], w['ci_high'])} | "
            f"{u['count']} / {prog['evaluated']} | {_fmt_pct(u['rate'])} |"
        )
    add("")
    if overall["precision_adjusted_confirmed_rate"] is not None:
        add(
            f"- Precision-adjusted confirmed website rate (weighted confirmed × strict precision): "
            f"**{_fmt_pct(overall['precision_adjusted_confirmed_rate'])}**"
        )
    add(
        f"- Suspected JS-only / SPA sites (not rendered by plain HTTP fetch): "
        f"**{overall['js_rendered_suspected_count']}**"
    )
    if any(overall["weighted"][k]["variance_partial"] for k in ("confirmed", "ambiguous", "none")) and prog["weighted_available"]:
        add("- Note: one or more evaluated metros have fewer than 2 sampled churches; FPC variance omits n=1 strata.")
    add("")

    add("## Manual Review Precision (`match` Subset)")
    add("")
    ci_str = _fmt_ci(rev["wilson_ci_95"][0], rev["wilson_ci_95"][1]) if rev["wilson_ci_95"] else "n/a"
    add(f"- Total `match` records: **{rev['total_matches']}**")
    add(f"- Hand-reviewed: **{rev['reviewed']}** (target: {rev['required']})")
    add(
        f"- True positive: **{rev['true_positive']}** | "
        f"False positive: **{rev['false_positive']}** | "
        f"Uncertain: **{rev['uncertain']}**"
    )
    add(f"- Strict precision (`TP / reviewed`): **{_fmt_pct(rev['strict_precision'])}** (Wilson 95% CI: {ci_str})")
    if rev["uncertain"]:
        add(f"- Resolved precision (`TP / (TP + FP)`): **{_fmt_pct(rev['resolved_precision'])}**")
    if rev["false_positive_error_types"]:
        parts = ", ".join(f"`{k}`: {v}" for k, v in rev["false_positive_error_types"].items())
        add(f"- False-positive error classes: {parts}")
    add("")

    add("## Time and Cost")
    add("")
    add(
        f"- Time per church (`minutes_spent`, n={timing['logged_count']}): "
        f"mean **{_fmt_num(timing['mean_minutes'])} min**, "
        f"median **{_fmt_num(timing['median_minutes'])} min**, "
        f"p90 **{_fmt_num(timing['p90_minutes'])} min**, "
        f"total **{_fmt_num(timing['total_minutes'], 1)} min**"
    )
    add(
        f"- Direct API cost (`cost_estimate`): "
        f"mean **${_fmt_num(cost['mean_usd'], 4)}/church**, "
        f"total **${_fmt_num(cost['total_usd'], 4)}**"
    )
    add("")

    add("## Breakdown by Checker Verdict")
    add("")
    add("| Checker Verdict | Bucket | Count | Unweighted % | Pool-Weighted % |")
    add("|---|---|---:|---:|---:|")
    for row in summary["by_verdict"]:
        add(
            f"| `{row['verdict']}` | {row['bucket']} | {row['count']} | "
            f"{_fmt_pct(row['unweighted_rate'])} | {_fmt_pct(row['weighted_rate'])} |"
        )
    add("")

    add("## Breakdown by Metro")
    add("")
    add("| Rank | Metro | Pool Size | Pool Weight | Sampled | Confirmed | Ambiguous | None |")
    add("|---:|---|---:|---:|---:|---:|---:|---:|")
    for row in summary["by_metro"]:
        rank_s = str(row["rank"]) if row["rank"] is not None else "--"
        pool_s = f"{row['pool_size']:,}" if row["pool_size"] is not None else "n/a"
        weight_s = _fmt_pct(row["pool_weight"])
        n = row["evaluated"]
        c_s = f"{row['confirmed']} ({_fmt_pct(row['confirmed_rate'])})" if n else "0"
        a_s = f"{row['ambiguous']} ({_fmt_pct(row['ambiguous_rate'])})" if n else "0"
        no_s = f"{row['none']} ({_fmt_pct(row['none_rate'])})" if n else "0"
        add(f"| {rank_s} | {row['name']} | {pool_s} | {weight_s} | {n} | {c_s} | {a_s} | {no_s} |")
    add("")

    add("## Breakdown by Denomination")
    add("")
    add("| Denomination | Sampled | Confirmed | Ambiguous | None | Unweighted Confirmed % | Pool-Weighted Confirmed % |")
    add("|---|---:|---:|---:|---:|---:|---:|")
    for row in summary["by_denomination"]:
        add(
            f"| {row['denomination']} | {row['evaluated']} | {row['confirmed']} | "
            f"{row['ambiguous']} | {row['none']} | "
            f"{_fmt_pct(row['confirmed_rate'])} | {_fmt_pct(row['weighted_confirmed_rate'])} |"
        )
    add("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def _cmd_sample(args: argparse.Namespace) -> int:
    dsn = args.database_url or os.environ.get("DATABASE_URL")
    if not dsn:
        raise SafeError("DATABASE_URL is required for read-only sampling")
    if args.output.exists() and not args.overwrite:
        raise SafeError("refusing to overwrite existing sample output")
    if args.metro_pools_output and args.metro_pools_output.exists() and not args.overwrite:
        raise SafeError("refusing to overwrite existing metro pools output")
    if args.directory_refs_output and args.directory_refs_output.exists() and not args.overwrite:
        raise SafeError("refusing to overwrite existing directory refs output")

    metros = load_metros()
    eligible, directory_refs, sampled_at = asyncio.run(
        _fetch_eligible_from_db(
            dsn,
            metros,
            include_directory_refs=args.directory_refs_output is not None,
        )
    )
    sampled, pools_summary = stratified_sample(
        eligible,
        metros,
        per_metro=args.per_metro,
        seed=args.seed,
    )
    _write_private_jsonl(args.output, sampled, overwrite=args.overwrite)

    pools_payload = {
        "sampled_at": sampled_at,
        "source": _redact_dsn(dsn),
        "seed": args.seed,
        "per_metro": args.per_metro,
        "total_eligible": len(eligible),
        "total_sampled": len(sampled),
        "metros": pools_summary,
    }
    if args.metro_pools_output is not None:
        _write_private_bytes(
            args.metro_pools_output,
            (json.dumps(pools_payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            overwrite=args.overwrite,
        )
    if args.directory_refs_output is not None and directory_refs is not None:
        import io

        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=["church_id", "name", "city", "state", "street_address", "website", "phone"],
        )
        writer.writeheader()
        writer.writerows(directory_refs)
        _write_private_bytes(args.directory_refs_output, buf.getvalue().encode("utf-8"), overwrite=args.overwrite)

    print(
        json.dumps(
            {
                "sampled_at": sampled_at,
                "seed": args.seed,
                "per_metro": args.per_metro,
                "total_eligible": len(eligible),
                "total_sampled": len(sampled),
                "metros_with_rows": sum(1 for m in pools_summary if m["sampled"] > 0),
                "directory_refs_exported": len(directory_refs) if directory_refs is not None else 0,
            },
            sort_keys=True,
        )
    )
    return 0


def _load_run_corpus(args: argparse.Namespace) -> SubjectCorpus:
    """Full directory corpus, or an explicitly accepted partial one; refuse otherwise."""
    corpus = (load_directory_corpus(args.directory_refs, min_size=args.min_corpus_size)
              if args.directory_refs is not None else SubjectCorpus.empty())
    if corpus.partial and not args.allow_partial_corpus:
        raise SafeError(
            "a full directory reference corpus is required: pass --directory-refs with at least "
            f"--min-corpus-size references (currently {corpus.size}); --allow-partial-corpus marks "
            f"every result '{PARTIAL_CORPUS_MARKER}'"
        )
    return corpus


def _cmd_evaluate(args: argparse.Namespace) -> int:
    metros = load_metros()
    sample_rows = load_sample_jsonl(args.sample, metros=metros)
    corpus = _load_run_corpus(args)
    archive_dir = args.archive_dir if args.archive_dir is not None else DEFAULT_ARCHIVE_DIR

    if args.rejudge is not None:
        if args.output.exists() or args.output.resolve() == args.rejudge.resolve():
            raise SafeError("refusing to overwrite: --rejudge needs a new --output path")
        records = rejudge_results(_read_jsonl(args.rejudge), sample_rows, corpus=corpus, archive_dir=archive_dir)
    else:
        if args.candidates is None:
            raise SafeError("--candidates is required unless --rejudge is given")
        candidate_rows = _read_jsonl(args.candidates)

        existing: dict[str, dict[str, Any]] = {}
        if args.output.exists():
            for row in _read_jsonl(args.output):
                existing[_church_id_key(row["church_id"])] = row
        if existing and not args.force:
            stale = [row for row in existing.values()
                     if row.get("corpus_sha256", "missing") != corpus.sha256
                     or row.get("corpus_partial") != corpus.partial]
            if stale:
                raise SafeError(
                    "existing results were judged with a different or unrecorded corpus; "
                    "use a new --output, --force, or --rejudge"
                )

        if not args.offline:
            _ensure_private_dir(archive_dir)

        records = asyncio.run(
            evaluate_candidates_batch(
                sample_rows,
                candidate_rows,
                existing_results=existing,
                archive_dir=None if args.offline else archive_dir,
                corpus=corpus,
                offline=args.offline,
                candidates_base_dir=args.candidates.parent,
                max_subpages=args.max_subpages,
                force=args.force,
            )
        )
    _write_private_jsonl(args.output, records, overwrite=True)

    counts = Counter(row["checker_verdict"] for row in records)
    buckets = Counter(verdict_bucket(row["checker_verdict"]) for row in records)
    print(
        json.dumps(
            {
                "evaluated": len(records),
                "corpus_directory_refs": corpus.size,
                "corpus_partial": corpus.partial,
                "rejudged": args.rejudge is not None,
                "buckets": {k: buckets.get(k, 0) for k in ("confirmed", "ambiguous", "none")},
                "verdicts": dict(sorted(counts.items())),
                "js_rendered_suspected": sum(1 for r in records if r.get("js_rendered_suspected")),
            },
            sort_keys=True,
        )
    )
    return 0


def _cmd_select_review(args: argparse.Namespace) -> int:
    if args.output.exists() and not args.overwrite:
        raise SafeError("refusing to overwrite existing review queue")
    results = _read_jsonl(args.results)
    selected = select_review_subset(results, count=args.count, seed=args.seed)
    queue = [
        {
            "church_id": row["church_id"],
            "metro": row.get("metro"),
            "denomination": row.get("denomination"),
            "selected_url": row.get("selected_url"),
            "candidate_urls": row.get("candidate_urls") or [],
            "checker_verdict": row.get("checker_verdict"),
            "verdict": "",
            "error_type": None,
            "note": "",
        }
        for row in selected
    ]
    _write_private_jsonl(args.output, queue, overwrite=args.overwrite)
    print(
        json.dumps(
            {
                "total_matches": sum(1 for r in results if r.get("checker_verdict") == "match"),
                "selected_for_review": len(queue),
                "seed": args.seed,
            },
            sort_keys=True,
        )
    )
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    metros = load_metros()
    results = _read_jsonl(args.results)
    sample_rows = load_sample_jsonl(args.sample, metros=metros) if args.sample is not None else None
    pools = load_metro_pools(args.metro_pools, metros=metros) if args.metro_pools is not None else None
    reviews = _read_jsonl(args.reviews) if args.reviews is not None else None

    summary = compute_report_summary(
        results,
        sample_rows=sample_rows,
        metro_pools=pools,
        reviews=reviews,
        metros=metros,
        target_sample_size=args.target_sample_size,
        sample_seed=args.sample_seed,
    )
    markdown = render_report_markdown(summary)
    if args.output is not None:
        _write_text_atomic(args.output, markdown, mode=0o600 if args.private_report else 0o644)

    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(
            json.dumps(
                {
                    "decision": summary["recommendation"]["decision"],
                    "evaluated": summary["progress"]["evaluated"],
                    "expected": summary["progress"]["expected"],
                    "weighted_confirmed_rate": summary["overall"]["weighted"]["confirmed"]["rate"],
                    "unweighted_confirmed_rate": summary["overall"]["unweighted"]["confirmed"]["rate"],
                    "reviewed_matches": summary["manual_review"]["reviewed"],
                    "strict_precision": summary["manual_review"]["strict_precision"],
                },
                sort_keys=True,
            )
        )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_sample = sub.add_parser("sample", help="Read-only Postgres stratified sample of no-website churches")
    p_sample.add_argument("--output", type=Path, required=True, help="Private 0600 sample.jsonl destination")
    p_sample.add_argument("--metro-pools-output", type=Path, default=None, help="Optional metro pool summary JSON")
    p_sample.add_argument("--directory-refs-output", type=Path, default=None, help="Optional private 0600 directory refs CSV")
    p_sample.add_argument("--per-metro", type=int, default=DEFAULT_PER_METRO)
    p_sample.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p_sample.add_argument("--database-url", type=str, default=None)
    p_sample.add_argument("--overwrite", action="store_true")
    p_sample.set_defaults(func=_cmd_sample)

    p_eval = sub.add_parser("evaluate", help="Fetch candidates and run offline website identity checker")
    p_eval.add_argument("--sample", type=Path, required=True, help="Private sample.jsonl")
    p_eval.add_argument("--candidates", type=Path, default=None, help="Private candidates.jsonl (not with --rejudge)")
    p_eval.add_argument("--output", type=Path, required=True, help="Private 0600 results JSONL (resumable)")
    p_eval.add_argument(
        "--archive-dir", type=Path, default=None,
        help=f"Private 0700 dir for archived raw HTML (default {DEFAULT_ARCHIVE_DIR})",
    )
    p_eval.add_argument(
        "--directory-refs", type=Path, default=None,
        help="Full directory refs CSV (sample --directory-refs-output); required unless --allow-partial-corpus",
    )
    p_eval.add_argument("--min-corpus-size", type=int, default=DEFAULT_MIN_CORPUS_SIZE)
    p_eval.add_argument(
        "--allow-partial-corpus", action="store_true",
        help=f"Run without a full corpus; every result and the report say '{PARTIAL_CORPUS_MARKER}'",
    )
    p_eval.add_argument(
        "--rejudge", type=Path, default=None,
        help="Re-judge an earlier results JSONL from its stored candidates and archived pages (no search, no fetch)",
    )
    p_eval.add_argument("--max-subpages", type=int, default=DEFAULT_MAX_SUBPAGES)
    p_eval.add_argument("--offline", action="store_true", help="Evaluate pre-archived local HTML only (no network)")
    p_eval.add_argument("--force", action="store_true", help="Re-evaluate church_ids already present in --output")
    p_eval.set_defaults(func=_cmd_evaluate)

    p_sel = sub.add_parser("select-review", help="Select >=50 match records for manual precision review")
    p_sel.add_argument("--results", type=Path, required=True)
    p_sel.add_argument("--output", type=Path, required=True)
    p_sel.add_argument("--count", type=int, default=DEFAULT_REVIEW_COUNT)
    p_sel.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p_sel.add_argument("--overwrite", action="store_true")
    p_sel.set_defaults(func=_cmd_select_review)

    p_rep = sub.add_parser("report", help="Generate aggregate-only Markdown report (pool-size weighted)")
    p_rep.add_argument("--results", type=Path, required=True)
    p_rep.add_argument("--sample", type=Path, default=None)
    p_rep.add_argument("--metro-pools", type=Path, default=None)
    p_rep.add_argument("--reviews", type=Path, default=None)
    p_rep.add_argument("--output", type=Path, default=None, help="Destination Markdown report path")
    p_rep.add_argument("--target-sample-size", type=int, default=DEFAULT_TARGET_SAMPLE_SIZE)
    p_rep.add_argument("--sample-seed", type=str, default=None)
    p_rep.add_argument("--private-report", action="store_true", help="Write report with mode 0600")
    p_rep.add_argument("--json", action="store_true", help="Print full aggregate JSON summary to stdout")
    p_rep.set_defaults(func=_cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SafeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        print("Website discovery sample command failed; check private inputs and paths.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
