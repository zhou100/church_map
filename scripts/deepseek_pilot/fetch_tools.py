"""Politeness-aware page fetcher for the DeepSeek verifier pilot.

It reuses the ChurchMap re-check fetcher (``analytics/scripts/recheck_sources.py``)
rather than a second implementation: the same ChurchMapBot user agent, robots.txt
handling, public-address safety check, redirect checks and 2 s per-host delay, and
the same ``page_text``/PDF extraction. That keeps this pilot on the existing
robots-aware path and makes its excerpts verifiable by ``recheck_sources.py``.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "analytics" / "scripts"))

import httpx  # noqa: E402
import recheck_sources as rs  # noqa: E402

MAX_CHARS = 12000


class FetchSession:
    """One session per worker thread: persistent client, robots cache and delays."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.client = httpx.AsyncClient(headers={"User-Agent": rs.USER_AGENT})
        self.fetcher = rs.Fetcher(self.client)

    def fetch(self, url: str) -> dict:
        try:
            res = self.loop.run_until_complete(self.fetcher.fetch(url))
        except Exception as e:  # never let one bad page kill a row
            return {"verdict": "fetch_failed", "note": type(e).__name__, "final_url": url}
        if res.get("verdict") == "fetched":
            res = dict(res)
            res["text"] = (res.get("text") or "")[:MAX_CHARS]
        return res

    def close(self) -> None:
        try:
            self.loop.run_until_complete(self.client.aclose())
        finally:
            self.loop.close()
