"""Programs stage checks that need no database: page text, verbatim excerpt
location, and the rules that drop or blank what the page does not state.

The model's answers here are written by hand to be wrong in the ways the plan
names (wrong campus, stale event, unsupported claim, invented ages, a college
group called youth); a real model is never called.
"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timezone

import pytest

from backend.scrapers_v2 import programs as mod
from backend.scrapers_v2.extract import ExtractionError, TransientExtractionError
from backend.scrapers_v2.programs import Page, check_programs, locate, page_text
from backend.scrapers_v2.r2 import R2Error, R2NotFound

KIDS_HTML = b"""<html><head><script>var nav = 'Nursery';</script><style>.k{}</style></head><body>
<nav><a href="/kids">Kids</a> <a href="/youth">Youth</a></nav>
<h2>Little Lambs Nursery</h2>
<p>Our nursery is open during both services for infants through age 3.</p>
<h2>Kids Church</h2>
<p>Kids Church for kindergarten through 5th grade meets during the 10:30 service.</p>
<h2>Kids Ministry</h2>
<p>Our Kids Ministry helps every child know Jesus and make friends.</p>
<h2>Youth Group</h2>
<p>Students in grades 6&#8211;12 meet Wednesdays at 7pm in the Youth Room.</p>
<h2>College &amp; Young Adults</h2>
<p>College students and young adults gather Thursdays at 7:30pm for dinner.</p>
<h2>VBS</h2>
<p>Vacation Bible School 2024 runs June 10-14 for ages 4 to 11.</p>
<h2>North Campus Kids</h2>
<p>At our Riverside campus, kids in grades 1-5 meet Sundays at 9am.</p>
<footer>Grace Church &middot; 123 Main St, Fresno CA &middot; Nursery available</footer>
</body></html>"""

PRESCHOOL_HTML = b"""<html><body>
<h1>Grace Early Learning Center</h1>
<p>Grace Preschool serves children ages 2-5, Monday through Friday, 7am-6pm. Now enrolling for fall.</p>
<p>Mother's Day Out for toddlers meets Tuesdays and Thursdays.</p>
</body></html>"""

WHEN = datetime(2026, 11, 3, 18, tzinfo=timezone.utc)
CHURCH = {"church_id": 7, "name": "Grace Church", "city": "Fresno", "address": "123 Main St"}


def _page(n: int, raw: bytes, kind: str = "kids") -> Page:
    return Page(artifact_id=100 + n, kind=kind, url=f"https://grace.example.org/{kind}",
                r2_key=f"raw_html/7/2026-11-03/{n}.html", content_hash=f"h{n}", fetched_at=WHEN,
                raw_sha256=hashlib.sha256(raw).hexdigest(), text=page_text(raw))


PAGES = [_page(1, KIDS_HTML), _page(2, PRESCHOOL_HTML, "childcare")]


def _one(item: dict, pages=PAGES):
    checked = check_programs({"programs": [item]}, pages, CHURCH)
    return (checked.programs[0] if checked.programs else None), checked.dropped


# ----- page text and excerpt location ------------------------------------------------

def test_page_text_keeps_footer_and_nav_but_not_scripts():
    text = page_text(KIDS_HTML)
    assert "Nursery available" in text            # footer
    assert "Kids Youth" in text or "Kids\nYouth" in text  # nav
    assert "var nav" not in text and ".k{}" not in text
    assert "grades 6-12" in text                    # en dash entity normalized


def test_page_text_survives_characters_xml_forbids():
    # Seen in the production archive (2026-11-23 dry run): a form feed or NUL in
    # a page made lxml raise and stopped the whole batch.
    raw = b"<html><body><p>Nursery\x0cfor infants\x00 and\x0btoddlers</p><div>Kids\x1fChurch</div></body></html>"
    text = page_text(raw)
    assert text == "Nursery for infants and toddlers\nKids Church"


def test_locate_is_exact_unique_and_offsets_are_ours():
    text = PAGES[0].text
    quote = "Our nursery is open during both services for infants through age 3."
    start, end = locate(quote, text)
    assert text[start:end] == quote
    # Curly quotes, en dashes and spacing are normalized on both sides.
    assert locate("Students in grades 6–12  meet Wednesdays", text) != None
    # Case differs: still found once.
    assert locate("our NURSERY is open during both services", text) not in (None, "ambiguous")
    assert locate("Kids", text) == "ambiguous"
    assert locate("Our nursery is open on Saturdays", text) is None


# ----- what survives ------------------------------------------------------------------

def test_supported_program_keeps_bands_type_and_stated_fields():
    p, dropped = _one({"category": "program", "page": 1, "excerpt": "Our nursery is open during both services for infants through age 3.",
                       "name": "nursery", "type": "during_service", "age_bands": ["preschool"],
                       "ages_stated": "infants through age 3", "schedule_stated": "during both services"})
    assert dropped == {}
    assert p["program_type"] == "during_service"
    assert p["age_bands"] == ["preschool"]
    assert p["ages_stated"] == "infants through age 3"
    assert p["source_url"] == "https://grace.example.org/kids"
    assert PAGES[0].text[p["excerpt_start"]:p["excerpt_end"]] == p["excerpt"]
    assert p["raw_sha256"] == hashlib.sha256(KIDS_HTML).hexdigest()
    assert p["text_sha256"] == hashlib.sha256(PAGES[0].text.encode()).hexdigest()
    assert p["page_fetched_at"] == WHEN


def test_kids_without_ages_keeps_no_band():
    # The model guesses "children"; the page states no ages or grades.
    p, _ = _one({"category": "program", "page": 1, "excerpt": "Our Kids Ministry helps every child know Jesus and make friends.",
                 "name": "Kids Ministry", "type": "during_service", "age_bands": ["children", "preschool"]})
    assert p["age_bands"] == []
    assert p["program_type"] is None   # nothing says when it meets


def test_college_group_is_young_adult_never_youth():
    p, _ = _one({"category": "program", "page": 1, "excerpt": "College students and young adults gather Thursdays at 7:30pm for dinner.",
                 "name": "College students and young adults", "type": "other",
                 "age_bands": ["youth", "young_adult"], "schedule_stated": "Thursdays at 7:30pm"})
    assert p["age_bands"] == ["young_adult"]
    assert p["program_type"] == "other"


def test_explicit_grades_add_their_band_even_if_the_model_left_it_out():
    p, _ = _one({"category": "program", "page": 1, "excerpt": "Students in grades 6-12 meet Wednesdays at 7pm in the Youth Room.",
                 "name": "Students", "type": "other", "age_bands": [], "ages_stated": "grades 6-12"})
    assert p["age_bands"] == ["youth"]


def test_weekday_preschool_is_weekday_care_and_sunday_claims_are_dropped():
    p, _ = _one({"category": "program", "page": 2, "excerpt": "Grace Preschool serves children ages 2-5, Monday through Friday, 7am-6pm.",
                 "name": "Grace Preschool", "type": "weekday_care", "age_bands": ["preschool", "children"],
                 "ages_stated": "ages 2-5", "schedule_stated": "Monday through Friday, 7am-6pm"})
    assert p["program_type"] == "weekday_care"
    assert p["age_bands"] == ["preschool"]  # "ages 2-5" is before kindergarten: not a K-5 claim
    # The same preschool claimed as during-service care has no words for it.
    p, _ = _one({"category": "program", "page": 2, "excerpt": "Grace Preschool serves children ages 2-5, Monday through Friday, 7am-6pm.",
                 "name": "Grace Preschool", "type": "during_service", "age_bands": ["preschool"]})
    assert p["program_type"] is None


def test_unsupported_wrong_page_stale_and_other_campus_are_dropped():
    cases = [
        ({"category": "program", "page": 1, "excerpt": "Our nursery is open on Saturdays for infants and toddlers."}, "not_found"),
        ({"category": "program", "page": 2, "excerpt": "Our nursery is open during both services for infants through age 3."}, "not_found"),
        ({"category": "program", "page": 9, "excerpt": "Our nursery is open during both services for infants through age 3."}, "bad_page"),
        ({"category": "program", "page": 1, "excerpt": "Kids"}, "too_short"),
        ({"category": "program", "page": 1, "excerpt": "Vacation Bible School 2024 runs June 10-14 for ages 4 to 11."}, "stale"),
        ({"category": "program", "page": 1, "excerpt": "At our Riverside campus, kids in grades 1-5 meet Sundays at 9am.",
          "campus_stated": "Riverside campus"}, "other_campus"),
        ({"category": "program", "page": 1, "excerpt": "Grace Church · 123 Main St, Fresno CA · Nursery available"}, None),
    ]
    for item, reason in cases:
        p, dropped = _one(item)
        if reason is None:
            assert p is not None and dropped == {}, item
        else:
            assert p is None and dropped == {reason: 1}, (item, dropped)


def test_stated_fields_outside_the_excerpt_are_blanked():
    p, _ = _one({"category": "program", "page": 1, "excerpt": "Our nursery is open during both services for infants through age 3.",
                 "name": "Little Lambs Nursery", "ages_stated": "0-36 months", "schedule_stated": "Sundays 9am"})
    assert (p["name_stated"], p["ages_stated"], p["schedule_stated"]) == (None, None, None)
    assert p["age_bands"] == []  # no proposed band, and "0-36 months" is not on the page


def test_adult_only_and_malformed_answers_are_dropped():
    checked = check_programs({"programs": [
        {"category": "program", "page": 1, "excerpt": "Our nursery is open during both services for infants through age 3.", "type": "bogus",
         "age_bands": "preschool"},
        "not a dict",
    ]}, PAGES, CHURCH)
    assert len(checked.programs) == 1
    assert checked.programs[0]["program_type"] is None and checked.programs[0]["age_bands"] == []
    assert checked.dropped == {"bad_shape": 1}
    assert check_programs({"programs": "none"}, PAGES, CHURCH).dropped == {"bad_shape": 1}
    assert check_programs({"programs": []}, PAGES, CHURCH).programs == []
    text = page_text(b"<p>Women's Bible Study meets Tuesdays at 10am in the fellowship hall.</p>")
    adult = Page(1, "homepage", "https://grace.example.org/", "k", None, WHEN, "x", text)
    checked = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": "Women's Bible Study meets Tuesdays at 10am"}]},
                             [adult], CHURCH)
    assert checked.programs == [] and checked.dropped == {"not_kids": 1}


def test_repeated_program_is_kept_once():
    item = {"category": "program", "page": 1, "excerpt": "Our nursery is open during both services for infants through age 3.",
            "name": "nursery", "type": "during_service", "age_bands": ["preschool"]}
    checked = check_programs({"programs": [item, dict(item)]}, PAGES, CHURCH)
    assert len(checked.programs) == 1 and checked.dropped == {"duplicate": 1}


# ----- one church end to end, with fakes -------------------------------------------

class _R2:
    def __init__(self, objects, fail=()):
        self.objects, self.fail, self.reads = objects, set(fail), 0

    def get_html(self, key):
        self.reads += 1
        if key in self.fail:
            raise R2Error("throttled")
        if key not in self.objects:
            raise R2NotFound(key)
        return self.objects[key]


class _Repo:
    def __init__(self):
        self.records = []

    async def record_program_extraction(self, church_id, input_ids, **kw):
        self.records.append({"church_id": church_id, "input_ids": input_ids, **kw})


def _target(**objects):
    keys = list(objects)
    return {**CHURCH, "artifact_ids": [11, 10][: len(keys)], "kinds": ["kids", "homepage"][: len(keys)],
            "urls": [f"https://grace.example.org/{k}" for k in keys], "r2_keys": keys,
            "content_hashes": [None] * len(keys), "fetched_ats": [WHEN] * len(keys)}


def _run(target, r2, call):
    repo = _Repo()
    outcome = asyncio.run(mod.extract_programs_for_church(repo, r2, target, call=call))
    return outcome, repo.records


def test_pages_without_program_words_cost_no_model_call():
    calls = []

    async def call(*a, **k):
        calls.append(1)
        return {"programs": []}

    plain = b"<p>Grace Church, Fresno: Sunday worship at 10am. All are welcome. Parking behind the building.</p>"
    outcome, records = _run(_target(home=plain), _R2({"home": plain}), call)
    assert outcome == "no_program_text" and calls == []
    assert records[0]["status"] == "no_program_text" and records[0]["programs"] == []


def test_model_answer_is_checked_and_recorded_with_sorted_inputs():
    seen = {}

    async def call(text, **kw):
        seen.update(text=text, **kw)
        return {"programs": [
            {"category": "program", "page": 1, "excerpt": "Our nursery is open during both services for infants through age 3.",
             "type": "during_service", "age_bands": ["preschool"]},
            {"category": "program", "page": 1, "excerpt": "This sentence is not on the page about kids at all."},
        ]}

    outcome, records = _run(_target(kids=KIDS_HTML, home=b"<p>Welcome</p>"),
                            _R2({"kids": KIDS_HTML, "home": b"<p>Welcome</p>"}), call)
    assert outcome == "ok"
    assert seen["model"] == mod.MODEL and seen["system_prompt"] == mod.SYSTEM_PROMPT
    # Prompt v2: the church is named first, so the model can tell another congregation's page.
    assert seen["text"].startswith("=== CHURCH === Grace Church | Fresno, ")
    assert "\n\n=== PAGE 1 (kids) https://grace.example.org/kids ===\n" in seen["text"]
    assert "Welcome" not in seen["text"]  # a page without program words is not sent
    rec = records[0]
    assert rec["input_ids"] == [10, 11] and rec["status"] == "ok"
    assert len(rec["programs"]) == 1 and rec["dropped"] == {"not_found": 1}
    assert rec["extractor_version"] == mod.EXTRACTOR_VERSION and mod.PROMPT_VERSION in rec["extractor_version"]


def test_transient_failures_write_nothing_and_bad_answers_keep_old_programs():
    async def transient(*a, **k):
        raise TransientExtractionError("upstream-503")

    async def junk(*a, **k):
        raise ExtractionError("no JSON object")

    target, objects = _target(kids=KIDS_HTML), {"kids": KIDS_HTML}
    assert _run(target, _R2(objects), transient) == ("transient", [])
    assert _run(target, _R2(objects, fail={"kids"}), junk) == ("transient", [])
    outcome, records = _run(target, _R2(objects), junk)
    assert outcome == "error" and records[0]["programs"] is None


# ----- review of PR 81: campus identity, missing archives, malformed answers --------

SOUTH = "Grace Church South Campus offers kids in grades 1-5 a Sunday program."


def _campus_case(church, excerpt, campus=None):
    html = f"<html><body><p>{excerpt}</p></body></html>".encode()
    item = {"category": "program", "page": 1, "excerpt": excerpt, "type": "during_service", "age_bands": ["children"]}
    if campus:
        item["campus_stated"] = campus
    checked = check_programs({"programs": [item]}, [_page(1, html)], church)
    return checked.programs, checked.dropped


def test_shared_church_name_does_not_make_another_campus_ours():
    north = {**CHURCH, "name": "Grace Church North Campus"}
    south = {**CHURCH, "name": "Grace Church South Campus"}
    # Model named the campus, and when it left campus_stated empty: both dropped.
    assert _campus_case(north, SOUTH, "Grace Church South Campus") == ([], {"other_campus": 1})
    assert _campus_case(north, SOUTH) == ([], {"other_campus": 1})
    # The campus it is about keeps it.
    kept, dropped = _campus_case(south, SOUTH, "Grace Church South Campus")
    assert dropped == {} and kept[0]["campus_stated"] == "Grace Church South Campus"
    assert _campus_case(south, SOUTH)[1] == {}
    # A campus we cannot tie to this record is not kept either.
    assert _campus_case(CHURCH, "Our North Campus has a nursery for infants and toddlers on Sundays.")[1] \
        == {"other_campus": 1}
    # Named by this church's city: ours.
    assert _campus_case(CHURCH, "The Fresno Campus has a nursery for infants and toddlers on Sundays.")[1] == {}


def test_a_missing_archived_page_keeps_old_programs_and_costs_no_call():
    calls = []

    async def call(*a, **k):
        calls.append(1)
        return {"programs": []}

    # The only page is gone, and one of two pages is gone: neither is "no programs".
    for objects, keys in [({}, {"kids": KIDS_HTML}), ({"home": b"<p>Welcome</p>"},
                                                     {"kids": KIDS_HTML, "home": b"<p>Welcome</p>"})]:
        outcome, records = _run(_target(**keys), _R2(objects), call)
        assert outcome == "missing_archive" and calls == []
        assert records[0]["status"] == "error" and records[0]["programs"] is None
        assert records[0]["input_ids"] == []  # never the due set, so it is retried
        assert "missing" in records[0]["error_detail"]


def test_an_answer_of_the_wrong_shape_keeps_old_programs():
    for answer in [{"programs": "none"}, {}, {"result": []}, ["programs"], None]:
        async def call(*a, answer=answer, **k):
            return answer

        outcome, records = _run(_target(kids=KIDS_HTML), _R2({"kids": KIDS_HTML}), call)
        assert outcome == "error" and records[0]["programs"] is None, answer
        assert records[0]["status"] == "error" and records[0]["input_ids"] == [11]

    async def none_found(*a, **k):
        return {"programs": []}

    outcome, records = _run(_target(kids=KIDS_HTML), _R2({"kids": KIDS_HTML}), none_found)
    assert outcome == "ok" and records[0]["programs"] == []  # a well-formed "none" does clear


def test_dry_run_counts_missing_archives_apart():
    class Repo:
        async def due_for_program_extraction(self, limit, **pick):
            return [{**_target(kids=KIDS_HTML), "church_id": 1}, {**_target(gone=KIDS_HTML), "church_id": 2}]

    counts = asyncio.run(mod.run_program_batch(Repo(), _R2({"kids": KIDS_HTML}), limit=5, apply=False))
    assert (counts["would_call_model"], counts["missing_archive"], counts["no_program_text"]) == (1, 1, 0)


# ----- 2026-11-23 pilot: every kept program checked against its page ------------------


@pytest.fixture(autouse=True)
def _names_optional(monkeypatch, request):
    """Most cases below test one rule each with unnamed items; the named-only
    display rule (REQUIRE_NAME, pre-registered 2026-11-25) has its own tests."""
    if not request.node.name.startswith("test_named_only"):
        monkeypatch.setattr(mod, "REQUIRE_NAME", False)


# 13 programs were kept for 20 churches; 7 were wrong. Each case below is a
# synthetic page with the same shape as a real failure (or a real success that
# the fix must keep).

def _church(name, city="Fort Myers", address="", website="https://example.org/", shared=1, state="FL"):
    return {"church_id": 9, "name": name, "city": city, "state": state, "address": address,
            "website": website, "site_shared_by": shared}


def test_a_site_listed_by_many_records_is_not_this_congregations():
    # jw.org (39 records), lds.org: the denomination's site names every congregation's name words.
    church = _church("The Church of Jesus Christ of Latter-day Saints", city="Culiacan",
                     website="https://www.lds.org", shared=mod.SHARED_SITE_LIMIT)
    page = "The Church of Jesus Christ of Latter-day Saints, Culiacán. Classes for children, youth, and adults."
    assert not mod.site_is_this_church(church, [page])
    assert mod.site_is_this_church({**church, "site_shared_by": 1}, [page])  # only the share blocks it


def test_another_parish_with_a_shared_name_word_is_not_this_church():
    # Two "Saint Francis Xavier" records point at St. Francis de Sales's site.
    church = _church("Saint Francis Xavier Church", city="Miami", website="http://saintfrancisonthebeach.com/")
    page = "Catechesis at St. Francis de Sales, Miami Beach, for students in 1st - 12th grade."
    assert not mod.site_is_this_church(church, [page])
    assert mod.site_is_this_church(church, [page.replace("de Sales", "Xavier")])


def test_a_street_corroborates_a_name_word_but_never_stands_alone():
    church = _church("Annunciation of the Virgin Mary Greek Orthodox Church", address="Cypress Lake Drive")
    home = "Annunciation Greek Orthodox Church · 8210 Cypress Lake Drive · Fort Myers"
    assert mod.site_is_this_church(church, [home])                       # one name word + street
    guest = _church("The Porch", address="Main Road")
    host = "Manna Fellowship Church meets at 12 Main Road. Kids church every Sunday."
    assert not mod.site_is_this_church(guest, [host])                    # street alone: maybe a guest


def test_generic_names_need_the_city_and_short_forms_match():
    assert mod.site_is_this_church(_church("First United Methodist Church", city="Brownsville"),
                                   ["FUMC in Brownsville, TX"])
    assert not mod.site_is_this_church(_church("First United Methodist Church", city="Brownsville"),
                                       ["FUMC Harlingen"])
    assert mod.site_is_this_church(_church("Mount Pisgah AME Church"), ["Mt. Pisgah A.M.E."])
    assert mod.site_is_this_church(_church("Saint Johns Lutheran Church"), ["St. John Lutheran, Fort Myers"])
    # "John" alone is in 1.2% of church names: without the city it says nothing.
    assert not mod.site_is_this_church(_church("Saint Johns Lutheran Church"), ["St. John Lutheran"])
    # Only in the domain: a short word must start it.
    assert mod.site_is_this_church(_church("Ivy Memorial Baptist Church",
                                           website="http://www.ivymemorialbaptistchurch.com/"), ["Welcome"])
    # A Head Start page of a community agency listed as a church's website.
    assert not mod.site_is_this_church(
        _church("Plainview Church", city="Oklahoma City",
                website="https://www.caaofokc.org/services/children-youth/head-start/"),
        ["Head Start serves children ages 3-5 in Oklahoma City."])


def test_an_unconfirmed_site_costs_no_call_and_shows_nothing():
    calls = []

    async def call(*a, **k):
        calls.append(1)
        return {"programs": []}

    target = {**_target(kids=KIDS_HTML), "name": "Calvary Chapel Windsor", "site_shared_by": 1}
    outcome, records = _run(target, _R2({"kids": KIDS_HTML}), call)
    assert outcome == "unconfirmed_site" and calls == []
    assert records[0]["status"] == "unconfirmed_site" and records[0]["programs"] == []

    class Repo:
        async def due_for_program_extraction(self, limit, **pick):
            return [target]

    counts = asyncio.run(mod.run_program_batch(Repo(), _R2({"kids": KIDS_HTML}), limit=5, apply=False))
    assert (counts["unconfirmed_site"], counts["would_call_model"]) == (1, 0)


EVENTS_HTML = b"""<html><body>
<h2>Upcoming Events</h2>
<p>MAY</p><p>10</p><p>SUN</p>
<p>Mothers' Day</p><p>Sunday School</p><p>9:30 AM to 10:30 AM</p>
<p>Traditional Worship</p><p>11:00 AM to 12:00 PM</p>
<p>United Methodist Youth Fellowship</p><p>1:00 PM to 3:00 PM</p>
<h2>Service Times</h2>
<p>Sunday: 9:00 am Prayer Together &amp; Faith Kids. 10:00 am Worship Service &amp; Faith Kids</p>
<p>Wednesday: 6:30 pm Wednesdays in the Word, Faith Students Theology Class, Adventure Club (currently on summer break)</p>
<p>We have many ministries including Religious Education (for all ages), G.O.Y.A., HOPE/JOY, Young Adults, and College Campus Students.</p>
</body></html>"""


def _pilot(item):
    page = _page(1, EVENTS_HTML, "homepage")
    checked = check_programs({"programs": [{"category": "program", "page": 1, **item}]}, [page], CHURCH)
    return (checked.programs[0] if checked.programs else None), checked.dropped


def test_entries_of_a_dated_event_list_are_not_standing_programs():
    p, dropped = _pilot({"excerpt": "Mothers' Day\nSunday School\n9:30 AM to 10:30 AM", "name": "Sunday School"})
    assert p is None and dropped == {"dated_event": 1}
    # Further down the same day's list, the date is no longer next to it.
    p, dropped = _pilot({"excerpt": "United Methodist Youth Fellowship\n1:00 PM to 3:00 PM",
                         "name": "United Methodist Youth Fellowship"})
    assert p is None and dropped == {"dated_event": 1}
    # Below the next heading, the weekly schedule is not part of that event.
    p, dropped = _pilot({"excerpt": "Sunday: 9:00 am Prayer Together & Faith Kids", "name": "Faith Kids"})
    assert p is not None and dropped == {}
    text = page_text(b"<p>Join us May 10 for a picnic.</p><p>" + b"x " * 40 +
                     b"</p><p>Our nursery is open during both services for infants.</p>")
    start = text.index("Our nursery")
    assert not mod.is_dated(text, start, len(text))  # a date in an earlier sentence does not head it


def test_a_list_item_needs_its_own_kids_words_and_must_be_running():
    line = ("Wednesday: 6:30 pm Wednesdays in the Word, Faith Students Theology Class, "
            "Adventure Club (currently on summer break)")
    p, dropped = _pilot({"excerpt": line, "name": "Adventure Club"})
    assert p is None and dropped == {"not_kids": 1}  # "Students" belongs to the item before it
    p, dropped = _pilot({"excerpt": line, "name": "Faith Students Theology Class", "age_bands": ["youth"]})
    assert p is not None and p["age_bands"] == ["youth"]
    p, dropped = _pilot({"excerpt": line, "name": "Kids Adventure Club (currently on summer break)"})
    assert dropped in ({"not_kids": 1}, {"paused": 1})  # name not on the page, or paused
    paused = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": "Kids Club is currently on summer break until fall."}]},
                            [_page(1, b"<p>Kids Club is currently on summer break until fall.</p>")], CHURCH)
    assert paused.dropped == {"paused": 1}


def test_a_college_campus_ministry_is_not_another_campus():
    sentence = ("We have many ministries including Religious Education (for all ages), G.O.Y.A., HOPE/JOY, "
                "Young Adults, and College Campus Students.")
    p, dropped = _pilot({"excerpt": sentence, "name": "Religious Education"})
    assert p is not None and dropped == {}  # was other_campus
    p, _ = _pilot({"excerpt": sentence, "name": "College Campus Students", "age_bands": ["youth", "young_adult"],
                   "campus_stated": "College Campus"})
    assert p["age_bands"] == ["young_adult"] and p["campus_stated"] is None
    assert _pilot({"excerpt": sentence, "name": "G.O.Y.A."})[1] == {"not_kids": 1}  # no age word of its own


def test_stated_ages_belong_to_the_programs_own_list_item():
    # 2026-11-24 pilot, church 742: "all ages" was the list's, not these groups'.
    sentence = ("We have many ministries including Religious Education (for all ages), the Philoptochos Society, "
                "G.O.Y.A., HOPE/JOY, Dance Troupes, Choir, Altar Servers, Young Adults, and College Campus "
                "Students -- lots to share for all ages.")
    page = _page(1, f"<p>{sentence}</p>".encode(), "homepage")

    def ages(name):
        checked = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": sentence, "name": name,
                                                "ages_stated": "all ages"}]}, [page], CHURCH)
        return checked.programs[0]["ages_stated"]

    assert ages("Young Adults") is None
    assert ages("College Campus Students") is None
    assert ages("Religious Education") == "all ages"  # its own parenthesis
    # An aside opening with ages right after the name is still the program's.
    line = "Youth Group, grades 6-12, meets Wednesdays at 7 pm, Bible Study, ages 18 and up"
    assert mod.own_ages("Youth Group", "grades 6-12", line) == "grades 6-12"
    assert mod.own_ages("Youth Group", "ages 18 and up", line) is None
    assert mod.own_ages("Kids Club", "ages 4-10", "Kids Club (ages 4-10) - Sundays") == "ages 4-10"
    assert mod.own_ages(None, "ages 4-10", "Sundays, ages 4-10") == "ages 4-10"  # no name: whole excerpt


def test_identity_found_by_the_evaluation_sample():
    # Common words only: "Calvary" is in 1.2% of church names. A Calvary Chapel
    # site is not Calvary Lutheran's unless it shows that church's city or street.
    assert not mod.site_is_this_church(_church("Calvary Lutheran Church", city="Las Vegas"),
                                       ["Calvary Chapel Green Valley, Henderson"])
    assert mod.site_is_this_church(_church("Velocity Christian Church", city="Henrico"),
                                   ["Welcome to Velocity Church"])       # rare word: enough
    # Denominations written short on their own sites.
    assert mod.site_is_this_church(_church("Sherwood Forest Freewill Baptist Church", city="New Bern"),
                                   ["Sherwood Forest FWB"])
    assert mod.site_is_this_church(_church("Brethren in Christ Church", city="Manheim",
                                           website="https://manheimbic.org/"), ["Quest (Infant-4th)"])
    # Spelling and domains that join words.
    assert mod.site_is_this_church(_church("Our Saviors Lutheran Church", city="Long Beach"),
                                   ["Our Saviour's Lutheran Church"])
    assert mod.site_is_this_church(_church("Grace Way Church Austin", city="Austin",
                                           website="https://gracewayaustin.org/"), ["GracewayATX"])
    assert mod.site_is_this_church(_church("United Methodist Church", city="Le Roy",
                                           website="http://leroyum.org/"), ["Pine River Parish"])


# ----- 2026-11-24 random sample (seed eval-20261124): 38 of 236 programs wrong.
# Each case is shaped on a real wrong (or right) program from that sample.

def test_a_site_whose_every_address_is_in_another_state_is_another_church():
    abyssinian = _church("Abyssinian Baptist Church", city="Nashville", state="TN", website="https://www.abyssinian.org/")
    page = "Aby Kidz is our Children and Youth Ministry. Find us / 132 Odell Clark Place, / New York, NY 10030"
    assert not mod.site_is_this_church(abyssinian, [page])
    # A neighbouring town in the same state is fine: records often name one.
    naples = _church("C3 Church Naples", city="Pine Ridge", website="https://c3naples.org")
    assert mod.site_is_this_church(naples, ["C3 Church Naples, 1234 Main St, Naples, FL 34102"])
    assert mod.site_is_this_church({**abyssinian, "city": "New York", "state": "NY"}, [page])
    canada = _church("Good News Missionary Baptist Church", city="San Diego", state="CA",
                     website="http://goodnewschurch.com/")
    assert not mod.site_is_this_church(canada, ["Good News Church / 476 Clarke Road / London, ON N5V 2C7"])
    vbs = _church("Abyssinian Baptist Church", city="Nashville", state="TN")
    assert mod.site_is_this_church(vbs, ["Abyssinian Baptist Church. VBS 2026 for kids!"])  # not an address


def test_a_campus_path_reads_only_its_own_pages():
    creeks = {**_church("Chapel on the Creeks", city="Rogers", state="AR"),
              "website": "https://www.crosschurch.com/chapel-on-the-creeks/"}
    assert mod.in_site_scope(creeks, "https://www.crosschurch.com/chapel-on-the-creeks/kids")
    assert mod.in_site_scope(creeks, "https://crosschurch.com/chapel-on-the-creeks")
    assert not mod.in_site_scope(creeks, "https://www.crosschurch.com/pinnacle/ministries/")
    # A path that names nothing ("/home", a file) keeps the whole site.
    home = {**_church("Grace Church"), "website": "https://example.org/home"}
    assert mod.in_site_scope(home, "https://example.org/pages/plan-your-visit")
    asp = {**_church("West Houston Christadelphians", city="Houston"), "website": "http://www.theonehope.org/westhouston.asp"}
    assert mod.in_site_scope(asp, "http://www.theonehope.org/sunday-school.asp")

    target = {**creeks, "artifact_ids": [1, 2], "kinds": ["homepage", "kids"],
              "urls": ["https://www.crosschurch.com/chapel-on-the-creeks/", "https://www.crosschurch.com/pinnacle/ministries/"],
              "r2_keys": ["a", "b"], "content_hashes": ["h1", "h2"], "fetched_ats": [WHEN, WHEN]}

    class R2:
        def get_html(self, key):
            return b"<p>Cross Kids Preschool is the Preschool Ministry of Cross Church.</p>"

    got = mod._read_pages(R2(), target)
    assert [p.url for p in got.pages] == [target["urls"][0]] and got.out_of_scope == 1 and len(got.texts) == 1


LOCATIONS_HTML = b"""<html><body>
<p>11 Henzell Road, Caboolture QLD 4510</p><p>Caboolture</p><p>Sun 9:00am</p>
<p>A service with a family vibe. Kids Programs are available.</p>
<p>56 Hunter Street, Brassall QLD, 4305</p><p>Ipswich</p><p>Sun 9:00am</p>
<p>A service with a family vibe. Full Kids program is available during this service.</p>
<p>5657 McWhinney Blvd, Loveland, CO 80538</p><p>Loveland</p><p>Sun 8:00am</p>
<p>No Kids Ministry at this service. Sun 10:00am: Kids Church for ages 4-10 during the service.</p>
</body></html>"""


def test_on_a_page_of_locations_an_excerpt_belongs_to_the_address_above_it():
    loveland = _church("Citipointe Church", city="Loveland", address="McWhinney Boulevard", state="CO")
    page = _page(1, LOCATIONS_HTML, "homepage")
    ipswich = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": "Full Kids program is available during this service."}]},
                             [page], loveland)
    assert ipswich.programs == [] and ipswich.dropped == {"other_campus": 1}
    own = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": "Kids Church for ages 4-10 during the service."}]},
                         [page], loveland)
    assert len(own.programs) == 1


def _one_page(html, item, church=CHURCH):
    checked = check_programs({"programs": [{"category": "program", "page": 1, **item}]}, [_page(1, html)], church)
    return (checked.programs[0] if checked.programs else None), checked.dropped


def test_paused_inside_parentheses_and_a_date_on_the_next_line_are_caught():
    p, dropped = _one_page(b"<p>Sunday School (September - May): Suspended</p><p>Sunday Service: 10 AM</p>",
                           {"excerpt": "Sunday School (September - May): Suspended", "name": "Sunday School"})
    assert p is None and dropped == {"paused": 1}
    p, dropped = _one_page(b"<p>Upcoming Events</p><p>Missions Sunday School</p><p>Jun 7</p><p>9:30 am</p>",
                           {"excerpt": "Missions Sunday School\nJun 7\n9:30 am", "name": "Missions Sunday School"})
    assert p is None and dropped == {"dated_event": 1}
    p, _ = _one_page(b"<p>Kids Club meets Sundays at 9:30 am</p>", {"excerpt": "Kids Club meets Sundays at 9:30 am"})
    assert p is not None  # a time is not a date


def test_slogans_staff_titles_and_wishes_are_not_programs():
    p, dropped = _one_page(b"<p>From kids to seniors, Arlington Baptist has a place for people in every life stage.</p>",
                           {"excerpt": "From kids to seniors, Arlington Baptist has a place for people in every life stage."})
    assert p is None and dropped == {"not_a_program": 1}
    p, dropped = _one_page(b"<p>Bro. Anthony and Sis Murillo / Assistant Pastor &amp; Youth Pastors</p>",
                           {"excerpt": "Assistant Pastor & Youth Pastors", "name": "Youth Pastors"})
    assert p is None and dropped == {"not_a_program": 1}
    p, dropped = _one_page(b"<p>We would like to offer children's church, freeing families with kids to attend.</p>",
                           {"excerpt": "We would like to offer children's church, freeing families with kids to attend.",
                            "name": "children's church"})
    assert p is None and dropped == {"not_offered": 1}
    p, _ = _one_page(b"<p>Youth Group meets Wednesdays for middle and high school students.</p>",
                     {"excerpt": "Youth Group meets Wednesdays for middle and high school students.", "name": "Youth Group"})
    assert p is not None  # "Group", not a staff title


def test_sunday_school_before_or_after_the_service_is_not_during_it():
    before = "We have Sunday School classes for all ages on Sunday mornings before the morning worship service."
    p, _ = _one_page(f"<p>{before}</p>".encode(), {"excerpt": before, "name": "Sunday School", "type": "during_service"})
    assert p["program_type"] is None
    during = "Sunday School is for all youth (pre-K through 5th grade) and is at the same time as worship."
    p, _ = _one_page(f"<p>{during}</p>".encode(), {"excerpt": during, "name": "Sunday School", "type": "during_service"})
    assert p["program_type"] == "during_service"
    both = "Children's Church: during the 10:00 am worship service, after the children's sermon."
    p, _ = _one_page(f"<p>{both}</p>".encode(), {"excerpt": both, "name": "Children's Church", "type": "during_service"})
    assert p["program_type"] == "during_service"


def test_a_range_from_a_word_to_a_grade_covers_the_bands_between():
    assert mod.stated_age_bands("PreK-5th") == {"preschool", "children"}
    assert mod.stated_age_bands("Birth-5th Grade") == {"preschool", "children"}
    assert mod.stated_age_bands("infants through 6th grade") == {"preschool", "children", "youth"}
    assert mod.stated_age_bands("preschool through fifth grade") == {"preschool", "children"}
    assert mod.stated_age_bands("kindergarten through sixth grade") == {"children", "youth"}
    assert mod.stated_age_bands("K-5") == set()  # no grade word: could be anything


# ----- 2026-11-24 second sample (seed eval-20261124b): 51 of 273 wrong, mostly
# passages v1 listed despite "skip" instructions. Prompt v2 classifies them.

def test_only_passages_the_model_calls_a_program_are_kept():
    nursery = "Our nursery is open during both services for infants through age 3."
    page = _page(1, KIDS_HTML)
    for category in ("outreach", "adult", "ceremony", "advice", "volunteer_or_staff", "not_running",
                     "one_time_event", "other_location", "other"):
        checked = check_programs({"programs": [{"page": 1, "excerpt": nursery, "category": category}]}, [page], CHURCH)
        assert checked.programs == [] and checked.dropped == {f"category_{category}": 1}
    for category in (None, "bogus"):
        checked = check_programs({"programs": [{"page": 1, "excerpt": nursery, "category": category}]}, [page], CHURCH)
        assert checked.dropped == {"category_missing": 1}  # no free pass for an answer without the field


def test_postponed_on_hold_no_sunday_school_and_adult_names_are_dropped():
    p, dropped = _one_page(b"<p>Teens</p><p>Youth Aftershock: Grades 7-12</p><p>Temporary Postponement</p>",
                           {"excerpt": "Youth Aftershock: Grades 7-12\nTemporary Postponement", "name": "Youth Aftershock"})
    assert p is None and dropped == {"paused": 1}
    p, dropped = _one_page(b"<p>Kids in the Upper Room / After worship / Nursery available for parents / On Hold for Winter</p>",
                           {"excerpt": "Kids in the Upper Room / After worship / Nursery available for parents / On Hold for Winter",
                            "name": "Kids in the Upper Room"})
    assert p is None and dropped == {"paused": 1}
    p, dropped = _one_page(b"<p>There will be no children's Sunday school throughout the summer.</p>",
                           {"excerpt": "There will be no children's Sunday school throughout the summer.",
                            "name": "children's Sunday school"})
    assert p is None and dropped == {"not_offered": 1}
    p, dropped = _one_page(b"<p>Sundays @ 9:00 AM Adult Sunday School Class for kids' parents.</p>",
                           {"excerpt": "Sundays @ 9:00 AM Adult Sunday School Class for kids' parents.",
                            "name": "Adult Sunday School Class"})
    assert p is None and dropped == {"adult": 1}
    p, _ = _one_page(b"<p>Nursery provided during the service for infants and toddlers.</p>",
                     {"excerpt": "Nursery provided during the service for infants and toddlers.", "name": "Nursery"})
    assert p is not None  # "no" only counts when it negates the program


def test_the_model_is_told_which_church_it_is_reading():
    target = {"name": "Midway Church", "city": "Columbus", "state": "GA", "address": None}
    text = mod.model_input([_page(1, KIDS_HTML)], target)
    assert text.splitlines()[0] == "=== CHURCH === Midway Church | Columbus, GA | "


# ----- 2026-11-25 third sample (seed eval-20261124c): 24 of 252 wrong under v2.

def test_named_only_keeps_a_named_program_and_drops_an_unnamed_one():
    assert mod.REQUIRE_NAME is True
    page = _page(1, KIDS_HTML)
    nursery = "Our nursery is open during both services for infants through age 3."
    named = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": nursery, "name": "nursery"}]},
                           [page], CHURCH)
    assert len(named.programs) == 1
    unnamed = check_programs({"programs": [{"category": "program", "page": 1, "excerpt": nursery}]}, [page], CHURCH)
    assert unnamed.programs == [] and unnamed.dropped == {"unnamed": 1}
    stale = check_programs({"programs": [{"category": "program", "page": 1,
                                          "excerpt": "Vacation Bible School 2024 runs June 10-14 for ages 4 to 11."}]},
                           [page], CHURCH)
    assert stale.dropped == {"stale": 1}  # the other rules still report their own reason


def test_a_government_website_is_never_a_congregations_own():
    parks = _church("Hermitage Community Church", city="Nashville", state="TN",
                    website="https://www.nashville.gov/departments/parks/community-centers-and-recreation")
    assert not mod.site_is_this_church(parks, ["Hermitage Community Church, Nashville. Youth tennis clinics."])
    base = _church("Hermitage Community Church", city="Nashville", state="TN", website="https://hermitagecc.org/")
    assert mod.site_is_this_church(base, ["Hermitage Community Church, Nashville. Youth group Wednesdays."])


def test_coming_soon_without_a_meeting_time_is_not_offered():
    p, dropped = _one_page(b"<p>Youth Ministry / (Dates and time coming soon!) / Hillside Youth Group is about friendship with Jesus.</p>",
                           {"excerpt": "Youth Ministry / (Dates and time coming soon!) / Hillside Youth Group is about friendship with Jesus.",
                            "name": "Hillside Youth Group"})
    assert p is None and dropped == {"not_offered": 1}
    p, _ = _one_page(b"<p>Kids Church meets Sundays at 10am. New fall classes coming soon!</p>",
                     {"excerpt": "Kids Church meets Sundays at 10am. New fall classes coming soon!", "name": "Kids Church"})
    assert p is not None  # it meets now; only something new is coming


def test_v3_categories_are_dropped_by_name():
    page = _page(1, KIDS_HTML)
    nursery = "Our nursery is open during both services for infants through age 3."
    for category in ("form_or_newsletter", "testimonial"):
        checked = check_programs({"programs": [{"page": 1, "excerpt": nursery, "category": category, "name": "nursery"}]},
                                 [page], CHURCH)
        assert checked.dropped == {f"category_{category}": 1}


# ----- 2026-12-10 sample (seed eval-20261210e, 12 of 187 wrong) and rollout
# batches 13-15 (6 of 45 spot-checked wrong). Synthetic text for each class.

def _dropped_as(html: bytes, excerpt: str, name: str | None, reason: str):
    p, dropped = _one_page(html, {"excerpt": excerpt, "name": name})
    assert p is None and dropped == {reason: 1}, dropped


def _kept(html: bytes, excerpt: str, name: str | None):
    p, dropped = _one_page(html, {"excerpt": excerpt, "name": name})
    assert p is not None, dropped
    return p


def test_v4_prompt_keeps_v3_program_scope_and_names_the_new_classes():
    from backend.scrapers_v2.prompts import programs_v4 as v4
    assert mod.PROMPT_VERSION == v4.PROMPT_VERSION == "2026-12-10.programs.v4.1"
    assert mod.EXTRACTOR_VERSION.endswith("+checks.v8")
    program_rule = v4.SYSTEM_PROMPT.split('- "program":')[1].split('- "outreach":')[0]
    # Same scope as v3, so v4's wrong-program rate stays comparable.
    assert "confirmation or first communion classes" in program_rule
    assert "VBS (even one named with its year" in program_rule
    event_rule = v4.SYSTEM_PROMPT.split('- "one_time_event":')[1].split('- "other_location":')[0]
    assert "VBS is a \"program\"" in event_rule and "VBS 2026" not in event_rule
    adult_rule = v4.SYSTEM_PROMPT.split('- "adult":')[1].split('- "ceremony":')[0]
    assert "OCIA" in adult_rule
    for phrase in ("Kids Sunday", "altar servers", "catechist", "non-profit partners", "cry", "every other year"):
        assert phrase in v4.SYSTEM_PROMPT


def test_one_off_events_and_special_days_are_dropped():
    _dropped_as(b"<p>College Prep Day 2031: for high school seniors heading to college.</p>",
                "College Prep Day 2031: for high school seniors heading to college.", "College Prep Day 2031",
                "one_off_event")
    day = "Kid's Sunday celebrates the children of our parish; the day is a picture of hospitality."
    _dropped_as(f"<p>{day}</p>".encode(), day, "Kid's Sunday", "one_off_event")
    _dropped_as(b"<p>Learn more about the Spark Teen Summit for high school students.</p>",
                "Learn more about the Spark Teen Summit for high school students.", "Spark Teen Summit", "one_off_event")
    _dropped_as(b"<p>A Go Team Missions Trip lets older kids serve others far from home.</p>",
                "A Go Team Missions Trip lets older kids serve others far from home.", "Go Team Missions Trip",
                "one_off_event")
    _dropped_as(b"<p>Art Camps: calling all kids ages 8-10! We are hosting 5 day camps this summer.</p>",
                "Art Camps: calling all kids ages 8-10! We are hosting 5 day camps this summer.", "Art Camps",
                "one_off_event")


def test_recurring_special_days_and_sunday_school_names_are_kept():
    _kept(b"<p>Each second Sunday of the month is Youth Sunday, when our youth lead worship.</p>",
          "Each second Sunday of the month is Youth Sunday, when our youth lead worship.", "Youth Sunday")
    _kept(b"<p>Children's Sunday School meets at 9:30 am for grades 1-5.</p>",
          "Children's Sunday School meets at 9:30 am for grades 1-5.", "Children's Sunday School")
    _kept(b"<p>Youth Group meets every Wednesday this fall at 7pm for grades 6-12.</p>",
          "Youth Group meets every Wednesday this fall at 7pm for grades 6-12.", "Youth Group")


def test_confirmation_classes_stay_programs_but_biennial_and_adult_initiation_do_not():
    # Weekly confirmation and first communion classes stay programs, as in v3.
    _kept(b"<p>Confirmation classes for 8th grade youth meet Sundays at 10:15 am.</p>",
          "Confirmation classes for 8th grade youth meet Sundays at 10:15 am.", "Confirmation classes")
    _kept(b"<p>First Communion classes for 2nd grade children meet in the hall.</p>",
          "First Communion classes for 2nd grade children meet in the hall.", "First Communion classes")
    _kept(b"<p>K-8 Faith Formation &amp; First Communion meets Sundays at 10am.</p>",
          "K-8 Faith Formation & First Communion meets Sundays at 10am.", "K-8 Faith Formation & First Communion")
    # A class held every other year, said in the next sentence, is one occurrence.
    _dropped_as(b"<p>Confirmation helps 7th and 8th graders make a commitment to their faith. "
                b"Confirmation is held in the spring every other year.</p>",
                "Confirmation helps 7th and 8th graders make a commitment to their faith.", "Confirmation",
                "one_off_event")
    # The day that celebrates the rite.
    _dropped_as(b"<p>Confirmation Sunday is a great day: young people profess their faith.</p>",
                "Confirmation Sunday is a great day: young people profess their faith.", "Confirmation",
                "one_off_event")
    # Adult initiation is not a kids program; RCIA adapted for children is.
    _dropped_as(b"<p>The Rector teaches the Inquirer's Class for those seeking confirmation.</p>",
                "The Rector teaches the Inquirer's Class for those seeking confirmation.", "Inquirer's Class", "adult")
    _kept(b"<p>RCIA for Children: older children prepare for the sacraments on Sundays at 9am.</p>",
          "RCIA for Children: older children prepare for the sacraments on Sundays at 9am.", "RCIA for Children")


def test_serving_roles_and_recruiting_are_dropped():
    _dropped_as(b"<p>Altar servers assist the priest at Mass. Servers must be in the fourth grade or older.</p>",
                "Altar servers assist the priest at Mass. Servers must be in the fourth grade or older.", "Altar servers",
                "volunteer_role")
    _dropped_as(b"<p>Catechists of Faith Formation. Thinking of becoming a Catechist? Children need role models.</p>",
                "Catechists of Faith Formation. Thinking of becoming a Catechist? Children need role models.",
                "Catechists of Faith Formation", "volunteer_role")
    _dropped_as(b"<p>High schoolers learn leadership through the Day Camp Leaders Program for our kids.</p>",
                "High schoolers learn leadership through the Day Camp Leaders Program for our kids.",
                "Day Camp Leaders Program", "volunteer_role")
    _dropped_as(b"<p>Kids Ministry: thinking of becoming a Kids Ministry volunteer? Children need you.</p>",
                "Kids Ministry: thinking of becoming a Kids Ministry volunteer? Children need you.", "Kids Ministry",
                "volunteer_role")
    _kept(b"<p>Our children's choir sings monthly; kids in grades 1-5 rehearse Wednesdays.</p>",
          "Our children's choir sings monthly; kids in grades 1-5 rehearse Wednesdays.", "children's choir")


def test_outreach_gifts_and_partner_programs_are_dropped():
    _dropped_as(b"<p>Christmas Gifts: at Christmas we provide gifts for children birth to 16 in our town.</p>",
                "Christmas Gifts: at Christmas we provide gifts for children birth to 16 in our town.",
                "Christmas Gifts", "outreach")
    _dropped_as(b"<p>Our Partners</p><p>Bright Paths Youth Art Mentorship</p><p>Prayer Requests</p>",
                "Bright Paths Youth Art Mentorship", "Bright Paths Youth Art Mentorship", "partner_program")
    _dropped_as(b"<p>The Hilltop Kids Club is run by the Pine County Library for children ages 5-10.</p>",
                "The Hilltop Kids Club is run by the Pine County Library for children ages 5-10.", "Hilltop Kids Club",
                "partner_program")
    # Partnering with parents is the church's own program.
    _kept(b"<p>Kids at Grace partners with parents so kids will know Jesus, Sundays at 10am.</p>",
          "Kids at Grace partners with parents so kids will know Jesus, Sundays at 10am.", "Kids at Grace")
    # A partners heading further up does not reach a program under its own heading.
    _kept(b"<p>Our Partners</p><p>Food Bank</p><p>Youth Group</p><p>Youth Group meets Sundays at 6pm for grades 6-12.</p>",
          "Youth Group meets Sundays at 6pm for grades 6-12.", "Youth Group")


def test_rooms_and_figurative_children_are_not_programs():
    _dropped_as(b"<p>A cry room with an audio feed is available for children who need a break.</p>",
                "A cry room with an audio feed is available for children who need a break.", "cry room", "facility")
    _dropped_as(b"<p>Children of the Light Prayer Group meets every Thursday at 7:00PM.</p>",
                "Children of the Light Prayer Group meets every Thursday at 7:00PM.",
                "Children of the Light Prayer Group", "not_kids")


def test_new_rules_keep_their_near_misses():
    # An event word in the church's own name is the name.
    summit = {**CHURCH, "name": "Summit Church"}
    p, dropped = _one_page(b"<p>Birth - 4th Grade Summit Kids</p>", {"excerpt": "Birth - 4th Grade Summit Kids",
                                                                       "name": "Summit Kids"}, church=summit)
    assert p is not None, dropped
    # A rally that meets once a month recurs; a trip "each year" does not.
    _kept(b"<p>Our middle schoolers join the high school group once a month in a Synergy Rally.</p>",
          "Our middle schoolers join the high school group once a month in a Synergy Rally.", "Synergy Rally")
    _dropped_as(b"<p>Each year our teens grow in their faith through our youth mission trips.</p>",
                "Each year our teens grow in their faith through our youth mission trips.", "youth mission trips",
                "one_off_event")
    # "This year" describes a standing program's curriculum.
    _kept(b"<p>This year Rock Kids will go from Genesis to Revelation, learning the stories of the Bible.</p>",
          "This year Rock Kids will go from Genesis to Revelation, learning the stories of the Bible.", "Rock Kids")
    # Partnering with students and parents, or a program sponsored by the church body, is its own.
    _kept(b"<p>Hill Youth 6th-12th Grade: we partner with students and parents to grow in faith.</p>",
          "Hill Youth 6th-12th Grade: we partner with students and parents to grow in faith.", "Hill Youth")
    _kept(b"<p>Pathfinder Club is a scouting-type program sponsored by the Seventh-day Adventist Church for grades 5-12.</p>",
          "Pathfinder Club is a scouting-type program sponsored by the Seventh-day Adventist Church for grades 5-12.",
          "Pathfinder Club")
    # "Children of Mary" is a girls' sodality, not a figure of speech.
    _kept(b"<p>Our Children of Mary chapter is open to all girls of the parish, ages 5-12 years old.</p>",
          "Our Children of Mary chapter is open to all girls of the parish, ages 5-12 years old.", "Children of Mary")


def test_review_of_pr_132_real_weekly_programs_are_kept():
    # Recruiting, giving or a partner in another sentence is about something else.
    _kept(b"<p>Kids Church meets Sundays at 10am for kids K-5. Interested in serving? Contact our office.</p>",
          "Kids Church meets Sundays at 10am for kids K-5. Interested in serving? Contact our office.", "Kids Church")
    _kept(b"<p>Our nursery is open during both services for infants through age 3. We need more volunteers.</p>",
          "Our nursery is open during both services for infants through age 3. We need more volunteers.", "nursery")
    _kept(b"<p>Youth Group meets Sundays at 6pm for grades 6-12 and collects coats for children each winter.</p>",
          "Youth Group meets Sundays at 6pm for grades 6-12 and collects coats for children each winter.",
          "Youth Group")
    _kept(b"<p>Youth Group meets Sundays at 6pm for grades 6-12. Each winter we collect coats for children.</p>",
          "Youth Group meets Sundays at 6pm for grades 6-12. Each winter we collect coats for children.",
          "Youth Group")
    # Partnering with parents or families, in any case.
    _kept(b"<p>Grace Kids: We Partner With Parents to help kids K-5 know Jesus, Sundays at 10am.</p>",
          "Grace Kids: We Partner With Parents to help kids K-5 know Jesus, Sundays at 10am.", "Grace Kids")
    _kept(b"<p>Grace Youth partners with Families of students in grades 6-12, Wednesdays at 7pm.</p>",
          "Grace Youth partners with Families of students in grades 6-12, Wednesdays at 7pm.", "Grace Youth")
    # A school-year range or a year with a weekly meeting is a standing program.
    _kept(b"<p>AWANA 2026-2027 meets Wednesdays at 6:30pm for kids in grades K-6.</p>",
          "AWANA 2026-2027 meets Wednesdays at 6:30pm for kids in grades K-6.", "AWANA 2026-2027")
    _kept(b"<p>Children's Sunday School 2026-27 for grades 1-5 meets every Sunday at 9am.</p>",
          "Children's Sunday School 2026-27 for grades 1-5 meets every Sunday at 9am.",
          "Children's Sunday School 2026-27")
    # An event word with a plural weekday recurs.
    _kept(b"<p>The Summit Student Ministry meets Wednesdays at 7pm for grades 6-12.</p>",
          "The Summit Student Ministry meets Wednesdays at 7pm for grades 6-12.", "Summit Student Ministry")
    _kept(b"<p>Kids Rally meets Sundays at 5pm for kids in grades 1-5.</p>",
          "Kids Rally meets Sundays at 5pm for kids in grades 1-5.", "Kids Rally")
    _kept(b"<p>Friday Night Youth Party: high school students meet Fridays at 7pm for games and worship.</p>",
          "Friday Night Youth Party: high school students meet Fridays at 7pm for games and worship.",
          "Friday Night Youth Party")
    # A weekday with a plural part of the day is a standing day too.
    _kept(b"<p>Summit Youth meets Wednesday nights for grades 6-12.</p>",
          "Summit Youth meets Wednesday nights for grades 6-12.", "Summit Youth")
    _kept(b"<p>Kids Rally meets Sunday evenings for kids in grades 1-5.</p>",
          "Kids Rally meets Sunday evenings for kids in grades 1-5.", "Kids Rally")
    # A single evening is not: one summit on one Saturday night is still one event.
    _dropped_as(b"<p>Spark Teen Summit is on Saturday night for high school students.</p>",
                "Spark Teen Summit is on Saturday night for high school students.", "Spark Teen Summit",
                "one_off_event")
    # VBS stays a program even with its year or season (owner decision).
    _kept(b"<p>Vacation Bible School 2031 is for kids ages 4 to 11.</p>",
          "Vacation Bible School 2031 is for kids ages 4 to 11.", "Vacation Bible School 2031")
    _kept(b"<p>VBS: kids ages 4-11 join us for Vacation Bible School this summer.</p>",
          "VBS: kids ages 4-11 join us for Vacation Bible School this summer.", "VBS")


def test_replay_near_misses_for_initiation_and_confirmation_terms_are_kept():
    # The name lacks a child word, but its own sentence says it is for children.
    _kept(b"<p>R.C.I.A. PROCESS (Rite of Christian Initiation for Children) meets Sundays.</p>",
          "R.C.I.A. PROCESS (Rite of Christian Initiation for Children) meets Sundays.", "R.C.I.A. PROCESS")
    # A confirmation class "beginning this fall" is a class's term, not a one-season event.
    _kept(b"<p>Youth Confirmation: a Youth Confirmation class for grades 7-8 begins this fall.</p>",
          "Youth Confirmation: a Youth Confirmation class for grades 7-8 begins this fall.", "Youth Confirmation")


def test_v4_1_prompt_names_outreach_events_media_and_parents_groups():
    from backend.scrapers_v2.prompts import programs_v4 as v4

    def rule(cat, nxt):
        return v4.SYSTEM_PROMPT.split(f'- "{cat}":')[1].split(f'- "{nxt}":')[0]
    assert "clothing, food, diapers" in rule("outreach", "adult")
    assert "MOPS, MomCo" in rule("adult", "ceremony") and "parents' night out is childcare" in rule("adult", "ceremony")
    assert "trunk or treat" in rule("one_time_event", "other_location")
    assert "kids Bible app" in v4.SYSTEM_PROMPT.split('- "other":')[1]


def test_community_outreach_is_dropped_but_kids_programs_that_feed_kids_are_kept():
    # Batch 20: a ministry handing out supplies, named without a gift word.
    s = ("Little Blessings ministry helps parents and families raise children by providing clothing, food, "
         "diapers, wipes, and other necessities.")
    _dropped_as(f"<p>{s}</p>".encode(), s, "Little Blessings", "outreach")
    _dropped_as(b"<p>Family Food Pantry is open to families with children every Tuesday.</p>",
                "Family Food Pantry is open to families with children every Tuesday.", "Family Food Pantry", "outreach")
    _dropped_as(b"<p>Backpack Giveaway for kids in grades K-5 before school starts.</p>",
                "Backpack Giveaway for kids in grades K-5 before school starts.", "Backpack Giveaway", "outreach")
    _kept(b"<p>Kids Club meets Wednesdays at 6:30pm for grades K-5 and provides food and games.</p>",
          "Kids Club meets Wednesdays at 6:30pm for grades K-5 and provides food and games.", "Kids Club")
    _kept(b"<p>Backpack Club for kids in grades 1-5 meets Thursdays after school.</p>",
          "Backpack Club for kids in grades 1-5 meets Thursdays after school.", "Backpack Club")


def test_community_events_are_dropped_unless_they_recur():
    # Batch 20: trunk or treat; sample eval-20261210f: a Christmas Eve children's service.
    _dropped_as(b"<p>We host trunk or treat in the fall for the children in our neighborhood.</p>",
                "We host trunk or treat in the fall for the children in our neighborhood.", "trunk or treat",
                "one_off_event")
    _dropped_as(b"<p>Eighth grade confirmands lead the Christmas Eve Children's Service.</p>",
                "Eighth grade confirmands lead the Christmas Eve Children's Service.",
                "Christmas Eve Children's Service", "one_off_event")
    _dropped_as(b"<p>Kids Egg Hunt for children ages 2-10 after the Easter service.</p>",
                "Kids Egg Hunt for children ages 2-10 after the Easter service.", "Kids Egg Hunt", "one_off_event")
    _kept(b"<p>Kids Carnival Night meets every month for children ages 4-10.</p>",
          "Kids Carnival Night meets every month for children ages 4-10.", "Kids Carnival Night")


def test_apps_and_media_are_dropped():
    # Batch 20: a kids Bible app listed as a program.
    s = "By introducing children to Bible stories, the Bible App for Kids helps them understand Scripture."
    _dropped_as(f"<p>{s}</p>".encode(), s, "Bible App for Kids", "media")
    _dropped_as(b"<p>Kids Podcast: new episodes every week for children ages 6-12.</p>",
                "Kids Podcast: new episodes every week for children ages 6-12.", "Kids Podcast", "media")
    _kept(b"<p>Kids Church meets during the 10am service for kids K-5, and the service is on YouTube.</p>",
          "Kids Church meets during the 10am service for kids K-5, and the service is on YouTube.", "Kids Church")


def test_parents_groups_are_dropped_unless_they_include_kids_programming():
    # Sample eval-20261210f: a moms group and a life group for parents of young kids.
    s = "MomCo is a Christ-centered program where women gather for encouragement as moms of young children."
    _dropped_as(f"<p>{s}</p>".encode(), s, "MomCo", "adult")
    s = ("The Rivera Life Group is a family-focused community for parents of younger kids (generally ages 0-10). "
         "While formal childcare isn't provided, children are welcome to play.")
    _dropped_as(f"<p>{s}</p>".encode(), s, "Rivera Life Group", "adult")
    _dropped_as(b"<p>Parenting Class for parents of teens meets Tuesdays at 7pm.</p>",
                "Parenting Class for parents of teens meets Tuesdays at 7pm.", "Parenting Class", "adult")
    _dropped_as(b"<p>Moms Night Out: moms of young kids, take an evening off together.</p>",
                "Moms Night Out: moms of young kids, take an evening off together.", "Moms Night Out", "adult")
    _kept(b"<p>Parents' Night Out: drop off kids ages 2-10 for an evening of games.</p>",
          "Parents' Night Out: drop off kids ages 2-10 for an evening of games.", "Parents' Night Out")
    _kept(b"<p>MOPS meets every other Tuesday with MOPPETS childcare provided for kids under 5.</p>",
          "MOPS meets every other Tuesday with MOPPETS childcare provided for kids under 5.", "MOPS")
    _kept(b"<p>Youth Night for parents and teens meets Fridays at 7pm.</p>",
          "Youth Night for parents and teens meets Fridays at 7pm.", "Youth Night")


def test_teen_leadership_team_is_a_serving_role():
    # Batch 16: teens who help lead small groups for younger confirmation candidates.
    s = ("All teens in 9th-12th grade are invited to join our Teen Leadership Team, high-school volunteers "
         "who help lead small groups for our junior high candidates.")
    _dropped_as(f"<p>{s}</p>".encode(), s, "Teen Leadership Team", "volunteer_role")


def test_replay_misses_for_outreach_and_events_are_dropped():
    # Sample eval-20261210f: supplies for mothers, a one-day conference beside VBS, a national gathering.
    s = ("The Willow House offers mothers and babies a brighter future through sharing God's love, basic "
         "necessities and care for their children.")
    _dropped_as(f"<p>{s}</p>".encode(), s, "The Willow House", "outreach")
    s = "In the summer we will have a week of Vacation Bible School and a one-day Warrior Conference for girls 10-15."
    _dropped_as(f"<p>{s}</p>".encode(), s, "Warrior Conference", "one_off_event")
    _kept(f"<p>{s}</p>".encode(), s, "Vacation Bible School")
    _dropped_as(b"<p>Our youth go to the National Youth Gathering with teens from across the country.</p>",
                "Our youth go to the National Youth Gathering with teens from across the country.",
                "National Youth Gathering", "one_off_event")
