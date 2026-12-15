"""Tests for scripts/website_discovery_sample.py (#123 Phase 1 workflow).

All fixtures are synthetic; no production database, paid search API or live
network calls are used. The real-Postgres visibility/metro SQL test runs when
DATABASE_URL is configured (CI runs it against pgvector Postgres).
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import stat

import httpx
import pytest

from backend.demand_priority import Metro
from scripts import website_discovery_sample as wds

STAMP = "2026-12-10T18:00:00Z"

TWO_METROS = (
    Metro(
        slug="new-york",
        name="New York-Newark-Jersey City, NY-NJ-PA",
        rank=1,
        cities_by_state={"NY": ("brooklyn", "new york")},
    ),
    Metro(
        slug="seattle",
        name="Seattle-Tacoma-Bellevue, WA",
        rank=2,
        cities_by_state={"WA": ("seattle",)},
    ),
)


def _plain_html(name: str, street: str, city: str, state: str, *, phone: str = "", extra: str = "") -> bytes:
    tel = f'<a href="tel:{phone}">{phone}</a>' if phone else ""
    body = (
        f"<html><body><h1>{name}</h1>"
        f"<footer>{name} &middot; {street}, {city}, {state} &middot; {tel}</footer>"
        f"{extra}</body></html>"
    )
    return body.encode("utf-8")


def _jsonld_html(name: str, url: str, street: str, city: str, state: str, phone: str = "") -> bytes:
    node = {
        "@context": "https://schema.org",
        "@type": "Church",
        "name": name,
        "url": url,
        "telephone": phone,
        "address": {
            "@type": "PostalAddress",
            "streetAddress": street,
            "addressLocality": city,
            "addressRegion": state,
        },
    }
    return f'<html><body><script type="application/ld+json">{json.dumps(node)}</script></body></html>'.encode("utf-8")


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Stratified sampling & input schema
# ---------------------------------------------------------------------------


def test_stratified_sample_is_deterministic_and_records_pool_sizes():
    rows = [
        {"church_id": i, "name": f"NYC Church {i}", "street": f"{i} Main St", "city": "Brooklyn",
         "state": "NY", "metro_rank": 1, "denomination": "Baptist", "phone": None}
        for i in range(1, 26)
    ] + [
        {"church_id": 100 + i, "name": f"SEA Church {i}", "street": f"{i} Pine St", "city": "Seattle",
         "state": "WA", "metro_rank": 2, "denomination": "Methodist", "phone": None}
        for i in range(1, 6)
    ]

    sample_a, pools_a = wds.stratified_sample(rows, TWO_METROS, per_metro=10, seed=123)
    sample_b, pools_b = wds.stratified_sample(reversed(rows), TWO_METROS, per_metro=10, seed=123)
    sample_c, _ = wds.stratified_sample(rows, TWO_METROS, per_metro=10, seed=999)

    assert sample_a == sample_b
    assert pools_a == pools_b
    assert [r["church_id"] for r in sample_a] != [r["church_id"] for r in sample_c]

    nyc = [r for r in sample_a if r["metro"] == "new-york"]
    sea = [r for r in sample_a if r["metro"] == "seattle"]
    assert len(nyc) == 10
    assert len(sea) == 5  # pool smaller than per_metro
    assert all(r["metro_pool_size"] == 25 for r in nyc)
    assert all(r["metro_pool_size"] == 5 for r in sea)
    assert pools_a == [
        {"rank": 1, "slug": "new-york", "name": TWO_METROS[0].name, "pool_size": 25, "sampled": 10},
        {"rank": 2, "slug": "seattle", "name": TWO_METROS[1].name, "pool_size": 5, "sampled": 5},
    ]


def test_load_sample_jsonl_accepts_owner_schema_and_normalizes_metro(tmp_path):
    sample_path = _write_jsonl(
        tmp_path / "sample.jsonl",
        [
            {
                "church_id": 42,
                "name": "Cedar Chapel",
                "street": "100 Cedar Ave",
                "city": "Brooklyn",
                "state": "ny",
                "metro": "New York-Newark-Jersey City, NY-NJ-PA",
                "denomination": "Presbyterian",
                "metro_pool_size": 500,
            },
            {
                "church_id": "43",
                "name": "Rainier Fellowship",
                "street": "200 Rainier Ave",
                "city": "Seattle",
                "state": "WA",
                "metro": "seattle",
                "denomination": None,
            },
        ],
    )
    loaded = wds.load_sample_jsonl(sample_path, metros=TWO_METROS)
    assert loaded[0]["church_id"] == 42
    assert loaded[0]["metro"] == "new-york"
    assert loaded[0]["state"] == "NY"
    assert loaded[0]["metro_pool_size"] == 500
    assert loaded[1]["church_id"] == 43
    assert loaded[1]["metro"] == "seattle"
    assert loaded[1]["denomination"] is None

    dup_path = _write_jsonl(
        tmp_path / "dup.jsonl",
        [
            {"church_id": 42, "name": "A", "street": "", "city": "Brooklyn", "state": "NY", "metro": "new-york", "denomination": None},
            {"church_id": "42", "name": "B", "street": "", "city": "Brooklyn", "state": "NY", "metro": "new-york", "denomination": None},
        ],
    )
    with pytest.raises(wds.SafeError, match="duplicate church_id"):
        wds.load_sample_jsonl(dup_path, metros=TWO_METROS)


# ---------------------------------------------------------------------------
# Polite fetcher: SSRF / redirect / robots / byte-cap / never-fetch safety
# ---------------------------------------------------------------------------


def test_polite_fetcher_blocks_ssrf_redirects_facebook_robots_and_oversized():
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.endswith("/robots.txt"):
            if request.url.host == "blocked.example":
                return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
            if request.url.host == "broken-robots.example":
                return httpx.Response(503, text="unavailable")
            return httpx.Response(404)
        if url == "https://redir-private.example/":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
        if url == "https://redir-fb.example/":
            return httpx.Response(301, headers={"location": "https://www.facebook.com/somechurch"})
        if url == "https://redir-ok.example/":
            return httpx.Response(301, headers={"location": "https://final-ok.example/welcome"})
        if url == "https://final-ok.example/welcome":
            return httpx.Response(200, content=b"<html><body>Hello</body></html>", headers={"content-type": "text/html"})
        if url == "https://huge.example/":
            return httpx.Response(200, content=b"x" * 2048, headers={"content-type": "text/html"})
        return httpx.Response(404)

    def public_check(host: str) -> bool:
        return host not in ("127.0.0.1", "localhost", "169.254.169.254")

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            fetcher = wds.PoliteFetcher(client, per_host_delay_s=0.0, max_bytes=1024, public_check=public_check)
            r_priv = await fetcher.fetch("http://127.0.0.1/")
            r_redir_priv = await fetcher.fetch("https://redir-private.example/")
            r_fb = await fetcher.fetch("https://www.facebook.com/gracechurch")
            r_redir_fb = await fetcher.fetch("https://redir-fb.example/")
            r_robots = await fetcher.fetch("https://blocked.example/about")
            r_robots503 = await fetcher.fetch("https://broken-robots.example/")
            r_huge = await fetcher.fetch("https://huge.example/")
            r_ok = await fetcher.fetch("https://redir-ok.example/")
            return r_priv, r_redir_priv, r_fb, r_redir_fb, r_robots, r_robots503, r_huge, r_ok

    r_priv, r_redir_priv, r_fb, r_redir_fb, r_robots, r_robots503, r_huge, r_ok = asyncio.run(run())

    assert r_priv.error == "non_public_host"
    assert r_redir_priv.error == "non_public_host"
    assert r_fb.error == "never_fetch_host"
    assert r_redir_fb.error == "never_fetch_host"
    assert r_redir_fb.source_url == "https://www.facebook.com/somechurch"
    assert r_robots.error == "robots_blocked"
    assert r_robots503.error == "robots_blocked"
    assert r_huge.error == "page_too_large"
    assert r_ok.error is None
    assert r_ok.requested_url == "https://redir-ok.example/"
    assert r_ok.source_url == "https://final-ok.example/welcome"
    assert r_ok.raw_html == b"<html><body>Hello</body></html>"
    # Verify neither loopback nor Facebook was ever contacted over HTTP.
    assert not any("127.0.0.1" in u or "facebook.com" in u for u in requested_urls)


def test_subpage_fetch_recovers_contact_evidence_for_identity_match(tmp_path):
    sample = [
        {
            "church_id": 10,
            "name": "Harbor Grace Church",
            "street": "412 Harbor Ave",
            "city": "Seattle",
            "state": "WA",
            "metro": "seattle",
            "denomination": "Non-denominational",
            "phone": None,
            "metro_pool_size": 100,
        }
    ]
    candidates = [
        {
            "church_id": 10,
            "queries_run": ['"Harbor Grace Church" Seattle WA'],
            "candidate_urls": ["https://harborgrace.example"],
            "agent_note": "",
            "minutes_spent": 1.2,
            "cost_estimate": 0.0,
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/robots.txt"):
            return httpx.Response(404)
        if url == "https://harborgrace.example/":
            # Homepage has church name & /contact link, but no address yet.
            return httpx.Response(
                200,
                content=b'<html><body><h1>Harbor Grace Church</h1><a href="/contact">Contact Us</a></body></html>',
            )
        if url == "https://harborgrace.example/contact":
            return httpx.Response(
                200,
                content=_plain_html("Harbor Grace Church", "412 Harbor Ave", "Seattle", "WA"),
            )
        return httpx.Response(404)

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            fetcher = wds.PoliteFetcher(client, per_host_delay_s=0.0, public_check=lambda _h: True)
            return await wds.evaluate_candidates_batch(
                sample,
                candidates,
                corpus=wds.SubjectCorpus.empty(),
                archive_dir=tmp_path / "archives",
                fetcher=fetcher,
            )

    records = asyncio.run(run())
    assert len(records) == 1
    assert records[0]["checker_verdict"] == "match"
    assert records[0]["selected_url"] == "https://harborgrace.example/"
    assert records[0]["candidate_evaluations"][0]["page_count"] == 2
    archived = list((tmp_path / "archives" / "10").glob("*.html"))
    assert len(archived) == 2
    # Every checked page is recorded (relative archive path + sha256) for --rejudge.
    page_records = records[0]["candidate_evaluations"][0]["pages"]
    assert [rec["source_url"] for rec in page_records] == [
        "https://harborgrace.example/", "https://harborgrace.example/contact"]
    for rec in page_records:
        raw = (tmp_path / "archives" / rec["archive_path"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == rec["sha256"]
    assert records[0]["corpus_partial"] is True
    assert records[0]["corpus_note"] == wds.PARTIAL_CORPUS_MARKER


def test_batch_refuses_to_run_without_a_corpus():
    with pytest.raises(wds.SafeError):
        asyncio.run(wds.evaluate_candidates_batch([], [], offline=True))


# ---------------------------------------------------------------------------
# Offline identity checker integration & multi-candidate resolution
# ---------------------------------------------------------------------------


def test_offline_identity_verdicts_and_corpus_c4b_collision(tmp_path):
    sample_rows = [
        {"church_id": 1, "name": "Alpha Community Church", "street": "101 Oak St", "city": "Brooklyn",
         "state": "NY", "metro": "new-york", "denomination": "Baptist", "phone": "718-555-0101", "metro_pool_size": 100},
        {"church_id": 2, "name": "Beta Chapel", "street": "202 Pine St", "city": "Brooklyn",
         "state": "NY", "metro": "new-york", "denomination": "Baptist", "phone": "718-555-0102", "metro_pool_size": 100},
        {"church_id": 3, "name": "Gamma Parish", "street": "303 Elm St", "city": "Brooklyn",
         "state": "NY", "metro": "new-york", "denomination": "Catholic", "phone": "718-555-0103", "metro_pool_size": 100},
        {"church_id": 4, "name": "Delta Fellowship", "street": "404 Maple Ave", "city": "Seattle",
         "state": "WA", "metro": "seattle", "denomination": None, "phone": "", "metro_pool_size": 50},
        {"church_id": 5, "name": "Epsilon Church", "street": "505 Birch Rd", "city": "Seattle",
         "state": "WA", "metro": "seattle", "denomination": "Methodist", "phone": "", "metro_pool_size": 50},
        {"church_id": 6, "name": "Zeta Sanctuary", "street": "606 Cedar Blvd", "city": "Seattle",
         "state": "WA", "metro": "seattle", "denomination": "Lutheran", "phone": "", "metro_pool_size": 50},
        {"church_id": 7, "name": "Eta Assembly", "street": "707 Spruce Ln", "city": "Seattle",
         "state": "WA", "metro": "seattle", "denomination": "Pentecostal", "phone": "", "metro_pool_size": 50},
    ]

    # Build directory corpus where church 999 owns 888 Other Rd, Seattle WA.
    refs_csv = tmp_path / "refs.csv"
    with refs_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["church_id", "name", "city", "state", "street_address", "website", "phone"])
        writer.writeheader()
        writer.writerow({
            "church_id": "999",
            "name": "Existing Neighbor Church",
            "city": "Seattle",
            "state": "WA",
            "street_address": "888 Other Rd",
            "website": "https://neighbor.example",
            "phone": "206-555-0199",
        })
    corpus = wds.load_directory_corpus(refs_csv)

    # 1: Match (directory candidate + matching own-site candidate -> match)
    ev1_dir = wds.evaluate_candidate_pages(sample_rows[0], "https://www.churchfinder.com/churches/ny/brooklyn/alpha", [], corpus=corpus)
    ev1_own = wds.evaluate_candidate_pages(
        sample_rows[0],
        "https://alphacommunity.example/",
        [{"raw_html": _jsonld_html("Alpha Community Church", "https://alphacommunity.example/", "101 Oak St", "Brooklyn", "NY", "718-555-0101"),
          "source_url": "https://alphacommunity.example/", "fetched_at": STAMP}],
        corpus=corpus,
    )
    assert ev1_dir["verdict_label"] == "C1:non_congregation_site"
    assert ev1_own["verdict_label"] == "match"
    assert wds.resolve_candidate_evaluations([ev1_dir, ev1_own])["checker_verdict"] == "match"

    # Instagram is never-fetch (not in identity_routing's facebook.com rule), so without archive it is C7
    ev_ig = wds.evaluate_candidate_pages(
        sample_rows[0], "https://www.instagram.com/alphacommunity", [], corpus=corpus, fetch_error="never_fetch_host"
    )
    assert ev_ig["verdict_label"] == "C7:unarchived_or_invalid"
    assert ev_ig["reason"] == "never_fetch_host"

    # 2: C2 two-channel contradiction (different address AND different phone)
    ev2 = wds.evaluate_candidate_pages(
        sample_rows[1],
        "https://betachapel.example/",
        [{"raw_html": _plain_html("Beta Chapel", "999 Wrong St", "Brooklyn", "NY", phone="718-555-0199"),
          "source_url": "https://betachapel.example/", "fetched_at": STAMP}],
        corpus=corpus,
    )
    assert ev2["verdict_label"] == "C2:two_channel_contradiction"

    # 3: C3 cross-state mismatch (page only shows an address in another state)
    ev3 = wds.evaluate_candidate_pages(
        sample_rows[2],
        "https://gammaparish.example/",
        [{"raw_html": _plain_html("Gamma Parish", "900 Congress Ave", "Austin", "TX"),
          "source_url": "https://gammaparish.example/", "fetched_at": STAMP}],
        corpus=corpus,
    )
    assert ev3["verdict_label"] == "C3:cross_state_or_country_mismatch"

    # 4: C4b matches another subject in directory corpus
    ev4 = wds.evaluate_candidate_pages(
        sample_rows[3],
        "https://deltafellowship.example/",
        [{"raw_html": _plain_html("Delta Fellowship", "888 Other Rd", "Seattle", "WA"),
          "source_url": "https://deltafellowship.example/", "fetched_at": STAMP}],
        corpus=corpus,
    )
    assert ev4["verdict_label"] == "C4b:matches_other_subject"

    # 5: Facebook-only candidate -> C1 non_congregation_site (bucket = none)
    ev5 = wds.evaluate_candidate_pages(sample_rows[4], "https://www.facebook.com/epsilonchurch", [], corpus=corpus)
    assert ev5["verdict_label"] == "C1:non_congregation_site"
    assert wds.verdict_bucket(ev5["verdict_label"]) == "none"

    # 6: JS-only SPA shell -> C6 no_comparable + js_rendered_suspected=True
    spa_html = b'<html><body><div id="root"></div><script src="/bundle.js"></script><noscript>Please enable JavaScript</noscript></body></html>'
    ev6 = wds.evaluate_candidate_pages(
        sample_rows[5],
        "https://zetasanctuary.example/",
        [{"raw_html": spa_html, "source_url": "https://zetasanctuary.example/", "fetched_at": STAMP}],
        corpus=corpus,
    )
    assert ev6["verdict_label"] == "C6:no_comparable"
    assert ev6["js_rendered_suspected"] is True

    # 7: Two distinct hosts BOTH match -> ambiguous C5b:multiple_matching_hosts
    ev7a = wds.evaluate_candidate_pages(
        sample_rows[6],
        "https://eta-one.example/",
        [{"raw_html": _plain_html("Eta Assembly", "707 Spruce Ln", "Seattle", "WA"),
          "source_url": "https://eta-one.example/", "fetched_at": STAMP}],
    )
    ev7b = wds.evaluate_candidate_pages(
        sample_rows[6],
        "https://eta-two.example/",
        [{"raw_html": _plain_html("Eta Assembly", "707 Spruce Ln", "Seattle", "WA"),
          "source_url": "https://eta-two.example/", "fetched_at": STAMP}],
    )
    assert ev7a["verdict_label"] == "match"
    assert ev7b["verdict_label"] == "match"
    resolved7 = wds.resolve_candidate_evaluations([ev7a, ev7b])
    assert resolved7["checker_verdict"] == "C5b:multiple_matching_hosts"
    assert resolved7["selected_url"] is None
    assert wds.verdict_bucket(resolved7["checker_verdict"]) == "ambiguous"

    # 0 candidates -> no candidate
    resolved_empty = wds.resolve_candidate_evaluations([])
    assert resolved_empty["checker_verdict"] == "no candidate"
    assert wds.verdict_bucket(resolved_empty["checker_verdict"]) == "none"


def test_js_rendered_heuristic_does_not_flag_normal_static_page():
    static = _plain_html("Small Chapel", "12 Main St", "Seattle", "WA")
    assert wds.is_js_rendered_suspected(static) is False
    spa = b'<html><body><div id="app"></div><script src="main.js"></script></body></html>'
    assert wds.is_js_rendered_suspected(spa) is True


# ---------------------------------------------------------------------------
# CLI end-to-end (offline evaluate, resumability, select-review, report, privacy)
# ---------------------------------------------------------------------------


def test_cli_offline_evaluate_resume_select_review_and_privacy(tmp_path, capsys):
    pages_dir = tmp_path / "pages"
    pages_dir.mkdir()
    (pages_dir / "c1.html").write_bytes(
        _plain_html("Secret Name Chapel", "777 Private St", "Brooklyn", "NY", phone="718-555-0177")
    )

    sample_path = _write_jsonl(
        tmp_path / "sample.jsonl",
        [
            {"church_id": 1, "name": "Secret Name Chapel", "street": "777 Private St", "city": "Brooklyn",
             "state": "NY", "metro": "new-york", "denomination": "Baptist", "phone": "718-555-0177", "metro_pool_size": 900, "sample_seed": 123},
            {"church_id": 2, "name": "Hidden Valley Church", "street": "888 Quiet Ln", "city": "Seattle",
             "state": "WA", "metro": "seattle", "denomination": "Methodist", "metro_pool_size": 100, "sample_seed": 123},
        ],
    )
    cand_path = _write_jsonl(
        tmp_path / "candidates.jsonl",
        [
            {
                "church_id": 1,
                "queries_run": ['"Secret Name Chapel" Brooklyn NY'],
                "candidate_urls": ["https://secret-name-chapel.example/"],
                "agent_note": "found official site",
                "minutes_spent": 1.5,
                "cost_estimate": 0.0,
                "pages": [{"html_path": str(pages_dir / "c1.html"), "source_url": "https://secret-name-chapel.example/", "fetched_at": STAMP}],
            },
            {
                "church_id": 2,
                "queries_run": ['"Hidden Valley Church" Seattle WA'],
                "candidate_urls": [],
                "agent_note": "no website found",
                "minutes_spent": 0.5,
                "cost_estimate": 0.0,
            },
        ],
    )
    results_path = tmp_path / "results.jsonl"

    # Without a directory corpus the run refuses to start.
    assert wds.main([
        "evaluate",
        "--sample", str(sample_path),
        "--candidates", str(cand_path),
        "--output", str(results_path),
        "--offline",
    ]) == 1
    assert "--allow-partial-corpus" in capsys.readouterr().err
    assert not results_path.exists()

    assert wds.main([
        "evaluate",
        "--sample", str(sample_path),
        "--candidates", str(cand_path),
        "--output", str(results_path),
        "--offline",
        "--allow-partial-corpus",
    ]) == 0
    eval_out = capsys.readouterr().out
    eval_summary = json.loads(eval_out)
    assert eval_summary["evaluated"] == 2
    assert eval_summary["buckets"] == {"confirmed": 1, "ambiguous": 0, "none": 1}

    # Verify private 0600 permissions on POSIX.
    if os.name == "posix":
        assert stat.S_IMODE(results_path.stat().st_mode) == 0o600

    # Verify required JSONL fields are present.
    rows = wds._read_jsonl(results_path)
    required = {"church_id", "queries_run", "candidate_urls", "checker_verdict", "agent_note", "minutes_spent",
                "cost_estimate", "corpus_directory_refs", "corpus_sha256", "corpus_partial"}
    for row in rows:
        assert required <= set(row.keys())
        assert row["corpus_note"] == wds.PARTIAL_CORPUS_MARKER

    # Resume without --force preserves earlier rows even if candidates file changes.
    cand2_path = _write_jsonl(
        tmp_path / "candidates2.jsonl",
        [{"church_id": 1, "queries_run": ["new"], "candidate_urls": [], "agent_note": "changed", "minutes_spent": 9.0, "cost_estimate": 0.0}],
    )
    assert wds.main([
        "evaluate", "--sample", str(sample_path), "--candidates", str(cand2_path), "--output", str(results_path), "--offline",
        "--allow-partial-corpus",
    ]) == 0
    capsys.readouterr()
    assert wds._read_jsonl(results_path)[0]["checker_verdict"] == "match"

    # select-review picks match rows only
    queue_path = tmp_path / "review_queue.jsonl"
    assert wds.main(["select-review", "--results", str(results_path), "--output", str(queue_path), "--count", "50", "--seed", "123"]) == 0
    sel_out = capsys.readouterr().out
    assert json.loads(sel_out)["selected_for_review"] == 1
    assert len(wds._read_jsonl(queue_path)) == 1

    # Verify load_metro_pools supports both dict and {metros: [...]} shapes.
    pools_dict = tmp_path / "pools_dict.json"
    pools_dict.write_text(json.dumps({"New York-Newark-Jersey City, NY-NJ-PA": 900, "seattle": 100}), encoding="utf-8")
    assert wds.load_metro_pools(pools_dict, metros=TWO_METROS) == {"new-york": 900, "seattle": 100}

    pools_structured = tmp_path / "pools_structured.json"
    pools_structured.write_text(
        json.dumps({"metros": [{"slug": "new-york", "pool_size": 900}, {"slug": "seattle", "pool_size": 100}]}),
        encoding="utf-8",
    )
    assert wds.load_metro_pools(pools_structured, metros=TWO_METROS) == {"new-york": 900, "seattle": 100}

    # Generate report & verify ZERO PII/names/URLs/phones/IDs leak into report.md or stdout!
    reviews_path = _write_jsonl(
        tmp_path / "reviews.jsonl",
        [{"church_id": 1, "verdict": "true_positive", "error_type": None, "reviewer": "agent", "reviewed_at": STAMP}],
    )
    report_path = tmp_path / "report.md"
    assert wds.main([
        "report",
        "--results", str(results_path),
        "--sample", str(sample_path),
        "--reviews", str(reviews_path),
        "--output", str(report_path),
        "--target-sample-size", "200",
    ]) == 0
    rep_out = capsys.readouterr().out
    report_md = report_path.read_text(encoding="utf-8")

    forbidden = (
        "Secret Name Chapel",
        "Hidden Valley Church",
        "777 Private St",
        "888 Quiet Ln",
        "718-555-0177",
        "secret-name-chapel.example",
    )
    assert wds.PARTIAL_CORPUS_MARKER in report_md
    for secret in forbidden:
        assert secret not in report_md
        assert secret not in eval_out
        assert secret not in sel_out
        assert secret not in rep_out


# ---------------------------------------------------------------------------
# Pool-size-weighted statistics & Go / No-Go recommendation thresholds
# ---------------------------------------------------------------------------


def test_weighted_stratified_estimate_and_fpc_se_match_cochran_formula():
    # Metro A (new-york): pool = 900, sampled = 10, confirmed = 1 (10%)
    # Metro B (seattle):  pool = 100, sampled = 10, confirmed = 9 (90%)
    # Unweighted confirmed = 10/20 = 50.0%
    # Pool-weighted confirmed = 0.9 * 0.1 + 0.1 * 0.9 = 18.0%
    results = []
    for i in range(10):
        results.append({
            "church_id": i + 1,
            "metro": "new-york",
            "denomination": "Baptist" if i < 5 else "Catholic",
            "metro_pool_size": 900,
            "checker_verdict": "match" if i == 0 else "no candidate",
            "minutes_spent": 2.0,
            "cost_estimate": 0.0,
        })
    for i in range(10):
        results.append({
            "church_id": 100 + i + 1,
            "metro": "seattle",
            "denomination": "Baptist",
            "metro_pool_size": 100,
            "checker_verdict": "match" if i < 9 else "C6:no_comparable",
            "minutes_spent": 1.0,
            "cost_estimate": 0.0,
        })

    summary = wds.compute_report_summary(
        results,
        metros=TWO_METROS,
        target_sample_size=20,
        min_reviewed_matches=5,
    )

    assert summary["overall"]["unweighted"]["confirmed"]["rate"] == pytest.approx(0.50)
    assert summary["overall"]["weighted"]["confirmed"]["rate"] == pytest.approx(0.18)
    assert summary["overall"]["weighted"]["ambiguous"]["rate"] == pytest.approx(0.01)
    assert summary["overall"]["weighted"]["none"]["rate"] == pytest.approx(0.81)

    # Exact Cochran FPC variance check for confirmed rate:
    # s2_A = (10/9)*0.1*0.9 = 0.1; fpc_A = 1 - 10/900 = 89/90; term_A = 0.81 * (89/90) * (0.1/10)
    # s2_B = (10/9)*0.9*0.1 = 0.1; fpc_B = 1 - 10/100 = 9/10;  term_B = 0.01 * (9/10) * (0.1/10)
    expected_var = (0.9**2) * (1 - 10 / 900) * (0.1 / 10) + (0.1**2) * (1 - 10 / 100) * (0.1 / 10)
    assert summary["overall"]["weighted"]["confirmed"]["se"] == pytest.approx(math.sqrt(expected_var))

    # Weighted confirmed rate (18%) < 25% threshold -> NO-GO even though unweighted is 50%!
    assert summary["recommendation"]["decision"] == "NO-GO"

    # Domain-weighted Baptist rate:
    # NYC has 5 Baptists with weight 90 each (1 match => 90 / 450)
    # Seattle has 10 Baptists with weight 10 each (9 matches => 90 / 100)
    # Weighted Baptist confirmed = (90 + 90) / (450 + 100) = 180 / 550
    baptist = next(d for d in summary["by_denomination"] if d["denomination"] == "Baptist")
    assert baptist["weighted_confirmed_rate"] == pytest.approx(180 / 550)
    assert baptist["confirmed_rate"] == pytest.approx(10 / 15)


def test_go_no_go_and_incomplete_decision_branches():
    def make_dataset(confirmed_per_metro: int, reviewed: int, fp: int, total_per_metro: int = 100,
                     partial: bool = False):
        rows = []
        reviews = []
        cid = 1
        match_ids = []
        for metro in ("new-york", "seattle"):
            for i in range(total_per_metro):
                verdict = "match" if i < confirmed_per_metro else "no candidate"
                rows.append({
                    "church_id": cid,
                    "metro": metro,
                    "denomination": "Baptist",
                    "metro_pool_size": 1000,
                    "checker_verdict": verdict,
                    "minutes_spent": 1.0,
                    "cost_estimate": 0.0,
                    "corpus_partial": partial,
                    "corpus_sha256": "f" * 64,
                    "corpus_directory_refs": 130000,
                })
                if verdict == "match":
                    match_ids.append(cid)
                cid += 1
        for idx, mid in enumerate(match_ids[:reviewed]):
            reviews.append({
                "church_id": mid,
                "verdict": "false_positive" if idx < fp else "true_positive",
                "error_type": "wrong_campus" if idx < fp else None,
            })
        return rows, reviews

    # 1) GO: 200 evaluated, 30% confirmed (>=25%), 50 reviewed, 48/50 = 96% (>=95%)
    rows, revs = make_dataset(confirmed_per_metro=30, reviewed=50, fp=2)
    s_go = wds.compute_report_summary(rows, reviews=revs, metros=TWO_METROS, target_sample_size=200)
    assert s_go["recommendation"]["decision"] == "GO"
    assert s_go["manual_review"]["strict_precision"] == pytest.approx(0.96)
    assert s_go["manual_review"]["false_positive_error_types"] == {"wrong_campus": 2}

    # 2) NO-GO on precision: 30% confirmed, 50 reviewed, 46/50 = 92% (<95%)
    rows, revs = make_dataset(confirmed_per_metro=30, reviewed=50, fp=4)
    s_low_prec = wds.compute_report_summary(rows, reviews=revs, metros=TWO_METROS, target_sample_size=200)
    assert s_low_prec["recommendation"]["decision"] == "NO-GO"

    # 3) INCOMPLETE on manual review: 30% confirmed, only 20/50 matches reviewed
    rows, revs = make_dataset(confirmed_per_metro=30, reviewed=20, fp=0)
    s_need_rev = wds.compute_report_summary(rows, reviews=revs, metros=TWO_METROS, target_sample_size=200)
    assert s_need_rev["recommendation"]["decision"] == "INCOMPLETE"

    # 4) INCOMPLETE on partial progress: 100/200 churches evaluated
    rows, revs = make_dataset(confirmed_per_metro=30, reviewed=50, fp=0, total_per_metro=50)
    s_partial = wds.compute_report_summary(rows, reviews=revs, metros=TWO_METROS, target_sample_size=200)
    assert s_partial["recommendation"]["decision"] == "INCOMPLETE"
    md = wds.render_report_markdown(s_partial)
    assert "Partial progress: 100/200" in md
    assert "130,000 directory refs" in md

    # 5) Fewer than 50 matches: 24 per metro = 48 matches (26.7% confirmed),
    #    all reviewed and correct -> "insufficient reviews", never GO.
    rows, revs = make_dataset(confirmed_per_metro=24, reviewed=48, fp=0, total_per_metro=90)
    s_few = wds.compute_report_summary(rows, reviews=revs, metros=TWO_METROS, target_sample_size=180)
    assert s_few["overall"]["unweighted"]["confirmed"]["rate"] >= 0.25
    assert s_few["recommendation"]["decision"] == "INSUFFICIENT-REVIEWS"
    assert "Insufficient reviews" in wds.render_report_markdown(s_few)

    # 6) Thresholds pass on a partial corpus -> not GO; the header carries the marker.
    rows, revs = make_dataset(confirmed_per_metro=30, reviewed=50, fp=0, partial=True)
    s_pc = wds.compute_report_summary(rows, reviews=revs, metros=TWO_METROS, target_sample_size=200)
    assert s_pc["recommendation"]["decision"] == "INCOMPLETE"
    assert wds.PARTIAL_CORPUS_MARKER in wds.render_report_markdown(s_pc)


def test_select_review_subset_balances_across_metros():
    results = [
        {"church_id": i, "metro": "new-york", "checker_verdict": "match"} for i in range(1, 41)
    ] + [
        {"church_id": 100 + i, "metro": "seattle", "checker_verdict": "match"} for i in range(1, 41)
    ] + [
        {"church_id": 900, "metro": "seattle", "checker_verdict": "no candidate"},
    ]
    picked = wds.select_review_subset(results, count=50, seed=123)
    assert len(picked) == 50
    assert all(r["checker_verdict"] == "match" for r in picked)
    nyc_n = sum(1 for r in picked if r["metro"] == "new-york")
    sea_n = sum(1 for r in picked if r["metro"] == "seattle")
    assert nyc_n == 25 and sea_n == 25


# ---------------------------------------------------------------------------
# Corpus: subject always included, shared denomination sites, re-judging
# ---------------------------------------------------------------------------

DIOCESE_ROW = {"church_id": 1, "name": "St Example Parish", "street": "10 Main St", "city": "Seattle",
               "state": "WA", "metro": "seattle", "denomination": "Catholic", "phone": "206-555-0100",
               "metro_pool_size": 100}
DIOCESE_URL = "https://diocese.example/"


def _diocese_pages():
    return [{"raw_html": _plain_html("St Example Parish", "10 Main St", "Seattle", "WA", phone="206-555-0100"),
             "source_url": DIOCESE_URL, "fetched_at": STAMP}]


def _diocese_refs(n_others: int, *, include_subject_row: bool = True) -> list[dict]:
    refs = [
        {"church_id": str(100 + i), "name": f"Other Parish {i}", "city": "Seattle", "state": "WA",
         "street_address": f"{i + 1} Elm St", "website": f"https://diocese.example/p/{i}", "phone": ""}
        for i in range(n_others)
    ]
    if include_subject_row:
        # The sampled church's own directory row (no website), as `sample` exports it.
        refs.append({"church_id": "1", "name": "St Example Parish", "city": "Seattle", "state": "WA",
                     "street_address": "10 Main St", "website": "", "phone": "206-555-0100"})
    return refs


def _write_refs_csv(path: Path, refs: list[dict]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["church_id", "name", "city", "state", "street_address", "website", "phone"])
        writer.writeheader()
        writer.writerows(refs)
    return path


def test_page_matching_the_church_on_a_site_shared_by_10_churches_is_c1(tmp_path):
    # The page binds name, address and phone; with no corpus it would look like a match.
    corpus = wds.load_directory_corpus(_write_refs_csv(tmp_path / "refs.csv", _diocese_refs(10)), min_size=1)
    ev = wds.evaluate_candidate_pages(DIOCESE_ROW, DIOCESE_URL, _diocese_pages(), corpus=corpus)
    assert ev["verdict_label"] == "C1:non_congregation_site"
    assert ev["reason"] == "shared_denomination_site"
    assert wds.evaluate_candidate_pages(DIOCESE_ROW, DIOCESE_URL, _diocese_pages(), corpus=None)["verdict_label"] == "match"


def test_site_shared_by_9_churches_plus_the_subject_is_c1(tmp_path):
    # 9 directory churches + the subject itself = 10 sharing the host. Without
    # counting the subject this was a `match` (site_shared_by = 9).
    corpus = wds.load_directory_corpus(_write_refs_csv(tmp_path / "refs.csv", _diocese_refs(9)), min_size=1)
    ev = wds.evaluate_candidate_pages(DIOCESE_ROW, DIOCESE_URL, _diocese_pages(), corpus=corpus)
    assert ev["verdict_label"] == "C1:non_congregation_site"
    index = corpus.for_subject(wds.build_reference(DIOCESE_ROW, DIOCESE_URL))
    assert index.site_shared_by["diocese.example"] == 10


@pytest.mark.parametrize("own_row_website", ["", "https://own-old-site.example/"])
@pytest.mark.parametrize("include_subject_row", [True, False])
def test_subject_corpus_equals_a_full_rebuild(own_row_website, include_subject_row):
    raw = _diocese_refs(4, include_subject_row=include_subject_row)
    raw.append({"church_id": "200", "name": "Shared Phone Church", "city": "Seattle", "state": "WA",
                "street_address": "10 Main St", "website": "https://other.example/", "phone": "206-555-0100"})
    if include_subject_row:
        raw[-2]["website"] = own_row_website
    directory = [
        {"subject_id": r["church_id"], "subject_type": "church", "name": r["name"], "website": r["website"],
         "phone": r["phone"], "address": {"streetAddress": r["street_address"], "addressLocality": r["city"],
                                          "addressRegion": r["state"]}}
        for r in raw
    ]
    corpus = wds.SubjectCorpus(directory, sha256="x", min_size=1)
    subject = wds.build_reference(DIOCESE_ROW, DIOCESE_URL)
    expected = wds.build_corpus_index(
        [r for r in directory if r["subject_id"] != "1"] + [{**subject, "subject_type": "candidate"}])
    assert corpus.for_subject(subject) == expected


def test_rejudge_against_full_corpus_without_search_or_fetch(tmp_path, capsys):
    # Phase 1 run with an explicitly partial corpus: the diocese page is a `match`.
    archive = tmp_path / "archive"
    rel = Path("1") / "00_page.html"
    (archive / "1").mkdir(parents=True)
    (archive / rel).write_bytes(_diocese_pages()[0]["raw_html"])
    sample_path = _write_jsonl(tmp_path / "sample.jsonl", [DIOCESE_ROW])
    page_record = {"archive_path": rel.as_posix(), "source_url": DIOCESE_URL, "fetched_at": STAMP,
                   "sha256": hashlib.sha256((archive / rel).read_bytes()).hexdigest()}
    pages = [{**_diocese_pages()[0]}]
    ev = wds._annotate(wds.evaluate_candidate_pages(DIOCESE_ROW, DIOCESE_URL, pages, corpus=None),
                       DIOCESE_URL, [page_record])
    prior = {"church_id": 1, "metro": "seattle", "queries_run": ["q"], "candidate_urls": [DIOCESE_URL],
             "agent_note": "note", "minutes_spent": 2.0, "cost_estimate": 0.0,
             "manual_review": {"verdict": "false_positive", "error_type": "directory_or_aggregator"},
             "evaluated_at": STAMP}
    wds._apply_resolution(prior, [ev], wds.SubjectCorpus.empty())
    assert prior["checker_verdict"] == "match" and prior["corpus_partial"] is True
    results_path = _write_jsonl(tmp_path / "results.jsonl", [prior])
    refs_csv = _write_refs_csv(tmp_path / "refs.csv", _diocese_refs(10))
    out = tmp_path / "results.rejudged.jsonl"

    # No network is possible here: the async client is never created on --rejudge.
    def no_client(*_a, **_k):
        raise AssertionError("rejudge must not fetch")

    original = httpx.AsyncClient
    httpx.AsyncClient = no_client
    try:
        assert wds.main(["evaluate", "--rejudge", str(results_path), "--sample", str(sample_path),
                         "--directory-refs", str(refs_csv), "--min-corpus-size", "1",
                         "--archive-dir", str(archive), "--output", str(out)]) == 0
    finally:
        httpx.AsyncClient = original
    assert json.loads(capsys.readouterr().out)["rejudged"] is True
    (row,) = wds._read_jsonl(out)
    assert row["checker_verdict"] == "C1:non_congregation_site"
    assert row["previous_checker_verdict"] == "match"
    assert row["corpus_partial"] is False and row["corpus_note"] is None
    assert row["corpus_sha256"] == hashlib.sha256(refs_csv.read_bytes()).hexdigest()
    assert row["corpus_directory_refs"] == 11
    assert row["queries_run"] == ["q"] and row["manual_review"]["verdict"] == "false_positive"

    # Refuses to overwrite, and an altered archive page becomes C7, not a silent re-use.
    assert wds.main(["evaluate", "--rejudge", str(results_path), "--sample", str(sample_path),
                     "--directory-refs", str(refs_csv), "--min-corpus-size", "1",
                     "--archive-dir", str(archive), "--output", str(out)]) == 1
    capsys.readouterr()
    (archive / rel).write_bytes(b"<html>changed</html>")
    out2 = tmp_path / "results.rejudged2.jsonl"
    assert wds.main(["evaluate", "--rejudge", str(results_path), "--sample", str(sample_path),
                     "--directory-refs", str(refs_csv), "--min-corpus-size", "1",
                     "--archive-dir", str(archive), "--output", str(out2)]) == 0
    capsys.readouterr()
    (row2,) = wds._read_jsonl(out2)
    assert row2["checker_verdict"] == "C7:unarchived_or_invalid"
    assert row2["candidate_evaluations"][0]["reason"] == "rejudge_archive_hash_mismatch"


def test_resume_refuses_results_judged_with_a_different_corpus(tmp_path, capsys):
    sample_path = _write_jsonl(tmp_path / "sample.jsonl", [DIOCESE_ROW])
    cand_path = _write_jsonl(tmp_path / "candidates.jsonl",
                             [{"church_id": 1, "queries_run": [], "candidate_urls": [], "agent_note": ""}])
    results_path = tmp_path / "results.jsonl"
    base = ["evaluate", "--sample", str(sample_path), "--candidates", str(cand_path),
            "--output", str(results_path), "--offline"]
    assert wds.main(base + ["--allow-partial-corpus"]) == 0
    refs_csv = _write_refs_csv(tmp_path / "refs.csv", _diocese_refs(3))
    assert wds.main(base + ["--directory-refs", str(refs_csv), "--min-corpus-size", "1"]) == 1
    assert "different or unrecorded corpus" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Real Postgres read-only SQL test (runs in CI when DATABASE_URL is set)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"),
    reason="DATABASE_URL not set; read-only sampling SQL test needs Postgres",
)
def test_read_only_sampling_sql_respects_visibility_no_website_and_metro_normalization():
    from psycopg import AsyncConnection

    async def run():
        dsn = os.environ["DATABASE_URL"]
        con = await AsyncConnection.connect(dsn, prepare_threshold=None)
        inserted: list[int] = []
        try:
            # Seed synthetic rows covering every filter boundary.
            cases = [
                ("wds nyc null scope", "  Brooklyn\u00a0", "ny", None, None),
                ("wds nyc in_scope blank", "Brooklyn", "NY", "   ", "in_scope"),
                ("wds nyc labeled", "New York", "NY", "", "in_scope_labeled"),
                ("wds nyc out_of_scope", "Brooklyn", "NY", None, "out_of_scope"),
                ("wds nyc not_cong", "Brooklyn", "NY", None, "not_a_congregation"),
                ("wds nyc duplicate", "Brooklyn", "NY", None, "duplicate"),
                ("wds nyc pending", "Brooklyn", "NY", None, "pending"),
                ("wds nyc has_site", "Brooklyn", "NY", "https://has-site.example", None),
                ("wds outside metro", "Orderville", "ZZ", None, None),
                ("wds seattle ok", "Seattle", "WA", None, None),
            ]
            by_name: dict[str, int] = {}
            for name, city, state, website, scope_status in cases:
                cur = await con.execute(
                    """
                    INSERT INTO churches (name, address, city, state, website, scope_status, denomination)
                    VALUES (%s, '1 Test Way', %s, %s, %s, %s, 'Baptist')
                    RETURNING church_id
                    """,
                    (name, city, state, website, scope_status),
                )
                cid = int((await cur.fetchone())[0])
                inserted.append(cid)
                by_name[name] = cid
            await con.commit()

            eligible, refs, _ts = await wds._fetch_eligible_from_db(
                dsn, TWO_METROS, include_directory_refs=True
            )
            inserted_set = set(inserted)
            eligible_ids = {row["church_id"] for row in eligible if row["church_id"] in inserted_set}
            expected = {
                by_name["wds nyc null scope"],
                by_name["wds nyc in_scope blank"],
                by_name["wds nyc labeled"],
                by_name["wds nyc pending"],
                by_name["wds seattle ok"],
            }
            assert eligible_ids == expected
            assert refs is not None
            ref_ids = {int(r["church_id"]) for r in refs if int(r["church_id"]) in inserted_set}
            # Directory refs include all visible rows (including those with websites and outside metros).
            assert ref_ids == expected | {by_name["wds nyc has_site"], by_name["wds outside metro"]}
        finally:
            if inserted:
                await con.execute("DELETE FROM churches WHERE church_id = ANY(%s)", (inserted,))
                await con.commit()
            await con.close()

    asyncio.run(run())
