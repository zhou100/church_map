"""Unit tests for the website-extraction eval scorer.

Pure logic, no LLM calls — runnable in CI without any API keys.
"""
from __future__ import annotations

from evals.website_extraction.run import score_one, threshold_for


def test_deterministic_fields_keep_the_strict_band():
    for f in ("denomination", "theological_stance", "service_languages", "worship_style"):
        assert threshold_for(f, 0.10, 0.15) == 0.10


def test_judged_fields_get_the_wide_band():
    # Measured: vibe_tags moved 0.111 across two runs of the *same* prompt,
    # so a 0.10 band would fail prompt PRs on sampling alone.
    for f in ("vibe_tags", "programs", "community_summary", "pull_quote"):
        assert threshold_for(f, 0.10, 0.15) == 0.15


def test_unknown_field_defaults_to_strict():
    assert threshold_for("something_new", 0.10, 0.15) == 0.10


def test_denomination_substring_match():
    fields = {"denomination": "United Methodist Church"}
    assert score_one({"denomination": "United Methodist"}, fields)["denomination"] is True


def test_denomination_mismatch():
    fields = {"denomination": "Roman Catholic"}
    assert score_one({"denomination": "Southern Baptist"}, fields)["denomination"] is False


def test_denomination_null_extracted_fails():
    fields = {"denomination": None}
    assert score_one({"denomination": "Anything"}, fields)["denomination"] is False


def test_theological_stance_exact():
    assert score_one({"theological_stance": "progressive"}, {"theological_stance": "progressive"})["theological_stance"] is True
    assert score_one({"theological_stance": "progressive"}, {"theological_stance": "moderate"})["theological_stance"] is False


def test_service_languages_subset():
    fields = {"service_languages": ["English", "Spanish"]}
    assert score_one({"service_languages": ["English"]}, fields)["service_languages"] is True
    assert score_one({"service_languages": ["English", "Mandarin"]}, fields)["service_languages"] is False


def test_programs_must_include_any():
    fields = {"programs": ["AWANA Wednesdays", "Mens Bible Study"]}
    expected = {"programs_must_include_any": ["AWANA", "youth group"]}
    assert score_one(expected, fields)["programs"] is True

    fields_empty = {"programs": ["coffee hour"]}
    assert score_one(expected, fields_empty)["programs"] is False


def test_vibe_tags_must_include_any():
    fields = {"vibe_tags": ["affirming", "intergenerational"]}
    expected = {"vibe_tags_must_include_any": ["affirming"]}
    assert score_one(expected, fields)["vibe_tags"] is True


def test_worship_style_exact():
    assert score_one({"worship_style": "traditional-hymns"}, {"worship_style": "traditional-hymns"})["worship_style"] is True
    assert score_one({"worship_style": "traditional-hymns"}, {"worship_style": "contemporary"})["worship_style"] is False


def test_community_summary_substring():
    fields = {"community_summary": "An open and affirming Brooklyn congregation"}
    expected = {"community_summary_must_include_any": ["Brooklyn", "affirming"]}
    assert score_one(expected, fields)["community_summary"] is True


def test_pull_quote_substring():
    fields = {"pull_quote": "No matter where you are on your journey, you are welcome here"}
    expected = {"pull_quote_must_include_any": ["No matter where you are"]}
    assert score_one(expected, fields)["pull_quote"] is True


def test_statement_of_faith_min():
    fields = {"statement_of_faith": ["a", "b", "c", "d"]}
    assert score_one({"statement_of_faith_min": 3}, fields)["statement_of_faith"] is True
    assert score_one({"statement_of_faith_min": 5}, fields)["statement_of_faith"] is False


def test_statement_of_faith_min_handles_none():
    fields = {"statement_of_faith": None}
    assert score_one({"statement_of_faith_min": 1}, fields)["statement_of_faith"] is False


def test_only_specified_fields_scored():
    """Fields absent from `expected` should not appear in the score dict."""
    fields = {"denomination": "X", "theological_stance": "moderate", "vibe_tags": ["a"]}
    scores = score_one({"denomination": "X"}, fields)
    assert set(scores.keys()) == {"denomination"}


def test_normalize_case_insensitive():
    fields = {"vibe_tags": ["AFFIRMING"]}
    expected = {"vibe_tags_must_include_any": ["affirming"]}
    assert score_one(expected, fields)["vibe_tags"] is True


def test_from_cache_skips_a_pending_example_without_calling_the_model(tmp_path, monkeypatch):
    """Examples added ahead of a live cache run must not trigger LLM calls."""
    import asyncio
    import json

    from evals.website_extraction import run as run_mod

    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        "\n".join(
            json.dumps(rec)
            for rec in (
                {"name": "Example: new", "input_text": "x", "expected": {}, "cache_pending": True},
                {
                    "name": "Example: scored",
                    "input_text": "y",
                    "expected": {"service_languages": ["English"]},
                },
            )
        )
        + "\n"
    )
    monkeypatch.setattr(run_mod, "GOLDEN", golden)
    cache = {"Example: scored": {"extraction": {"fields": {"service_languages": ["English"]}}, "judge": None}}

    report = asyncio.run(run_mod._run(cache=cache, save_cache_to=None, use_judge=False))

    assert report["summary"]["n"] == 2
    assert report["summary"]["n_scored"] == 1
    assert report["skipped_pending"] == ["Example: new"]
    assert report["summary"]["fields"]["service_languages"] == 1.0


def test_fill_missing_extracts_only_uncached_examples_and_merges_the_cache(tmp_path, monkeypatch):
    """Growing a cache must reuse saved entries instead of re-spending on them."""
    import asyncio
    import json

    from evals.website_extraction import run as run_mod

    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        "\n".join(
            json.dumps(rec)
            for rec in (
                {
                    "name": "Example: cached",
                    "input_text": "a",
                    "expected": {"service_languages": ["English"]},
                },
                {"name": "Example: pending", "input_text": "b", "expected": {}, "cache_pending": True},
            )
        )
        + "\n"
    )
    monkeypatch.setattr(run_mod, "GOLDEN", golden)
    calls: list[str] = []

    async def fake_extract(text, model=None):
        calls.append(text)
        return {"fields": {"service_languages": ["English"]}}

    async def fake_judge(text, fields):
        calls.append("judge:" + text)
        return {"programs": {"ok": True}}

    monkeypatch.setattr(run_mod, "_extract_live", fake_extract)
    monkeypatch.setattr(run_mod, "judge_example", fake_judge)

    seed = {
        "Example: cached": {
            "extraction": {"fields": {"service_languages": ["English"]}},
            "judge": {"programs": {"ok": True}},
        }
    }
    out = tmp_path / "cache.json"
    report = asyncio.run(
        run_mod._run(cache=seed, save_cache_to=out, use_judge=True, fill_missing=True)
    )

    # Only the example without a cache entry reached the models.
    assert calls == ["b", "judge:b"]
    assert report["filled_from_model"] == ["Example: pending"]
    assert report["summary"]["n_scored"] == 2
    saved = json.loads(out.read_text())
    assert set(saved) == {"Example: cached", "Example: pending", "_meta"}
    assert saved["_meta"]["model"] == run_mod.MODEL


def test_rejudge_all_ignores_cached_verdicts(tmp_path, monkeypatch):
    """After a judge change, every example must be judged by the new model."""
    import asyncio
    import json

    from evals.website_extraction import run as run_mod

    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        json.dumps({"name": "Example: a", "input_text": "a", "expected": {}}) + "\n"
    )
    monkeypatch.setattr(run_mod, "GOLDEN", golden)
    judged: list[str] = []

    async def fake_judge(text, fields):
        judged.append(text)
        return {"programs": {"ok": True}}

    monkeypatch.setattr(run_mod, "judge_example", fake_judge)
    seed = {
        "Example: a": {
            "extraction": {"fields": {}},
            "judge": {"programs": {"ok": False}},
        }
    }

    report = asyncio.run(
        run_mod._run(cache=seed, save_cache_to=None, use_judge=True, rejudge=True)
    )

    assert judged == ["a"]
    assert report["rejudged_from_model"] == ["Example: a"]
    assert report["examples"][0]["judge"] == {"programs": {"ok": True}}


def test_rejudge_all_reuses_entries_this_judge_already_graded(tmp_path, monkeypatch):
    """Resuming a partial re-judge must not call the judge again for done work."""
    import asyncio
    import json

    from evals.website_extraction import run as run_mod

    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        json.dumps({"name": "Example: a", "input_text": "a", "expected": {}}) + "\n"
    )
    monkeypatch.setattr(run_mod, "GOLDEN", golden)
    calls: list[str] = []

    async def fake_judge(text, fields):
        calls.append(text)
        return {"programs": {"ok": True}}

    monkeypatch.setattr(run_mod, "judge_example", fake_judge)
    done = {
        "extraction": {"fields": {}},
        "judge": {"programs": {"ok": False}},
        "judge_model": run_mod.JUDGE_MODEL,
    }

    report = asyncio.run(
        run_mod._run(cache={"Example: a": done}, save_cache_to=None, use_judge=True, rejudge=True)
    )

    assert calls == []
    assert "rejudged_from_model" not in report
    assert report["examples"][0]["judge"] == {"programs": {"ok": False}}


def test_a_failed_run_checkpoints_the_examples_it_already_paid_for(tmp_path, monkeypatch):
    """A mid-run failure must leave the verdicts bought so far on disk."""
    import asyncio
    import json

    import pytest

    from evals.website_extraction import run as run_mod

    golden = tmp_path / "golden.jsonl"
    golden.write_text(
        "\n".join(
            json.dumps({"name": f"Example: {i}", "input_text": str(i), "expected": {}})
            for i in range(2)
        )
        + "\n"
    )
    monkeypatch.setattr(run_mod, "GOLDEN", golden)

    async def fake_extract(text, model=None):
        return {"fields": {}}

    async def fake_judge(text, fields):
        if text == "1":
            raise RuntimeError("balance exhausted")
        return {"programs": {"ok": True}}

    monkeypatch.setattr(run_mod, "_extract_live", fake_extract)
    monkeypatch.setattr(run_mod, "judge_example", fake_judge)
    out = tmp_path / "cache.json"

    with pytest.raises(RuntimeError):
        asyncio.run(run_mod._run(cache=None, save_cache_to=out, use_judge=True))

    saved = json.loads(out.read_text())
    assert saved["Example: 0"]["judge"] == {"programs": {"ok": True}}
    assert saved["Example: 0"]["judge_model"] == run_mod.JUDGE_MODEL
    assert saved["_meta"]["judge_model"] == run_mod.JUDGE_MODEL
