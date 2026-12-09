"""Synthetic C0-C7 routing counterexamples; no private data and no live calls."""
from __future__ import annotations

import json
import os
import stat

import pytest

from backend.scrapers_v2.identity import VERSION, IdentityResult, phone_key
from backend.scrapers_v2.identity_routing import (
    CROSS_STATE_OR_COUNTRY_MISMATCH,
    MIXED_OR_SELF_CONTRADICTORY,
    MULTI_CHURCH_COLLISION,
    NON_CONGREGATION_SITE,
    NO_COMPARABLE,
    TWO_CHANNEL_CONTRADICTION,
    UNARCHIVED_OR_INVALID,
    RoutingDecision,
    build_corpus_index,
    classify_identity,
    missing_archive_decision,
)
from muse_handoff.validate_returns import street_key

FETCHED = "2026-12-08T00:00:00Z"
MAIN = street_key("23 Main Street")
OTHER = street_key("500 5th Avenue")


def reference(**overrides) -> dict:
    base = {
        "name": "Example Church",
        "website": "https://example.org",
        "phone": "+1 (650) 555-0100",
        "address": {"streetAddress": "23 Main Street", "addressLocality": "Example City",
                    "addressRegion": "CA"},
    }
    for key, value in overrides.items():
        if key == "address" and isinstance(value, dict):
            base["address"] = {**base["address"], **value}
        else:
            base[key] = value
    return base


def ref(subject_id: str, **overrides) -> dict:
    return {"subject_id": subject_id, **reference(**overrides)}


def result(**overrides) -> IdentityResult:
    base = {
        "verdict": "no_comparable",
        "address_matches": None,
        "phone_matches": None,
        "reason": "no_page_contact_evidence",
        "raw_sha256": "a" * 64,
        "reference_sha256": "b" * 64,
        "source_url": "https://example.org/contact",
        "fetched_at": FETCHED,
        "checker_version": VERSION,
        "evidence_source": "plain_html",
        "observed_address_count": 0,
        "observed_phone_count": 0,
        "observed_states": (),
        "observed_foreign_postcode": False,
        "name_bound": True,
        "raw_sha256_list": ("a" * 64,),
        "observed_address_keys": (),
        "observed_phone_hashes": (),
    }
    base.update(overrides)
    return IdentityResult(**base)


def classify(value, reference_value=None, corpus=None, subject_type="church",
             subject_id="subject-1"):
    return classify_identity(subject_id, subject_type, value,
                             reference_value if reference_value is not None else reference(),
                             corpus)


# ----- C0 -------------------------------------------------------------------------

def test_c0_match_is_auto_accept():
    decision = classify(result(verdict="match", address_matches=True, phone_matches=True))
    assert decision.disposition == "auto_accept"
    assert decision.conflict_class == "none"
    assert decision.muse_priority is None and decision.allow_extraction


# ----- C1 -------------------------------------------------------------------------

def test_c1_shared_denomination_site():
    corpus = build_corpus_index([ref(f"church-{n}", website="https://denom.example")
                                 for n in range(10)])
    decision = classify(result(verdict="match", address_matches=True, phone_matches=True),
                        reference(website="https://denom.example"), corpus)
    assert decision.disposition == "auto_reject"
    assert decision.conflict_class == NON_CONGREGATION_SITE
    assert decision.reason == "shared_denomination_site" and not decision.allow_extraction


@pytest.mark.parametrize("website,reason", [
    ("https://city.gov/parks", "gov_or_mil_site"),
    ("https://base.mil/x", "gov_or_mil_site"),
    ("https://churchfinder.com/church/x", "directory_host"),
    ("https://www.oursweb.net/x", "directory_host"),
    ("https://www.facebook.com/examplechurch", "facebook_in_website"),
])
def test_c1_deterministic_non_congregation_sites(website, reason):
    decision = classify(result(verdict="match", address_matches=True, phone_matches=True),
                        reference(website=website))
    assert decision.conflict_class == NON_CONGREGATION_SITE
    assert decision.disposition == "auto_reject" and decision.reason == reason


# ----- C2 / priority P1 -----------------------------------------------------------

def test_c2_two_channel_contradiction_is_p1():
    decision = classify(result(verdict="conflict", address_matches=False, phone_matches=False,
                               reason="address_and_phone_contradict",
                               observed_address_count=1, observed_phone_count=1,
                               observed_address_keys=(OTHER,),
                               observed_phone_hashes=(phone_key("650-555-0199"),)))
    assert decision.conflict_class == TWO_CHANNEL_CONTRADICTION
    assert decision.disposition == "muse_review"
    assert decision.muse_priority == "P1" and not decision.allow_extraction


# ----- C3 -------------------------------------------------------------------------

def test_c3_other_state_only():
    decision = classify(result(address_matches=None, phone_matches=None,
                               observed_states=("NY",), name_bound=False))
    assert decision.conflict_class == CROSS_STATE_OR_COUNTRY_MISMATCH
    assert decision.reason == "other_state_only"
    assert decision.muse_priority == "P2" and not decision.allow_extraction


def test_c3_foreign_postcode_only():
    decision = classify(result(observed_foreign_postcode=True, name_bound=False))
    assert decision.reason == "foreign_postcode_only"
    assert decision.muse_priority == "P2"


def test_c3_cross_host_unrelated_redirect():
    decision = classify(result(source_url="https://other.example/page", name_bound=False))
    assert decision.reason == "cross_host_unrelated_redirect"
    assert decision.muse_priority == "P2"


# ----- C4a ------------------------------------------------------------------------

def test_c4a_small_shared_cluster_is_p2():
    corpus = build_corpus_index([ref(f"church-{n}", website="https://shared.example")
                                 for n in range(3)])
    decision = classify(result(name_bound=False, source_url="https://shared.example/contact"),
                        reference(website="https://shared.example"), corpus)
    assert decision.conflict_class == MULTI_CHURCH_COLLISION
    assert decision.collision_kind == "shared_site_small_cluster"
    assert decision.muse_priority == "P2" and not decision.allow_extraction


def test_c4a_not_triggered_when_campus_scope_and_contact_match():
    website = "https://shared.example/grace-campus/"
    campus = reference(name="Grace Campus Church", website=website)
    corpus = build_corpus_index([{"subject_id": "campus", **campus},
                                 ref("sibling", website="https://shared.example/other-campus/")])
    decision = classify(result(verdict="match", address_matches=True, phone_matches=None,
                               name_bound=True, source_url=website), campus, corpus)
    assert decision.disposition == "auto_accept"
    assert decision.conflict_class == "none"


# ----- C4b ------------------------------------------------------------------------

def _other_subject_corpus() -> object:
    return build_corpus_index([
        ref("current"),
        ref("other-1", name="Other Church",
            address={"streetAddress": "500 5th Avenue", "addressLocality": "Other Town"},
            phone="+1 (650) 555-0199"),
    ])


def test_c4b_address_matches_other_subject_is_p1():
    decision = classify(result(address_matches=False, observed_address_count=1,
                               observed_states=("CA",), observed_address_keys=(OTHER,)),
                        corpus=_other_subject_corpus(), subject_id="current")
    assert decision.conflict_class == MULTI_CHURCH_COLLISION
    assert decision.collision_kind == "matches_other_subject"
    assert decision.matched_other_subject_ids == ("other-1",)
    assert decision.muse_priority == "P1" and not decision.allow_extraction


def test_c4b_phone_matches_other_subject_is_p1():
    decision = classify(result(phone_matches=False, observed_phone_count=1,
                               observed_phone_hashes=(phone_key("650-555-0199"),)),
                        corpus=_other_subject_corpus(), subject_id="current")
    assert decision.collision_kind == "matches_other_subject"
    assert decision.matched_other_subject_ids == ("other-1",)
    assert decision.muse_priority == "P1"


def test_c4b_excludes_current_subject():
    corpus = build_corpus_index([ref("current")])
    decision = classify(result(address_matches=False, observed_address_count=1,
                               observed_address_keys=(MAIN,)), corpus=corpus,
                        subject_id="current")
    assert decision.conflict_class != MULTI_CHURCH_COLLISION
    assert decision.reason == "single_channel_mismatch"


def test_c4b_not_triggered_when_current_record_matches():
    decision = classify(result(verdict="match", address_matches=True,
                               observed_address_keys=(OTHER,)),
                        corpus=_other_subject_corpus())
    assert decision.disposition == "auto_accept"
    assert decision.conflict_class == "none"


# ----- C5 -------------------------------------------------------------------------

def test_c5a_single_channel_is_not_muse():
    decision = classify(result(address_matches=False, observed_address_count=1,
                               observed_address_keys=(OTHER,)))
    assert decision.conflict_class == MIXED_OR_SELF_CONTRADICTORY
    assert decision.reason == "single_channel_mismatch"
    assert decision.disposition == "discard"
    assert decision.muse_priority is None and decision.allow_extraction


def test_c5b_multi_campus_no_match_is_p3():
    decision = classify(result(observed_address_count=2, observed_address_keys=(OTHER,),
                               name_bound=True))
    assert decision.conflict_class == MIXED_OR_SELF_CONTRADICTORY
    assert decision.reason == "multi_campus_ambiguous"
    assert decision.needs_campus_binding is True
    assert decision.muse_priority == "P3" and not decision.allow_extraction


def test_c5b_multi_campus_with_match_is_discarded():
    decision = classify(result(observed_address_count=2,
                               observed_address_keys=(MAIN, OTHER), name_bound=True))
    assert decision.disposition == "discard"
    assert decision.needs_campus_binding is True
    assert decision.muse_priority is None and decision.allow_extraction


def test_c5b_bounded_campus_scope_is_not_multi_campus():
    website = "https://example.org/grace-campus/"
    campus = reference(name="Grace Campus Church", website=website)
    decision = classify(result(observed_address_count=2, observed_address_keys=(OTHER,),
                               name_bound=True, source_url=website), campus)
    assert decision.conflict_class != MIXED_OR_SELF_CONTRADICTORY


def test_c5c_name_mismatch_contact_match_is_p3():
    decision = classify(result(address_matches=True, name_bound=False,
                               observed_address_count=1))
    assert decision.conflict_class == MIXED_OR_SELF_CONTRADICTORY
    assert decision.reason == "name_mismatch_contact_match"
    assert decision.muse_priority == "P3" and not decision.allow_extraction


# ----- C6 / C7 --------------------------------------------------------------------

@pytest.mark.parametrize("source_reason,expected", [
    ("missing_comparable_fields", "missing_reference_fields"),
    ("no_page_contact_evidence", "no_page_contact_evidence"),
    ("unreadable_html", "unreadable_html"),
])
def test_c6_no_comparable_is_discarded(source_reason, expected):
    decision = classify(result(reason=source_reason, address_matches=None, phone_matches=None))
    assert decision.conflict_class == NO_COMPARABLE
    assert decision.reason == expected
    assert decision.disposition == "discard" and decision.allow_extraction


def test_c7_missing_archive_is_counted_separately():
    decision = missing_archive_decision("candidate-7", "candidate")
    assert decision.conflict_class == UNARCHIVED_OR_INVALID
    assert decision.disposition == "discard" and decision.verdict == "unarchived"
    summary = RoutingDecision.public_summary([decision])
    assert summary["skipped_no_archive"] == 1
    assert summary["subjects"] == 1


# ----- corpus index ---------------------------------------------------------------

def test_corpus_index_normalizes_hosts_and_counts():
    corpus = build_corpus_index([
        ref("a", website="https://www.Example.org/x"),
        ref("b", website="https://example.org/y", phone="+1 (650) 555-0101"),
        ref("c", website="https://other.example",
            address={"streetAddress": "1 Other Way", "addressLocality": "Other Town"}),
    ])
    assert corpus.site_shared_by["example.org"] == 2
    assert corpus.subject_count == 3
    assert corpus.address_subjects[MAIN] == frozenset({"a", "b"})
    assert phone_key("650-555-0101") in corpus.phone_subjects


def test_corpus_index_rejects_duplicate_subject():
    with pytest.raises(ValueError):
        build_corpus_index([ref("a"), ref("a")])


def test_classify_rejects_bad_subject_type():
    with pytest.raises(ValueError):
        classify_identity("s", "organization", result(), reference())


# ----- privacy --------------------------------------------------------------------

def test_public_summary_leaks_no_private_identity():
    decisions = [
        classify(result(verdict="match", address_matches=True, phone_matches=True),
                 subject_type="candidate"),
        missing_archive_decision("private-subject-id", "church"),
    ]
    summary = json.dumps(RoutingDecision.public_summary(decisions))
    for private in ["private-subject-id", "Example Church", "650-555-0100", "6505550100",
                    "Main Street", "Example City", "example.org", "https://"]:
        assert private not in summary
    assert '"subjects": 2' in summary and '"skipped_no_archive": 1' in summary


def test_private_record_privacy_keeps_ids_but_no_phone():
    decision = classify(result(verdict="match", address_matches=True, phone_matches=True))
    record = decision.private_record()
    assert record["subject_id"] == "subject-1" and record["source_url"]
    text = json.dumps(record)
    for private in ["650-555-0100", "6505550100"]:
        assert private not in text


# ----- CLI ------------------------------------------------------------------------

def _page() -> str:
    return ("<html><body><h1>Example Church</h1>"
            "<footer>Example Church &middot; 23 Main Street, Example City CA "
            '&middot; <a href="tel:+1 650-555-0100">call</a></footer></body></html>')


def test_cli_routing_privacy_stdout_aggregate_private_file(tmp_path, capsys):
    from scripts.check_website_identity import main

    (tmp_path / "page.html").write_text(_page())
    manifest = tmp_path / "input.jsonl"
    manifest.write_text(json.dumps({
        "subject_id": "private-subject", "subject_type": "candidate",
        "reference": reference(),
        "html_path": "page.html", "source_url": "https://example.org/contact",
        "fetched_at": FETCHED,
    }))
    output = tmp_path / "report.jsonl"
    routing = tmp_path / "routing.jsonl"
    args = ["--input", str(manifest), "--output", str(output), "--routing-output", str(routing)]
    assert main(args) == 0
    stdout = capsys.readouterr().out
    parsed = json.loads(stdout)
    assert parsed["subjects"] == 1 and parsed["match"] == 1
    assert parsed["routing"]["disposition"]["auto_accept"] == 1
    for private in ["private-subject", "Example Church", "650-555-0100", "6505550100",
                    str(output), str(routing)]:
        assert private not in stdout
    rows = [json.loads(line) for line in routing.read_text().splitlines()]
    assert rows[0]["subject_id"] == "private-subject"
    assert rows[0]["subject_type"] == "candidate"
    assert rows[0]["disposition"] == "auto_accept"
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(routing).st_mode) == 0o600
    before = (output.read_bytes(), routing.read_bytes())
    assert main(args) == 1
    error = capsys.readouterr().err
    assert error and "Traceback" not in error
    assert (output.read_bytes(), routing.read_bytes()) == before


def test_cli_error_leaks_no_private_fields(tmp_path, capsys):
    from scripts.check_website_identity import main

    (tmp_path / "page.html").write_text(_page())
    manifest = tmp_path / "input.jsonl"
    manifest.write_text(json.dumps({
        "subject_id": "private-subject", "reference": reference(),
        "pages": [
            {"html_path": "page.html", "source_url": "https://example.org/", "fetched_at": FETCHED},
            {"html_path": "missing.html", "source_url": "https://example.org/contact",
             "fetched_at": FETCHED},
        ]}))
    output = tmp_path / "report.jsonl"
    routing = tmp_path / "routing.jsonl"
    assert main(["--input", str(manifest), "--output", str(output),
                 "--routing-output", str(routing)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    for private in ["private-subject", "missing.html", "Example Church", "650-555-0100",
                    "example.org", str(output), str(routing)]:
        assert private not in captured.err
    assert not output.exists() and not routing.exists()


def test_cli_without_routing_output_stays_unchanged(tmp_path, capsys):
    from scripts.check_website_identity import main

    (tmp_path / "page.html").write_text(_page())
    manifest = tmp_path / "input.jsonl"
    manifest.write_text(json.dumps({
        "subject_id": "candidate-1", "reference": reference(),
        "html_path": "page.html", "source_url": "https://example.org/contact",
        "fetched_at": FETCHED,
    }))
    output = tmp_path / "report.jsonl"
    assert main(["--input", str(manifest), "--output", str(output)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "subjects": 1, "match": 1, "conflict": 0, "no_comparable": 0}


# ----- recorded redirects, same-church candidates, multi-address sites -----------

def test_c3_redirect_bound_destination_is_not_a_conflict():
    decision = classify(result(verdict="match", address_matches=True, phone_matches=True,
                               source_url="https://newname.test/", name_bound=True))
    assert decision.conflict_class == "none"
    assert decision.disposition == "auto_accept"


def test_c3_redirect_bound_but_no_contacts_is_not_a_conflict():
    decision = classify(result(source_url="https://newname.test/", name_bound=True))
    assert decision.conflict_class != CROSS_STATE_OR_COUNTRY_MISMATCH


def test_c3_redirect_bound_with_contradicting_channel_is_flagged():
    decision = classify(result(source_url="https://newname.test/", name_bound=True,
                               address_matches=False, observed_address_count=1,
                               observed_address_keys=(OTHER,), observed_states=("CA",)))
    assert decision.conflict_class == CROSS_STATE_OR_COUNTRY_MISMATCH
    assert decision.reason == "cross_host_unrelated_redirect"


def _candidate_ref(subject_id: str, **overrides) -> dict:
    return {**ref(subject_id, **overrides), "subject_type": "candidate"}


def test_corpus_counts_same_church_candidate_rows_once():
    corpus = build_corpus_index([
        _candidate_ref("cand-a", website="https://dup.example", address={"streetAddress": ""}),
        _candidate_ref("cand-b", website="https://www.dup.example/", phone="650.555.0100"),
    ])
    assert corpus.site_shared_by["dup.example"] == 1
    assert corpus.subject_count == 2


def test_corpus_same_church_rule_is_transitive_and_needs_contact():
    corpus = build_corpus_index([
        _candidate_ref("a", website="https://t.example", address={"streetAddress": ""}),
        _candidate_ref("b", website="https://t.example", phone=""),
        _candidate_ref("c", website="https://t.example"),
        _candidate_ref("d", website="https://n.example", phone="", address={"streetAddress": ""}),
        _candidate_ref("e", website="https://n.example", phone="", address={"streetAddress": ""}),
    ])
    assert corpus.site_shared_by["t.example"] == 1  # a~c by phone, b~c by street
    assert corpus.site_shared_by["n.example"] == 2  # same name, no shared contact


def test_corpus_different_name_or_directory_rows_still_count():
    corpus = build_corpus_index([
        _candidate_ref("cand-a", website="https://s.example"),
        _candidate_ref("cand-b", name="Other Fellowship", website="https://s.example"),
        ref("dir-1", website="https://s.example"),
        ref("dir-2", website="https://s.example"),
    ])
    assert corpus.site_shared_by["s.example"] == 4


def test_c4a_same_church_duplicate_candidate_is_not_a_shared_site():
    corpus = build_corpus_index([
        _candidate_ref("cand-a", website="https://dup.example"),
        _candidate_ref("cand-b", website="https://dup.example"),
    ])
    decision = classify(result(source_url="https://dup.example/"),
                        reference(website="https://dup.example"), corpus,
                        subject_type="candidate", subject_id="cand-a")
    assert decision.conflict_class != MULTI_CHURCH_COLLISION
    assert decision.site_shared_by == 1


def test_c4a_multi_address_site_listing_this_street_is_bound():
    corpus = build_corpus_index([
        _candidate_ref("campus-1", website="https://multi.example"),
        _candidate_ref("campus-2", website="https://multi.example",
                       address={"streetAddress": "500 5th Avenue", "addressLocality": "Other Town"},
                       phone="+1 (650) 555-0199"),
    ])
    decision = classify(result(source_url="https://multi.example/", observed_address_count=2,
                               observed_address_keys=(MAIN, OTHER), name_bound=True),
                        reference(website="https://multi.example"), corpus,
                        subject_type="candidate", subject_id="campus-1")
    assert decision.conflict_class != MULTI_CHURCH_COLLISION
    # Owner Q1=B still routes a shared multi-campus site to C5b review.
    assert decision.reason == "multi_campus_ambiguous"


def test_c4a_multi_address_site_without_this_street_stays_c4a():
    corpus = build_corpus_index([
        _candidate_ref("campus-1", website="https://multi.example"),
        _candidate_ref("campus-2", name="Other Fellowship", website="https://multi.example"),
    ])
    decision = classify(result(source_url="https://multi.example/", observed_address_count=2,
                               observed_address_keys=(OTHER, street_key("9 Elm Street")),
                               name_bound=True),
                        reference(website="https://multi.example"), corpus,
                        subject_type="candidate", subject_id="campus-1")
    assert decision.collision_kind == "shared_site_small_cluster"


# ----- campus clusters and non-HTML documents (identity.v3) ----------------------

def test_campus_cluster_routes_to_c5b_not_c4a():
    corpus = build_corpus_index([
        {**ref("dublin", name="Brave Church - Dublin Campus", website="https://brave.test/",
               address={"addressLocality": "Dublin"}), "subject_type": "candidate"},
        {**ref("ramon", name="Brave Church - San Ramon Campus", website="https://brave.test/",
               address={"streetAddress": "500 5th Avenue", "addressLocality": "San Ramon"},
               phone="+1 (650) 555-0199"), "subject_type": "candidate"},
    ])
    campus = reference(name="Brave Church - Dublin Campus", website="https://brave.test/",
                       address={"addressLocality": "Dublin"})
    decision = classify(result(source_url="https://brave.test/", name_bound=True), campus, corpus,
                        subject_type="candidate", subject_id="dublin")
    assert decision.conflict_class == MIXED_OR_SELF_CONTRADICTORY
    assert decision.reason == "multi_campus_ambiguous"
    assert decision.needs_campus_binding is True
    assert decision.muse_priority == "P3"


def test_different_organisations_on_one_host_stay_c4a():
    corpus = build_corpus_index([
        {**ref("a", name="Brave Church - Dublin Campus", website="https://brave.test/",
               address={"addressLocality": "Dublin"}), "subject_type": "candidate"},
        ref("dir-1", name="Harbor Fellowship", website="https://brave.test/",
            address={"streetAddress": "500 5th Avenue"}),
    ])
    campus = reference(name="Brave Church - Dublin Campus", website="https://brave.test/",
                       address={"addressLocality": "Dublin"})
    decision = classify(result(source_url="https://brave.test/", name_bound=True), campus, corpus,
                        subject_type="candidate", subject_id="a")
    assert decision.collision_kind == "shared_site_small_cluster"


def test_corpus_records_organisation_keys_per_host():
    corpus = build_corpus_index([
        ref("a", name="Saddleback Church Anaheim", website="https://sb.test/a",
            address={"addressLocality": "Anaheim"}),
        ref("b", name="Saddleback Church — Irvine South Campus", website="https://sb.test/b",
            address={"addressLocality": "Irvine"}),
    ])
    assert len(corpus.host_org_keys["sb.test"]) == 1


def test_non_html_document_redirect_is_c6_not_c3():
    decision = classify(result(source_url="https://cdn.other.test/file.pdf", name_bound=False,
                               reason="non_html_document", verdict="no_comparable",
                               evidence_source="none"))
    assert decision.conflict_class == NO_COMPARABLE
    assert decision.reason == "non_html_document"
    assert decision.disposition == "discard"
