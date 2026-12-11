"""Keyless web search for the DeepSeek verifier pilot.

What worked from this WSL host (2026-12-11):
  * ``ddgs`` (the maintained DuckDuckGo results package) returns real URLs from
    DuckDuckGo's own APIs, with no key. Individual backends are flaky, so we try
    several in order.
  * Jina Reader/Search (``r.jina.ai`` / ``s.jina.ai``) now answer 401 without an
    API key, so they are not usable free.
  * Direct DuckDuckGo lite HTML and Mojeek answer 202/403 challenge pages to a
    plain HTTP client, so they are not usable without a browser.
  * A local SearXNG instance was not present (nothing on :8080/:8888).

The result list marks every hit ``own_site`` / ``directory`` / ``social`` /
``other``. Directories and social pages are locate-only leads under BRIEF S5/F5;
the worker must never cite them as a fact source.
"""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import urlparse

from ddgs import DDGS

BACKENDS = ("html", "lite", "bing", "yandex", "duckduckgo", "brave", "google", "yahoo")
CALL_DELAY_S = 0.35

# Serialize searches across worker threads: ddgs throws "No results found" when
# several DuckDuckGo requests land at once.
_LOCK = threading.Lock()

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


def search(query: str, max_results: int = 8) -> list[dict]:
    """Search the free engines and return de-duplicated hits with a source kind."""
    query = (query or "").strip()
    if not query:
        return []
    best: list[dict] = []
    with _LOCK:
        for attempt in range(2):
            for backend in BACKENDS:
                try:
                    raw = DDGS().text(query, max_results=max_results, backend=backend)
                except Exception:
                    time.sleep(0.2)
                    continue
                hits, seen = [], set()
                for item in raw or []:
                    url = _clean(item.get("href") or item.get("url"))
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    hits.append({
                        "title": re.sub(r"\s+", " ", (item.get("title") or "")).strip()[:120],
                        "url": url,
                        "snippet": re.sub(r"\s+", " ", (item.get("body") or item.get("snippet") or "")).strip()[:240],
                        "kind": classify(url),
                    })
                if len(hits) > len(best):
                    best = hits
                if len(hits) >= max(3, max_results // 2):
                    time.sleep(CALL_DELAY_S)
                    return hits
                time.sleep(0.2)
            time.sleep(0.5)
    return best
