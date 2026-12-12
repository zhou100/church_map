"""Web search for the DeepSeek verifier pilot: ddgs (free) + Tavily (free tier).

Policy (owner decision 2026-12-12: no paid search):
  * ddgs is primary: keyless DuckDuckGo results, several backends tried in order.
  * Tavily is the second backend. The key is read from ``TAVILY_API_KEY`` (env or
    the repo's ``env.local``) and never printed. Only the free tier is used: one
    basic search costs one credit, the count is kept in a per-month ledger, and the
    backend stops at ``TAVILY_MONTHLY_CAP`` credits (default 1000).
  * When ddgs starts rate-limiting (two empty/failed queries in a row), it backs
    off and Tavily is tried first during the cooldown; when Tavily is out, missing,
    or rate-limited, ddgs carries on. ``SEARCH_PREFERENCE=tavily`` forces Tavily
    first, for measurement runs.
  * Every result carries ``backend`` and the module keeps process-wide counters, so
    a run log can report searches per church split by backend.

Result kinds: ``own_site`` / ``directory`` / ``social`` / ``other``. Directories and
social pages are locate-only leads under BRIEF S5/F5; never cite them as a source.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from ddgs import DDGS

ROOT = Path(__file__).resolve().parents[2]
TAVILY_URL = "https://api.tavily.com/search"
DDGS_BACKENDS = ("html", "lite", "bing", "yandex", "duckduckgo", "brave", "google", "yahoo")
CALL_DELAY_S = 0.35
DEFAULT_TAVILY_CAP = 1000

# Serialize searches across worker threads: ddgs throws "No results found" when
# several DuckDuckGo requests land at once.
_LOCK = threading.Lock()
_LEDGER_LOCK = threading.Lock()

# BRIEF S5 locate-only directories + the aggregators seen in Muse's own notes.
DIRECTORY_HOSTS = (
    "churchfinder.com", "oursweb.net", "church.org", "joinmychurch.com",
    "churchdirectoryusa.com", "baptistchurches.com", "lutheranchurches.net",
    "shepherdsstream.org", "holyjot.com", "nearfaith.com", "zipchurch.com",
    "churchsearch.us", "thechurchmap.com", "churchmap.com", "churchesusa.org",
    "chamberofcommerce.com", "mapquest.com", "mapcarta.com", "allbiz.com",
    "allpages.com", "yellowpages.com", "manta.com", "loc8nearme.com",
    "yellowpage.com", "superpages.com", "cylex.us.com", "bizapedia.com",
    "faithstreet.com", "churchbeacon.com", "usachurches.org",
)
SOCIAL_HOSTS = (
    "facebook.com", "fb.com", "fb.me", "instagram.com",
    "youtube.com", "youtu.be", "vimeo.com", "tiktok.com", "x.com", "twitter.com",
)

_STATS = {
    "ddgs_queries": 0, "ddgs_hits": 0, "ddgs_empty": 0, "ddgs_errors": 0,
    "tavily_queries": 0, "tavily_hits": 0, "tavily_errors": 0, "tavily_credits": 0,
    "fallbacks": 0,
}
_DDGS_FAIL_STREAK = 0
_DDGS_COOLDOWN_UNTIL = 0.0
_TAVILY_BLOCKED_UNTIL = 0.0
_TAVILY_DISABLED = False


def host_of(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def classify(url: str) -> str:
    h = host_of(url)
    if not h:
        return "other"
    if any(h == d or h.endswith("." + d) for d in DIRECTORY_HOSTS):
        return "directory"
    if any(h == d or h.endswith("." + d) for d in SOCIAL_HOSTS):
        return "social"
    return "other"


def _clean(url: str) -> str | None:
    url = (url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("/"):
        return None  # DuckDuckGo /go/ redirects are dead (410) and not the page
    if not url.startswith("http"):
        return None
    h = host_of(url)
    if h in ("duckduckgo.com", "www.duckduckgo.com", "bing.com", "www.bing.com"):
        return None
    return url


def _hit(title: str, url: str, snippet: str, backend: str) -> dict:
    return {
        "title": re.sub(r"\s+", " ", title or "").strip()[:120],
        "url": url,
        "snippet": re.sub(r"\s+", " ", snippet or "").strip()[:240],
        "kind": classify(url),
        "backend": backend,
    }


# ---------------------------------------------------------------- Tavily key + ledger

def _env_local() -> dict[str, str]:
    path = ROOT / "env.local"
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def tavily_key() -> str:
    return os.environ.get("TAVILY_API_KEY") or _env_local().get("TAVILY_API_KEY", "")


def _ledger_path() -> Path:
    override = os.environ.get("TAVILY_LEDGER")
    if override:
        return Path(override)
    return Path.home() / ".cache" / "churchmap" / "tavily_credits.json"


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _cap() -> int:
    try:
        return max(0, int(os.environ.get("TAVILY_MONTHLY_CAP", DEFAULT_TAVILY_CAP)))
    except ValueError:
        return DEFAULT_TAVILY_CAP


def _read_ledger() -> dict:
    path = _ledger_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if data.get("month") != _month():
        data = {"month": _month(), "credits": 0}
    return data


def _write_ledger(data: dict) -> None:
    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def _tavily_ready() -> bool:
    global _TAVILY_DISABLED
    if _TAVILY_DISABLED:
        return False
    if not tavily_key():
        return False
    if time.time() < _TAVILY_BLOCKED_UNTIL:
        return False
    with _LEDGER_LOCK:
        return _read_ledger().get("credits", 0) < _cap()


# ---------------------------------------------------------------- backends

def ddgs_search(query: str, max_results: int = 8) -> list[dict]:
    best: list[dict] = []
    for attempt in range(2):
        for backend in DDGS_BACKENDS:
            try:
                raw = DDGS().text(query, max_results=max_results, backend=backend)
            except Exception:
                _STATS["ddgs_errors"] += 1
                time.sleep(0.2)
                continue
            hits, seen = [], set()
            for item in raw or []:
                url = _clean(item.get("href") or item.get("url"))
                if not url or url in seen:
                    continue
                seen.add(url)
                hits.append(_hit(item.get("title", ""), url,
                                 item.get("body") or item.get("snippet") or "", "ddgs"))
            _STATS["ddgs_queries"] += 1
            if len(hits) > len(best):
                best = hits
            if len(hits) >= max(3, max_results // 2):
                _STATS["ddgs_hits"] += 1
                return hits
            time.sleep(0.2)
        time.sleep(0.5)
    if best:
        _STATS["ddgs_hits"] += 1
    return best


def tavily_search(query: str, max_results: int = 8) -> list[dict]:
    global _TAVILY_BLOCKED_UNTIL, _TAVILY_DISABLED
    key = tavily_key()
    if not key:
        raise RuntimeError("TAVILY_API_KEY missing")
    depth = os.environ.get("TAVILY_SEARCH_DEPTH", "basic")
    payload = json.dumps({
        "api_key": key,
        "query": query,
        "max_results": max_results,
        "search_depth": depth,
        "include_answer": False,
        "include_raw_content": False,
        "include_images": False,
    }).encode()
    req = urllib.request.Request(TAVILY_URL, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        _STATS["tavily_errors"] += 1
        if e.code == 429:
            _TAVILY_BLOCKED_UNTIL = time.time() + 3600
        elif e.code in (401, 403):
            _TAVILY_DISABLED = True
        raise
    credits = 2 if depth == "advanced" else 1
    with _LEDGER_LOCK:
        data = _read_ledger()
        data["credits"] = int(data.get("credits", 0)) + credits
        _write_ledger(data)
    _STATS["tavily_queries"] += 1
    _STATS["tavily_credits"] += credits
    hits, seen = [], set()
    for item in body.get("results") or []:
        url = _clean(item.get("url"))
        if not url or url in seen:
            continue
        seen.add(url)
        hits.append(_hit(item.get("title", ""), url, item.get("content") or "", "tavily"))
    if hits:
        _STATS["tavily_hits"] += 1
    return hits


# ---------------------------------------------------------------- public API

def search_with_backend(query: str, max_results: int = 8, prefer: str | None = None) -> tuple[str, list[dict]]:
    """Return ``(backend, hits)``; backend is "ddgs", "tavily" or "" when both failed."""
    global _DDGS_FAIL_STREAK, _DDGS_COOLDOWN_UNTIL
    query = (query or "").strip()
    if not query:
        return "", []
    # Default: use the free Tavily credits while they last, then fall back to
    # ddgs; SEARCH_PREFERENCE=ddgs forces the keyless backend first.
    prefer = prefer or os.environ.get("SEARCH_PREFERENCE") or ("tavily" if _tavily_ready() else "ddgs")
    with _LOCK:
        tavily_ready = _tavily_ready()
        cooling = time.time() < _DDGS_COOLDOWN_UNTIL

        def try_tavily() -> list[dict]:
            if not tavily_ready:
                return []
            try:
                return tavily_search(query, max_results)
            except Exception:
                return []

        if tavily_ready and (prefer == "tavily" or cooling):
            hits = try_tavily()
            if hits:
                _DDGS_FAIL_STREAK = 0
                return "tavily", hits
            if prefer != "tavily" and not cooling:
                pass  # ddgs still gets a turn below

        hits = ddgs_search(query, max_results)
        if hits:
            _DDGS_FAIL_STREAK = 0
            return "ddgs", hits

        _DDGS_FAIL_STREAK += 1
        _STATS["ddgs_empty"] += 1
        if _DDGS_FAIL_STREAK >= 2:
            _DDGS_COOLDOWN_UNTIL = time.time() + 60
        if tavily_ready:
            _STATS["fallbacks"] += 1
            hits = try_tavily()
            if hits:
                return "tavily", hits

        # Both failed: back off, then one last ddgs attempt.
        time.sleep(min(6.0, 1.5 * _DDGS_FAIL_STREAK))
        hits = ddgs_search(query, max_results)
        if hits:
            _DDGS_FAIL_STREAK = 0
            return "ddgs", hits
        return "", []


def search(query: str, max_results: int = 8, prefer: str | None = None) -> list[dict]:
    return search_with_backend(query, max_results, prefer=prefer)[1]


def stats_snapshot() -> dict:
    with _LEDGER_LOCK:
        ledger = _read_ledger()
    return {
        **_STATS,
        "ddgs_fail_streak": _DDGS_FAIL_STREAK,
        "ddgs_cooldown_seconds_left": max(0, round(_DDGS_COOLDOWN_UNTIL - time.time())),
        "tavily_key_present": bool(tavily_key()),
        "tavily_month": ledger.get("month"),
        "tavily_credits_used": ledger.get("credits", 0),
        "tavily_monthly_cap": _cap(),
        "tavily_disabled": _TAVILY_DISABLED,
        "search_preference": os.environ.get("SEARCH_PREFERENCE") or "tavily-if-available",
    }
