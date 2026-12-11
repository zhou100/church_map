"""Programs stage: children's, youth and childcare programs from archived pages.

Reads the pages fetch archived for a church (kids, youth, childcare and the
website_v3 pages that often carry the same links), asks the model which
programs they state, and keeps only what the archive itself supports
(docs/plans/crawler_visit_facts_plan.md, PR 4 and appendix A):

  * the site must be tied to this church record (site_is_this_church): not a
    denomination site shared by many records, not a government site, naming
    this church, and not giving only addresses in another state or country; if not, no model call
    is made and nothing is shown. When the website is a path naming this
    congregation (a campus of a larger site), only pages under it are read;
  * the model classifies every passage it lists (prompt v3, which also names
    the church); only "program" is kept, never outreach, adult groups,
    ceremonies, advice, volunteer or staff entries, forms and newsletters,
    testimonials, paused, "coming soon" or one-time items, or another
    location's; and only a program the page names (REQUIRE_NAME, a display
    rule pre-registered for the next random sample);
  * the excerpt must occur verbatim, exactly once, in the text of the page it
    names; offsets are computed here, never taken from the model;
  * name, ages and schedule must each occur inside that excerpt;
  * the program's own list item must carry a kids word or stated ages, and a
    type or age band survives only if the words carry it (nursery, "grades
    6-12", "during the service", preschool, ...); a program named only "Kids"
    keeps no age band;
  * young adults stay a separate band, so a college group is never a youth group;
  * programs tied to another campus (or, on a page listing several addresses,
    to another address), whose stated year has passed, that sit under a
    calendar date (one event, not a standing program), that are stated as
    paused (or followed by a status item such as "Temporary Postponement") or
    not offered ("no children's Sunday school this summer"), an unnamed
    sentence about every age ("from kids to seniors"), a staff title and a name
    that puts the program for adults are dropped; "during the service" is
    blanked when the excerpt puts the program before or after it;
  * one-off events and special days ("Kids Sunday", a summit or trip, a camp
    "this summer", a class held every other year, a single year in the name
    with no meeting day; never VBS, nor anything said to meet weekly), adult
    inquirer/RCIA classes, serving roles and recruiting in the program's own
    sentence (altar servers, catechists, "Thinking of becoming..."), a gift
    named as the program, a partner's program (run by
    someone else, or listed under a "Partners" heading), a room such as a cry
    room, and "children of the light"-style names are dropped (checks.v7);
  * so are community outreach (a drive or pantry, or a ministry handing out
    clothing, food or diapers), community events held once or once a year
    (trunk or treat, an egg hunt, a Christmas Eve service; unless they recur),
    apps and media (a kids Bible app, a podcast) and parents' groups (a moms
    group, a parenting class, a group "for parents of young kids") that have no
    program of their own for the children (checks.v8).

The rules come from the 2026-11-23 pilot, where 7 of 13 kept programs were
wrong, and three random samples of 200 churches (2026-11-24/25), where 38 of 236, 51 of 273 and 24 of 252 were;
then the 2026-12-10 samples (12 of 187, 12 of 201) and rollout batches 13-20 (11 of 120 checked);
tests/scrapers_v2/test_programs.py keeps each failure as a case.

The stage never touches raw_crawl_artifacts.extract_status, so it cannot
enqueue or starve website_v3. Its own state is church_program_extractions: a
church is due when the set of archived pages it would read differs from the
set last read. An unchanged re-fetch keeps its artifact id, so it creates no
work; a changed page is a new artifact and does. Calls cost money, so the stage
runs only from scripts/extract_programs.py with --apply and a bounded limit.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx

from backend.db.repository import ProgramRepository
from backend.scrapers_v2 import r2 as r2mod
from backend.scrapers_v2.html_text import (
    AU_POSTCODE as _AU_POSTCODE,
    CA_POSTCODE as _POSTCODE_CA,
    COMMON_NAME_WORDS as _COMMON_NAME_WORDS,
    DIRECTIONS as _DIRECTIONS,
    POSTCODE as _POSTCODE,
    SHORT_FORM as _SHORT_FORM,
    US_POSTCODE as _US_POSTCODE,
    US_STATES as _US_STATES,
    fold as _fold,
    host_path as _host_path,
    identity_words as _identity_words,
    normalize_text,
    page_text,
    stem as _stem,
)
from backend.scrapers_v2.extract import (
    HTTP_TIMEOUT_S,
    ExtractionError,
    TransientExtractionError,
    call_llm,
)
from backend.scrapers_v2.prompts.programs_v4 import (
    AGE_BANDS,
    CATEGORIES,
    MODEL,
    PROGRAM_TYPES,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
)

log = logging.getLogger(__name__)

# Recorded on every row: the prompt that proposed a program and the version of
# the checks below that kept it. Bump CHECKS_VERSION when a rule changes.
CHECKS_VERSION = "checks.v8"
EXTRACTOR_VERSION = f"{PROMPT_VERSION}+{CHECKS_VERSION}"

MAX_PAGE_CHARS = 8_000
MAX_INPUT_CHARS = 24_000
MIN_EXCERPT_CHARS = 20
MAX_EXCERPT_CHARS = 600
MAX_PROGRAMS = 25

# ----- page text --------------------------------------------------------------

# Visible-text extraction, word folding and the postcode patterns are shared
# with identity.py through html_text.py; imported above so one parser serves
# both and a footer address is read the same way in either check.


def locate(excerpt: str, text: str) -> tuple[int, int] | None | str:
    """(start, end) of the excerpt's only occurrence in `text`, matching across
    line breaks; 'ambiguous' when it occurs more than once; None when absent.
    Exact case first; then case-insensitive where lowering keeps offsets."""
    needle = normalize_text(excerpt).replace("\n", " ")
    if not needle:
        return None
    hay = text.replace("\n", " ")  # same length, so offsets carry over
    candidates = [(hay, needle)]
    lowered = hay.lower()
    if len(lowered) == len(hay):
        candidates.append((lowered, needle.lower()))
    for h, n in candidates:
        count = h.count(n)
        if count == 1:
            start = h.find(n)
            return start, start + len(n)
        if count > 1:
            return "ambiguous"
    return None


def _contains(part: str | None, excerpt: str) -> str | None:
    """The model's stated field, if it is really inside the excerpt."""
    if not isinstance(part, str):
        return None
    value = normalize_text(part).replace("\n", " ")
    if not value or value.lower() not in excerpt.lower():
        return None
    return value[:200]


# ----- what the words support ----------------------------------------------------

# Any word that makes a passage about babies, children, teens or young adults.
_KIDS_WORDS = re.compile(
    r"\b(kids?|kidz|child|children'?s?|childcare|youth|teens?|teenagers?|students?|nursery|"
    r"infants?|babies|baby|toddlers?|pre-?school(?:ers?)?|pre-?k|tk|kindergarten|elementary|"
    r"middle school|junior high|jr\.? high|high school|grades?|\d{1,2}(?:st|nd|rd|th) grade|"
    r"sunday school|vbs|vacation bible school|awana|young adults?|college|"
    r"mother'?s day out|parents'? day out|daycare|day care|early learning|confirmation|"
    r"religious education|faith formation|ccd)\b",
    re.I,
)

_RANGE = r"\s*(?:-|to|through|thru)\s*"
_ORD = r"(?:st|nd|rd|th)?"
_AGE_RANGE = re.compile(rf"\b(?:ages?|aged)\s*(\d{{1,2}}){_RANGE}(\d{{1,2}})\b", re.I)
_AGE_RANGE_YEARS = re.compile(rf"\b(\d{{1,2}}){_RANGE}(\d{{1,2}})\s*(?:years?|yrs?|y/?o)\b", re.I)
_AGE_UP = re.compile(r"\b(?:ages?)\s*(\d{1,2})\s*(?:\+|and up|and older)", re.I)
_BIRTH_TO = re.compile(rf"\b(?:birth|newborns?|infants?|babies){_RANGE}(?:age\s*)?(\d{{1,2}})\b", re.I)
_MONTHS = re.compile(rf"\b\d{{1,2}}(?:{_RANGE}\d{{1,2}})?\s*(?:months?|mos?\.?)\b", re.I)
_GRADE_LEVEL = r"(k|tk|pre-?k|kindergarten|\d{1,2})"
_GRADE_RANGE = re.compile(
    rf"\b(?:grades?\s*{_GRADE_LEVEL}{_ORD}{_RANGE}{_GRADE_LEVEL}{_ORD}"
    rf"|{_GRADE_LEVEL}{_ORD}{_RANGE}{_GRADE_LEVEL}{_ORD}\s*grades?)\b",
    re.I,
)
# A range from a word to a grade: "PreK-5th", "birth through 5th grade",
# "infants through 6th grade", "preschool through fifth grade". 2026-11-24
# sample: these claimed only the bands of their two ends, never the middle.
_SPELLED_GRADE = {w: n for n, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split(), 1)}
_WORD_START = (r"(birth|newborns?|infants?|babies|nursery|toddlers?|pre-?school(?:ers)?|pre-?k|tk|"
               r"k|kindergarten)")
_WORD_GRADE_RANGE = re.compile(
    rf"\b{_WORD_START}{_RANGE}(?:(\d{{1,2}})(?:st|nd|rd|th)|(\d{{1,2}})(?=\s*grade)|"
    rf"({'|'.join(_SPELLED_GRADE)}))\b",
    re.I,
)
_ONE_GRADE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s*grade(?:rs?)?\b", re.I)

_BAND_WORDS = {
    "preschool": re.compile(
        r"\b(nursery|infants?|babies|baby|toddlers?|pre-?school(?:ers?)?|pre-?k|pre-?kindergarten|"
        r"tk|transitional kindergarten|early childhood|little ones|cradle roll)\b", re.I),
    "children": re.compile(
        r"\b(?<!pre-)(?<!pre)(?<!transitional )(kindergarten|elementary|grade school)\b", re.I),
    "youth": re.compile(
        r"\b(youth|teens?|teenagers?|middle school(?:ers?)?|junior high|jr\.? high|high school(?:ers?)?|"
        r"sr\.? high|senior high)\b|(?<!college )(?<!university )(?<!grad )(?<!campus )\bstudents?\b", re.I),
    "young_adult": re.compile(
        r"\b(young adults?|college|university|collegiate|twenty-?somethings|20s)\b", re.I),
}


def _grade(value: str) -> int:
    v = value.lower().replace("-", "")
    if v in _SPELLED_GRADE:
        return _SPELLED_GRADE[v]
    if re.fullmatch(r"birth|newborns?|infants?|babies|nursery|toddlers?|preschool(?:ers)?", v):
        return -2
    if v in ("tk", "prek"):
        return -1
    if v in ("k", "kindergarten"):
        return 0
    return int(v)


def _bands_for_ages(lo: int, hi: int) -> set[str]:
    lo, hi = min(lo, hi), max(lo, hi)
    out = set()
    # Appendix A: 0-5 before kindergarten is preschool. Ages are approximate
    # at the edges, so a range claims a band only well inside it: "ages 2-5"
    # is preschool, "ages 5-11" is K-5th, and youth (6th-12th) needs 12+.
    if lo <= 4:
        out.add("preschool")
    if lo <= 10 and hi >= 6:
        out.add("children")
    if lo <= 17 and hi >= 12:
        out.add("youth")
    if lo >= 17 and hi >= 18:
        out.add("young_adult")
    return out


def _bands_for_grades(lo: int, hi: int) -> set[str]:
    lo, hi = min(lo, hi), max(lo, hi)
    out = set()
    if lo <= -1:
        out.add("preschool")
    if lo <= 5 and hi >= 0:
        out.add("children")
    if lo <= 12 and hi >= 6:
        out.add("youth")
    return out


def stated_age_bands(text: str) -> set[str]:
    """Bands that explicit ages, months or grades in `text` cover."""
    out: set[str] = set()
    for m in _AGE_RANGE.finditer(text):
        out |= _bands_for_ages(int(m.group(1)), int(m.group(2)))
    for m in _AGE_RANGE_YEARS.finditer(text):
        out |= _bands_for_ages(int(m.group(1)), int(m.group(2)))
    for m in _AGE_UP.finditer(text):
        out |= _bands_for_ages(int(m.group(1)), max(int(m.group(1)), 17))
    for m in _BIRTH_TO.finditer(text):
        out |= _bands_for_ages(0, int(m.group(1)))
    if _MONTHS.search(text):
        out.add("preschool")
    for m in _GRADE_RANGE.finditer(text):
        a, b = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        out |= _bands_for_grades(_grade(a), _grade(b))
    for m in _ONE_GRADE.finditer(text):
        out |= _bands_for_grades(int(m.group(1)), int(m.group(1)))
    for m in _WORD_GRADE_RANGE.finditer(text):
        out |= _bands_for_grades(_grade(m.group(1)), _grade(next(g for g in m.groups()[1:] if g)))
    return out


def supported_age_bands(text: str) -> set[str]:
    """Bands the words of `text` support: explicit ages or grades, or an age word."""
    out = stated_age_bands(text)
    for band, pattern in _BAND_WORDS.items():
        if pattern.search(text):
            out.add(band)
    return out


_TYPE_WORDS = {
    "during_service": re.compile(
        r"\bduring\b[^.;\n]{0,40}\b(services?|worship|mass|masses|liturgy|sermon|gatherings?)\b"
        r"|\bwhile\b[^.;\n]{0,30}\b(worship|attend|service)"
        r"|\b(?:at|for|in) (?:both|all|each|every|our|the) [^.;\n]{0,20}(services|masses)\b"
        r"|\bsunday school\b|\bchildren'?s church\b|\bkids'? church\b|\bchildren'?s (?:worship|chapel|liturgy)\b"
        r"|\bnursery\b(?! school)",
        re.I),
    "weekday_care": re.compile(
        r"\b(daycare|day care|child ?care cent(?:er|re)|child development cent(?:er|re)|"
        r"early learning|early education|mother'?s day out|mothers day out|parents'? day out|mdo|"
        r"after-? ?school|before and after school|nursery school|pre-?k program|"
        r"monday\s*(?:-|to|through|thru)\s*friday|weekdays|m-f|tuition|enroll(?:ment|ing)?|"
        r"(?:elementary|catholic|christian|lutheran|parish|parochial|day|montessori|episcopal) school|"
        r"academy)\b"
        r"|\bpre-?school\b(?!-?\s*(?:age|aged)\b)(?!ers?\b)",
        re.I),
    "other": re.compile(
        r"\b(awana|vbs|vacation bible school|camps?|retreats?|clubs?|confirmation|religious education|"
        r"ccd|faith formation|catechesis|catechism|special needs|youth group|youth night|bible study|"
        r"small groups?|fellowship|midweek|lock-?in|mission trips?|"
        r"(?:mon|tues|wednes|thurs|fri|satur)days?)\b",
        re.I),
}


def supports_type(program_type: str, text: str) -> bool:
    return bool(_TYPE_WORDS[program_type].search(text))


_YEAR = re.compile(r"\b(20\d\d)\b")
# A calendar date ("MAY 10", "Nov. 3", "10 June"): the excerpt is one dated
# occurrence, such as an "Upcoming Events" entry, not a standing program. A
# year is often missing, so the year check above cannot tell it is past
# (2026-11-23 pilot: a May 10 Mother's Day Sunday School, shown in November).
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_DATE = re.compile(
    rf"\b{_MONTH}\.?\s+(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?\b(?![ \t]*(?::|am\b|pm\b|\d))"
    rf"|\b(?:[12]\d|3[01]|0?[1-9])(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b",
    re.I)
# How far before the excerpt a date still heads it ("MAY\n10\nSUN\n" + entry).
_DATE_LOOKBACK = 40
# Under an events heading, every entry until the excerpt belongs to the date
# above it ("Upcoming Events / MAY 10 / ... / Youth Fellowship 1:00 PM").
_EVENTS_HEADING = re.compile(r"^(?:upcoming |coming |future )?(?:events|calendar|this week|happenings)\b",
                             re.I | re.M)
_EVENTS_LOOKBACK = 400
# An events list is short lines under each date. More lines than this, or a
# longer line, between the date and the excerpt means the list has ended
# (page text keeps no headings, so "Service Times" below it looks the same).
_EVENT_ENTRY_LINES = 8
_EVENT_ENTRY_CHARS = 60
# Stated as not running now.
_PAUSED = re.compile(
    r"\b(on (?:summer |winter )?break|on hiatus|on hold|suspended|cancell?ed|postpone(?:d|ment)|paused|"
    r"will resume|resumes? (?:in|on|this|next)|not meeting)\b", re.I)
# A list item that is only a status, right after the program's own item:
# "Youth Aftershock: Grades 7-12 / Temporary Postponement" (2026-11-24 sample).
_STATUS_ITEM = re.compile(
    r"\W*(?:temporar(?:y|ily)\s+|currently\s+)?(?:on hold|postpone\w*|suspended|cancell?ed|paused|"
    r"on (?:summer |winter )?break|on hiatus|not meeting)\b", re.I)
# Separators between the items of a list ("Bible Study, Youth Group, Adventure Club").
_CLAUSE_BREAK = re.compile(r"[,;|•·\n]|\s(?:--|[-–—])\s")
# An aside that states ages right after a program's name: "Youth Group, grades 6-12".
_AGES_LEAD = re.compile(
    r"\(?\s*(?:for\s+)?(?:ages?\b|grades?\b|\d|birth\b|newborns?\b|infants?\b|toddlers?\b|"
    r"pre-?k\b|k\s*[-–]|kindergarten\b|elementary\b|middle\b|high school\b)", re.I)


# A sentence about every age, not a program: "From kids to seniors, ...",
# "programs for every stage of life - from infants to seniors" (2026-11-24
# sample). Only for an unnamed program: a named one keeps its own words.
_LIFE_SPAN = re.compile(
    r"\b(?:kids|children|infants|babies|nursery|youth|toddlers)(?:\s+(?:and|&)\s+\w+)?\s+(?:to|through)\s+"
    r"(?:adults|seniors|grandparents)\b|\bevery\s+(?:age\s+and\s+)?(?:life\s+)?stage\b|"
    r"\ball\s+ages\s+and\s+stages\b", re.I)
# A staff title, not a program: "Assistant Pastor & Youth Pastors".
_STAFF_TITLE = re.compile(
    r"\b(?:pastors?|directors?|coordinators?|superintendents?|ministers?|leaders?)\s*$", re.I)
# Not offered yet: "We would like to offer children's church" (a call for volunteers).
_NOT_OFFERED = re.compile(
    r"\b(?:would\s+(?:like|love)\s+to|hope\s+to|hoping\s+to|plan(?:ning)?\s+to|looking\s+to)\s+"
    r"(?:offer|start|begin|launch|have|provide)\b"
    # "There will be no children's Sunday school throughout the summer" (2026-11-24 sample).
    r"|\bno\s+(?:children'?s\s+|kids'?\s+)?(?:sunday\s+school|nursery|children'?s\s+church|kids'?\s+church|"
    r"youth\s+group)\b", re.I)
# Not running yet: "Youth Ministry (Dates and time coming soon!)", "More Information
# Coming Soon!" (2026-11-25 sample). Only when the excerpt gives no meeting time.
_COMING_SOON = re.compile(r"\bcoming\s+soon\b", re.I)
_MEETS = re.compile(r"\b(?:\d{1,2}(?::\d\d)?\s*(?:am|pm|a\.m\.|p\.m\.)|sundays?|mondays?|tuesdays?|"
                    r"wednesdays?|thursdays?|fridays?|saturdays?)\b", re.I)
# Pre-registered on 2026-11-25 for the next random sample: show only programs the
# page names. In the third sample, unnamed ones were 17% wrong against 7% for
# named ones; that split was found after the fact, so the next sample tests it.
REQUIRE_NAME = True
# A program whose own name puts it for adults: "Adult Sunday School Class".
_ADULT_NAME = re.compile(r"^\W*(?:adults?|seniors?|men'?s|women'?s|ladies'?|couples?|parents?)\b", re.I)
# Said to happen before or after the service, so not during it.
_OUTSIDE_SERVICE = re.compile(
    r"\b(?:before|after|following|prior\s+to)\s+(?:the\s+)?(?:[\w']+\s+){0,2}"
    r"(?:service|worship|mass|liturgy)\b", re.I)
_DURING = re.compile(r"\b(?:during|same\s+time)\b", re.I)

# ----- 2026-12-10 sample (seed eval-20261210e) and rollout batches 13-15 -----
# What a visiting family's child could join each week, not one occurrence, a
# rite, a job, a gift or someone else's program. Each pattern is narrow on
# purpose: the prompt (v4) names the same classes, and these catch what it misses.

# One occurrence: a named special day ("Kid's Sunday"), an event noun in the
# name, a single year in the name with no meeting day or time ("College Prep Day
# 2026"; a school-year range like "2026-27" is a standing program's term), a camp
# "this summer", or a class held every other year. Each only when the excerpt
# does not say it meets weekly or monthly. VBS stays a program even with a year
# or season: families look for it (owner decision, 2026-12-10).
_NAMED_YEAR = re.compile(r"\b20\d\d\b(?!\s*[-–/]\s*(?:20)?\d\d\b)")
_SCHOOL_YEAR = re.compile(r"\b20\d\d\s*[-–/]\s*(?:20)?\d\d\b")
_VBS = re.compile(r"\b(?:vbs|vacation\s+bible\s+school)\b", re.I)
_EVERY_OTHER_YEAR = re.compile(r"\b(?:every\s+other\s+year|every\s+two\s+years|biennial(?:ly)?)\b", re.I)
_AFTER_CHARS = 200
_SPECIAL_DAY = re.compile(
    r"\b(?:kid'?s'?|kidz|children'?s'?|youth|students?|confirmation|graduation|promotion|rally|"
    r"dedication|family)\s+sunday\b(?!\s+(?:school|class|classes|morning|evening|night|service|worship|"
    r"program|fellowship))", re.I)
# Recurs weekly or monthly ("each second Sunday", "4th Sunday", "once a month",
# "meets Wednesdays" or "Wednesday nights": a plural weekday or part of the day
# is a standing day); "each year" or "every summer" is still one occurrence a year.
_WEEKDAY = r"(?:sun|mon|tues|wednes|thurs|fri|satur)days?"
_RECURS = re.compile(
    rf"\b(?:(?:every|each)\s+(?:(?:other|1st|2nd|3rd|4th|first|second|third|fourth|last)\s+)?"
    rf"(?:week|month|{_WEEKDAY})|weekly|monthly|bi-?weekly|once\s+a\s+(?:week|month)|"
    rf"(?:1st|2nd|3rd|4th|5th|first|second|third|fourth|fifth|last)\s+{_WEEKDAY}|"
    rf"(?:sun|mon|tues|wednes|thurs|fri|satur)days|"
    rf"(?:sun|mon|tues|wednes|thurs|fri|satur)day\s+(?:mornings|afternoons|evenings|nights))\b", re.I)
_EVENT_NAME = re.compile(
    r"\b(?:summit|conference|convention|rally|trips?|lock-?ins?|concert|festival|pageant|party|"
    r"fundraiser|kick-?off|gala|banquet|trunk[- ]or[- ]treat|egg\s+hunts?|carnival|fall\s+fest|"
    r"harvest\s+fest|block\s+party|picnic|christmas\s+eve|national\s+(?:youth\s+)?gathering)\b", re.I)
_THIS_SEASON = re.compile(r"\bthis\s+(?:coming\s+)?(?:summer|fall|autumn|winter|spring)\b", re.I)
# Adult initiation (inquirer's class, RCIA, OCIA), unless its name says it is for
# children ("RCIA for Children"). Weekly confirmation and first communion classes
# for children or teens stay programs, as in v3 (owner decision, 2026-12-10).
_ADULT_INITIATION = re.compile(r"^\W*(?:inquirer'?s?\b|r\.?c\.?i\.?a\b|o\.?c\.?i\.?a\b)", re.I)
# Says it is for children ("Rite of Christian Initiation for Children"). Not
# _KIDS_WORDS: "confirmation" there would make every inquirer's class a kids one.
_CHILD_WORD = re.compile(r"\b(?:child(?:ren)?|kids?|youth|teens?|students?|grades?|\d{1,2}(?:st|nd|rd|th)\s+grade)\b",
                         re.I)
# A confirmation or first communion class "beginning this fall" is a class's
# term, not a one-season event.
_SACRAMENT_CLASS = re.compile(r"\b(?:confirmation|first\s+(?:holy\s+)?communion)\b", re.I)
# A serving role, even one children fill, and a call for volunteers.
_SERVING_ROLE = re.compile(
    r"\b(?:altar\s+servers?|acolytes?|catechists?|lectors?|ushers?|greeters?|"
    r"(?:leaders?|counselors?)[- ]in[- ]training|leaders?\s+program|leadership\s+team)\b", re.I)
_RECRUITING = re.compile(
    r"\b(?:thinking\s+(?:of|about)\s+becoming|become\s+an?\s+(?:catechist|volunteer|teacher|leader|helper)|"
    r"need\s+(?:more\s+)?(?:volunteers|teachers|leaders|helpers|catechists)|"
    r"interested\s+in\s+(?:serving|volunteering|teaching)|sign\s+up\s+to\s+(?:serve|volunteer|help))\b", re.I)
# Help for children, not a program they attend. Only when the program's own
# name is the gift: a youth group that also collects coats is still a youth group.
_GIVING = re.compile(
    r"\b(?:gifts?|toys?|coats?|clothing|backpacks?|school\s+supplies|food\s+box(?:es)?)\s+(?:for|to)\s+"
    r"(?:\w+\s+){0,2}(?:children|kids|families|youth|students)\b", re.I)
_GIFT_NAME = re.compile(r"\b(?:gifts?|toys?|coats?|clothing|backpacks?|school\s+supplies|food\s+box(?:es)?|drive)\b",
                        re.I)
# Run by a named organisation ("partner with Hilltop Young Life", "run by the
# County Library"). Partnering with parents, families or students is the
# church's own work, in any case ("We Partner With Parents"); a church, parish
# or diocese named there is its own body.
_PARTNER = re.compile(
    r"(?i:\b(?:in\s+partnership\s+with|partner(?:s|ed|ing)?\s+with|(?:run|operated|sponsored)\s+by))"
    r"\s+(?:the\s+)?"
    r"(?!(?i:(?:our\s+|your\s+|their\s+)?(?:parents?|famil(?:y|ies)|students?|youth|kids|children|"
    r"caregivers|guardians|you|volunteers|members)\b))"
    r"(?=[A-Z])((?:\S+\s*){1,5})")
# The program's own sentence: recruiting or a partner named in another sentence
# of the excerpt ("Kids Church meets Sundays. Interested in serving?") is about
# something else.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_OWN_BODY = re.compile(r"\b(?:church|parish|congregation|diocese|archdiocese|synod|conference)\b", re.I)
# The line right above the excerpt is a partners heading ("Community Non-Profit Partners").
_PARTNER_HEADING = re.compile(
    r"\b(?:partners?|partner\s+organi[sz]ations?|non-?profits?|organi[sz]ations\s+we\s+support|"
    r"ministries\s+we\s+support)\W*$", re.I)
_HEADING_CHARS = 60
# A room, not a program.
_FACILITY_NAME = re.compile(r"^\W*(?:the\s+)?(?:cry|crying|nursing|mothers?'?|quiet|family|parents?'?)\s+room\W*$",
                            re.I)
# "Children" as a figure of speech: "Children of the Light Charismatic Prayer Group".
# Narrow on purpose: "Children of Mary" is a girls' sodality and stays a program.
_FIGURATIVE_CHILDREN = re.compile(r"\bchildren\s+of\s+(?:the\s+)?light\b", re.I)
# Outreach to the community: a drive, pantry or closet in the name, or a
# ministry whose own sentence hands out supplies ("helps families ... by providing
# clothing, food, diapers"). The second only when the name is not a kids program
# ("Kids Club provides snacks and food" is still a club).
_OUTREACH_NAME = re.compile(
    r"\b(?:(?:food|clothing|clothes|coats?|toys?|backpacks?|diapers?|school\s+suppl(?:y|ies)|suppl(?:y|ies))\s+"
    r"(?:drives?|pantry|closet|bank|giveaway|distribution)|pantry|clothes\s+closet|blessing\s+bags?)\b", re.I)
_HANDS_OUT = re.compile(
    r"\b(?:provid\w*|offer\w*|distribut\w*|collect\w*|donat\w*|giv(?:e|es|ing)\s+away|hand(?:s|ing)?\s+out)\b"
    r"(?:\W+\w+){0,12}?\W+(?:clothing|clothes|food|diapers|wipes|groceries|meals|necessities|"
    r"school\s+supplies|backpacks|coats|toys|hygiene)\b", re.I)
_PROGRAM_NAME = re.compile(r"\b(?:club|group|class(?:es)?|school|choir|church)\b", re.I)
# Apps and media are not something a child attends.
_MEDIA_NAME = re.compile(r"\b(?:apps?|podcasts?|videos?|vlogs?|youtube|livestream|radio)\b", re.I)
# A parents' group: by its name (MOPS, MomCo, "Moms Group", "Parenting Class") or
# its own sentence ("a community for parents of younger kids") when the name is
# not a kids program. Kept when it has its own children's program ("childcare
# provided", MOPPETS) or is childcare ("Parents' Night Out", "Mommy and Me").
_PARENT_NAME = re.compile(
    r"\b(?:mops|momco|moms?\s+(?:group|club|connect(?:ion)?|ministry|bible\s+study|in\s+prayer)|"
    r"mothers?\s+of\s+(?:preschoolers|young\s+children)|parenting\s+(?:class(?:es)?|groups?|course|workshop|seminar)|"
    r"dads?\s+(?:group|ministry)|parents?'?\s+(?:group|class|support|fellowship))\b|"
    r"^\W*(?:moms|mothers|dads|parents|parenting)\b", re.I)
_FOR_PARENTS = re.compile(
    r"\bfor\s+(?:new\s+|young\s+|expecting\s+|busy\s+)?(?:moms|mothers|mums|dads|fathers|parents)\b", re.I)
# "Parents' Night Out" is childcare for the kids; "Moms' Night Out" is for moms.
_PARENTS_NIGHT_OUT = re.compile(r"\bparents?'?\s+night\s+out\b", re.I)
_WITH_KIDS_PROGRAM = re.compile(
    r"\b(?:moppets|parents?'?\s+night\s+out|(?:and|&)\s+me|(?:kids'?|children'?s)\s+program(?:ming)?|"
    r"(?:child\s*care|nursery)\s+(?:is\s+)?(?:provided|available|offered))\b", re.I)


def kids_words(text: str) -> bool:
    """A kids word that is not part of a figure of speech."""
    return bool(_KIDS_WORDS.search(_FIGURATIVE_CHILDREN.sub(" ", text)))


def heading_above(text: str, start: int) -> str:
    """The last short line before `start` (page text keeps no headings, so a
    short line is the nearest thing to one)."""
    for line in reversed(text[:start].split("\n")[:-1]):
        line = line.strip()
        if line:
            return line if len(line) <= _HEADING_CHARS else ""
    return ""


def own_sentence(name: str | None, excerpt: str) -> str:
    """The sentence of `excerpt` that names the program (the first one when
    there is no name or it is not found)."""
    sentences = _SENTENCE_END.split(excerpt)
    if name:
        for s in sentences:
            if name.lower() in s.lower():
                return s
        # A name with internal full stops ("R.C.I.A. PROCESS") straddles the
        # split: take the name and the rest of the sentence that follows it.
        at = excerpt.lower().find(name.lower())
        if at >= 0:
            rest = excerpt[at + len(name):]
            return excerpt[at:at + len(name)] + _SENTENCE_END.split(rest, maxsplit=1)[0]
    return sentences[0] if sentences else excerpt


def not_a_weekly_program(name: str | None, excerpt: str, heading: str = "",
                         church_name: str | None = None, after: str = "") -> str | None:
    """Why this is not a program a visiting child could join, or None: a
    one-off event, adult initiation, a serving role, outreach, a partner's
    program, community outreach, apps and media, a parents' group or a room. `after` is the page text right after the excerpt (a
    class "held every other year" is often said in the next sentence). An event
    word that is also in the church's name ("Summit Kids" at Summit Church) is
    the name, not an event."""
    nm = name or ""
    sentence = own_sentence(name, excerpt)
    church = (church_name or "").lower()
    recurs = bool(_RECURS.search(excerpt))
    # An event noun in the name is an event even when its sentence also mentions
    # VBS ("a week of VBS and a one-day Warrior Conference").
    if not _VBS.search(nm) and not recurs and next(
            (m for m in _EVENT_NAME.finditer(nm) if m.group(0).lower() not in church), None):
        return "one_off_event"
    if not _VBS.search(nm) and not _VBS.search(sentence) and not recurs:
        single_year = (_NAMED_YEAR.search(nm) and not _SCHOOL_YEAR.search(nm)
                       and not _MEETS.search(excerpt))
        if single_year or _SPECIAL_DAY.search(nm) or _SPECIAL_DAY.search(sentence):
            return "one_off_event"
        if _THIS_SEASON.search(excerpt) and not _MEETS.search(excerpt) and not _SACRAMENT_CLASS.search(sentence):
            return "one_off_event"
        next_sentence = re.split(r"(?<=[.!?])\s+|\n", after.lstrip(" "), maxsplit=1)[0]
        if _EVERY_OTHER_YEAR.search(excerpt + " " + next_sentence):
            return "one_off_event"
    if nm and _ADULT_INITIATION.search(nm) and not _CHILD_WORD.search(sentence):
        return "adult"
    if (nm and _SERVING_ROLE.search(nm)) or _RECRUITING.search(sentence):
        return "volunteer_role"
    if _GIFT_NAME.search(nm) and _GIVING.search(sentence):
        return "outreach"
    if (nm and _OUTREACH_NAME.search(nm)) or (
            _HANDS_OUT.search(sentence) and not kids_words(nm) and not _PROGRAM_NAME.search(nm)):
        return "outreach"
    if nm and _MEDIA_NAME.search(nm):
        return "media"
    if ((nm and _PARENT_NAME.search(nm)) or (_FOR_PARENTS.search(sentence) and not kids_words(nm))) \
            and not _WITH_KIDS_PROGRAM.search(nm + " " + sentence):
        return "adult"
    partner = _PARTNER.search(sentence)
    if (partner and not _OWN_BODY.search(partner.group(1))) or (heading and _PARTNER_HEADING.search(heading)):
        return "partner_program"
    if nm and _FACILITY_NAME.search(nm):
        return "facility"
    return None


def is_dated(text: str, start: int, end: int) -> bool:
    """A calendar date inside the excerpt, or just before it in the same block."""
    before = text[max(0, start - _DATE_LOOKBACK):start]
    before = re.split(r"[.!?]\s", before)[-1]
    if _DATE.search(before + "\n" + text[start:end]):
        return True
    window = text[max(0, start - _EVENTS_LOOKBACK):start]
    headings = list(_EVENTS_HEADING.finditer(window))
    if not headings:
        return False
    dates = list(_DATE.finditer(window, headings[-1].end()))
    if not dates:
        return False
    between = window[dates[-1].end():].split("\n")[1:-1]
    return len(between) <= _EVENT_ENTRY_LINES and all(len(line) <= _EVENT_ENTRY_CHARS for line in between)


def _mask_parens(text: str) -> str:
    """`text` with what is inside parentheses blanked to letters, same length: a
    separator there is part of the item ("Sunday School (September - May):
    Suspended" is one item, 2026-11-24 sample)."""
    out, depth = [], 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif depth and not ch.isalnum():
            ch = "x"
        out.append(ch)
    return "".join(out)


def _clause_span(name: str | None, excerpt: str) -> tuple[int, int]:
    """Where the list item that names the program starts and ends in `excerpt`;
    the whole excerpt when there is no name or it is not found."""
    if not name:
        return 0, len(excerpt)
    at = excerpt.lower().find(name.lower())
    if at < 0:
        return 0, len(excerpt)
    masked = _mask_parens(excerpt)
    cuts = [m.end() for m in _CLAUSE_BREAK.finditer(masked, 0, at)]
    nxt = _CLAUSE_BREAK.search(masked, at + len(name))
    return (cuts[-1] if cuts else 0), (nxt.start() if nxt else len(excerpt))


def own_clause(name: str | None, excerpt: str) -> str:
    """The list item of `excerpt` that names the program: a kids word elsewhere
    in the same list does not make "Adventure Club" a children's program."""
    a, b = _clause_span(name, excerpt)
    return excerpt[a:b]


# A page with this many addresses lists several places (citipointechurch.com
# lists every location, each with its own service note, 2026-11-24 sample).
DIRECTORY_ADDRESSES = 3
_ADDRESS_LINE_CHARS = 150


def is_other_location(text: str, start: int, church: dict) -> bool:
    """On a page that lists several addresses, the excerpt belongs to the
    address above it; it is this church's only if that address line names the
    church's city or street. An excerpt above every address is the page's own."""
    codes = list(_POSTCODE.finditer(text))
    if len({m.group(0).replace(",", "") for m in codes}) < DIRECTORY_ADDRESSES:
        return False
    before = [m for m in codes if m.end() <= start]
    if not before:
        return False
    m = before[-1]
    line = _fold(text[max(0, m.start() - _ADDRESS_LINE_CHARS):m.end()])
    mine = _identity_words(church.get("city")) | (_identity_words(church.get("address")) - _DIRECTIONS)
    return not any(w in line for w in mine)


def is_status_next(name: str | None, excerpt: str) -> bool:
    """The list item right after the program's own one is only a status."""
    if not name:
        return False
    _, b = _clause_span(name, excerpt)
    brk = _CLAUSE_BREAK.match(_mask_parens(excerpt), b)
    return bool(brk and _STATUS_ITEM.match(excerpt, brk.end()))


def own_ages(name: str | None, ages: str | None, excerpt: str) -> str | None:
    """The stated ages, if they start in the program's own list item or in an
    aside that opens with ages right after it ("Youth Group, grades 6-12").
    2026-11-24 pilot: "... Young Adults, and College Campus Students -- lots to
    share for all ages" gave both groups "all ages", a phrase about the list."""
    if not ages:
        return None
    a, b = _clause_span(name, excerpt)
    end = b
    brk = _CLAUSE_BREAK.match(excerpt, b)
    if brk:
        after = _CLAUSE_BREAK.search(excerpt, brk.end())
        aside_end = after.start() if after else len(excerpt)
        if _AGES_LEAD.match(excerpt, brk.end()):
            end = aside_end
    flat, want = excerpt.replace("\n", " ").lower(), ages.lower()
    at = flat.find(want)
    while at >= 0:
        if a <= at < end:
            return ages
        at = flat.find(want, at + 1)
    return None


# Words that name no particular campus. Directions, "main", "downtown" and
# street names do tell campuses apart, so they are not in this list.
_CAMPUS_GENERIC = {"campus", "campuses", "church", "location", "site", "with", "from",
                   "kids", "children", "youth", "student", "students"}
# "Grace Church South Campus", "our North Campus": a campus the excerpt itself
# names, checked even when the model left campus_stated empty.
_CAMPUS_IN_TEXT = re.compile(r"\b(?:[A-Z][\w'’.-]*\s+){1,4}[Cc]ampus\b")


def _tokens(*values: str | None) -> set[str]:
    words: set[str] = set()
    for v in values:
        for w in re.findall(r"[a-z]{4,}", (v or "").lower()):
            if w not in _CAMPUS_GENERIC:
                words.add(w)
    return words


# ----- is this website this church's? ---------------------------------------------

# A website listed by this many church records or more is a denomination's or a
# directory's (jw.org, lds.org: 2026-11-23 pilot), not one congregation's.
SHARED_SITE_LIMIT = 10
# Name folding, the generic/common-word lists and postcode patterns are shared
# with identity.py through html_text.py (imported above).


def site_is_this_church(church: dict, texts: list[str]) -> bool:
    """Whether the archived site can be tied to this church record, from the
    record's own name and address. Every distinctive word of the name must be
    on the site (or in its address), or at least one of them together with the
    street. A name made only of common words ("Grace", "Mount Zion") belongs to
    many congregations, so it needs the city or street as well; one made only
    of generic words
    ("First Baptist Church") needs the city. A shared street alone is not
    enough: another congregation may meet in the same building. Unconfirmed is not "wrong": it means no program from this
    site is shown for this record."""
    if (church.get("site_shared_by") or 0) >= SHARED_SITE_LIMIT:
        return False
    # A government or military site is never a congregation's own: a record
    # whose website is a city parks page showed its tennis clinics (2026-11-25).
    if re.search(r"\.(?:gov|mil)$", _host_path(church.get("website"))[0]):
        return False
    words = {_stem(w) for t in texts for w in re.findall(r"[a-z]{2,}", _fold(t))}
    site = re.sub(r"[^a-z0-9]", "", re.sub(r"^[a-z]+://(www\.)?", "", _fold(church.get("website")).strip()))

    def on_site(word: str) -> bool:
        short = _SHORT_FORM.get(word)
        # A short word inside a domain is a match only at its start
        # ("ivymemorialbaptistchurch.com"), not anywhere ("ann" in "annunciation").
        return (word in words or (len(word) >= 4 and word in site) or site.startswith(word)
                or (short is not None and (short in words or short in site)))

    # A domain often joins words: "gracewayaustin.org", "leroyum.org".
    raw_name = re.findall(r"[a-z0-9]+", _fold(church.get("name")))
    joined = {a + b for a, b in zip(raw_name, raw_name[1:]) if len(a + b) >= 6 and a + b in site}

    def named(word: str) -> bool:
        return on_site(word) or any(word in j for j in joined)

    name = _identity_words(church.get("name"))
    street = _identity_words(church.get("address")) - _DIRECTIONS
    city = _identity_words(church.get("city"))
    city_joined = "".join(re.findall(r"[a-z0-9]+", _fold(church.get("city"))))
    street_ok = bool(street) and all(map(on_site, street))
    city_ok = (bool(city) and all(map(on_site, city))) or (len(city_joined) >= 5 and city_joined in site)
    # Neither this record's city nor its street is on the site, and every
    # address the site gives is in another state or country: it is another
    # congregation with the same name (abyssinian.org, New York, for a
    # Nashville record; 2026-11-24 sample). The state, not the city: records
    # often name a neighbouring town (Pine Ridge for a Naples church).
    state = (church.get("state") or "").strip().upper()
    if not (city_ok or street_ok) and state in _US_STATES:
        us = {m.group(1) for t in texts for m in _US_POSTCODE.finditer(t)}
        abroad = any(_AU_POSTCODE.search(t) or _POSTCODE_CA.search(t) for t in texts)
        if (us and state not in us) or (not us and abroad):
            return False
    if name:
        found = [w for w in name if named(w)]
        if len(found) == len(name):
            return not name <= _COMMON_NAME_WORDS or city_ok or street_ok
        return bool(found) and street_ok
    return city_ok


def in_site_scope(church: dict, url: str) -> bool:
    """When the record's website is a path that names this congregation or its
    city ("crosschurch.com/chapel-on-the-creeks/", ".../locations/tempe"), only
    pages under that path are its own; a sibling path is another campus or the
    parent body (2026-11-24 sample: /pinnacle/ pages shown for Chapel on the
    Creeks). A path like "/home" or "/contact" names nothing, and the whole
    site stays in scope."""
    host, path = _host_path(church.get("website"))
    if path and "." in path.rsplit("/", 1)[-1]:
        path = path.rsplit("/", 1)[0] if "/" in path else ""
    words = {w for w in _identity_words(church.get("name")) | _identity_words(church.get("city")) if len(w) >= 4}
    if not path or not any(w in _fold(path) for w in words):
        return True
    page_host, page_path = _host_path(url)
    return page_host != host or page_path == path or page_path.startswith(path + "/")


def campus_is_this_church(campus: str, church_words: set[str]) -> bool:
    """A stated campus is this church's only if every word that identifies it
    is in this church's name, city or address. Sharing the church name is not
    enough: "Grace Church South Campus" is not "Grace Church North Campus". A
    campus we cannot confirm is treated as someone else's and the program is
    not kept."""
    return _tokens(campus) <= church_words


# "College Campus Students", "University Campus Ministry", "Campus Crusade": a
# ministry to students on a school campus, not a campus of this church
# (2026-11-23 pilot: it dropped every program listed beside it).
_SCHOOL_CAMPUS = re.compile(r"\b(college|university|school|seminary)\b", re.I)
_CAMPUS_MINISTRY = re.compile(
    r"\s+(ministry|ministries|students?|outreach|fellowship|crusade|life|groups?)\b", re.I)


def is_church_campus(phrase: str, after: str = "") -> bool:
    return not (_SCHOOL_CAMPUS.search(phrase) or _CAMPUS_MINISTRY.match(after))


def campuses_named(campus: str | None, excerpt: str) -> list[str]:
    if campus:
        return [campus] if is_church_campus(campus) else []
    return [m.group(0) for m in _CAMPUS_IN_TEXT.finditer(excerpt)
            if is_church_campus(m.group(0), excerpt[m.end():])]


# ----- the model's answer, checked against the archive -----------------------------

@dataclass
class Page:
    artifact_id: int
    kind: str
    url: str
    r2_key: str
    content_hash: str | None
    fetched_at: datetime
    raw_sha256: str
    text: str

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


@dataclass
class Checked:
    programs: list[dict] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)

    def drop(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1


def well_formed(obj: Any) -> bool:
    """Only an answer of the asked shape may replace a church's programs; an
    empty list is then a real "none found". Anything else ({}, a string, a
    programs value that is not a list) is a failed answer."""
    return isinstance(obj, dict) and isinstance(obj.get("programs"), list)


def check_programs(obj: Any, pages: list[Page], church: dict) -> Checked:
    """Keep only programs the archived pages support; count what was dropped and why."""
    out = Checked()
    items = obj.get("programs") if isinstance(obj, dict) else None
    if not isinstance(items, list):
        if obj not in (None, {}):
            out.drop("bad_shape")
        return out
    seen: set[tuple] = set()
    church_words = _tokens(church.get("name"), church.get("city"), church.get("address"))
    for item in items[:MAX_PROGRAMS * 2]:
        if not isinstance(item, dict):
            out.drop("bad_shape")
            continue
        # The model classifies every passage it lists (prompt v2); only a
        # program this church runs for these ages is kept.
        category = item.get("category")
        if category != "program":
            out.drop(f"category_{category if category in CATEGORIES else 'missing'}")
            continue
        try:
            n = int(item.get("page"))
        except (TypeError, ValueError):
            n = 0
        if not 1 <= n <= len(pages):
            out.drop("bad_page")
            continue
        page = pages[n - 1]
        raw_excerpt = item.get("excerpt")
        if not isinstance(raw_excerpt, str) or len(normalize_text(raw_excerpt)) < MIN_EXCERPT_CHARS:
            out.drop("too_short")
            continue
        found = locate(raw_excerpt[:MAX_EXCERPT_CHARS], page.text)
        if found is None:
            out.drop("not_found")
            continue
        if found == "ambiguous":
            out.drop("ambiguous")
            continue
        start, end = found
        excerpt = page.text[start:end].replace("\n", " ")
        if not kids_words(excerpt):
            out.drop("not_kids")
            continue

        name = _contains(item.get("name"), excerpt)
        ages = own_ages(name, _contains(item.get("ages_stated"), excerpt), page.text[start:end])
        schedule = _contains(item.get("schedule_stated"), excerpt)
        campus = _contains(item.get("campus_stated"), excerpt)
        if campus and not is_church_campus(campus):
            campus = None

        # The program's own words must make it a kids/youth program; with no
        # stated name, the whole excerpt is its own words.
        clause = own_clause(name, page.text[start:end])
        if not (kids_words(clause) or (ages and stated_age_bands(ages))):
            out.drop("not_kids")
            continue
        if (not name and _LIFE_SPAN.search(excerpt)) or (name and _STAFF_TITLE.search(name)):
            out.drop("not_a_program")
            continue
        if name and _ADULT_NAME.search(name) and not _PARENTS_NIGHT_OUT.search(name):
            out.drop("adult")
            continue
        if _COMING_SOON.search(excerpt) and not schedule and not _MEETS.search(excerpt):
            out.drop("not_offered")
            continue
        if _NOT_OFFERED.search(clause):
            out.drop("not_offered")
            continue

        years = [int(y) for y in _YEAR.findall(" ".join(filter(None, [schedule, excerpt])))]
        if years and max(years) < page.fetched_at.year:
            out.drop("stale")
            continue
        if is_dated(page.text, start, end):
            out.drop("dated_event")
            continue
        if _PAUSED.search(clause) or is_status_next(name, page.text[start:end]):
            out.drop("paused")
            continue
        reason = not_a_weekly_program(name, excerpt, heading_above(page.text, start), church.get("name"),
                                      after=page.text[end:end + _AFTER_CHARS])
        if reason:
            out.drop(reason)
            continue
        if not all(campus_is_this_church(c, church_words) for c in campuses_named(campus, excerpt)) \
                or is_other_location(page.text, start, church):
            out.drop("other_campus")
            continue

        own_words = " ".join(filter(None, [name, ages])) or excerpt
        proposed = {b for b in item.get("age_bands") or [] if isinstance(b, str) and b in AGE_BANDS} \
            if isinstance(item.get("age_bands"), list) else set()
        bands = (proposed & supported_age_bands(own_words)) | stated_age_bands(ages or "")
        program_type = item.get("type") if item.get("type") in PROGRAM_TYPES else None
        if program_type and not supports_type(program_type, excerpt):
            program_type = None
        if program_type == "during_service" and _OUTSIDE_SERVICE.search(excerpt) and not _DURING.search(excerpt):
            program_type = None

        # Last, so every other rule still reports its own reason.
        if REQUIRE_NAME and not name:
            out.drop("unnamed")
            continue
        key = (page.artifact_id, start) if not name else (name.lower(), program_type, tuple(sorted(bands)))
        if key in seen:
            out.drop("duplicate")
            continue
        seen.add(key)
        if len(out.programs) >= MAX_PROGRAMS:
            out.drop("over_limit")
            continue
        out.programs.append({
            "program_type": program_type,
            "age_bands": sorted(bands, key=["preschool", "children", "youth", "young_adult"].index),
            "name_stated": name,
            "ages_stated": ages,
            "schedule_stated": schedule,
            "campus_stated": campus,
            "excerpt": excerpt,
            "excerpt_start": start,
            "excerpt_end": end,
            "source_url": page.url,
            "artifact_id": page.artifact_id,
            "r2_key": page.r2_key,
            "content_hash": page.content_hash,
            "raw_sha256": page.raw_sha256,
            "text_sha256": page.text_sha256,
            "page_fetched_at": page.fetched_at,
        })
    return out


# ----- one church ------------------------------------------------------------------

LLMCall = Callable[..., Awaitable[dict[str, Any]]]


@dataclass
class Gathered:
    pages: list[Page]
    unreadable: int = 0
    missing: int = 0
    out_of_scope: int = 0
    # Text of every page read, with or without program words: the homepage
    # footer or contact page is where a site names its church and street.
    texts: list[str] = field(default_factory=list)


def _read_pages(r2: r2mod.R2Client, target: dict) -> Gathered:
    """Archived pages with any program word, in the SQL's priority order."""
    out = Gathered(pages=[])
    for artifact_id, kind, url, key, chash, fetched_at in zip(
        target["artifact_ids"], target["kinds"], target["urls"], target["r2_keys"],
        target["content_hashes"], target["fetched_ats"],
    ):
        if not in_site_scope(target, url):
            out.out_of_scope += 1
            continue
        try:
            raw = r2.get_html(key)
        except r2mod.R2NotFound:
            out.missing += 1
            continue
        except r2mod.R2Error as e:
            log.warning("programs: R2 get failed for %s: %s", key, e)
            out.unreadable += 1
            continue
        text = page_text(raw)
        out.texts.append(text)
        if text and _KIDS_WORDS.search(text):
            out.pages.append(Page(artifact_id, kind, url, key, chash, fetched_at,
                                  hashlib.sha256(raw).hexdigest(), text))
    return out


def model_input(pages: list[Page], church: dict | None = None) -> str:
    """The pages, under a line naming the church, so the model can tell another
    congregation's or another location's page from this church's (prompt v2)."""
    c = church or {}
    head = (f"=== CHURCH === {c.get('name') or ''} | {c.get('city') or ''}, {c.get('state') or ''}"
            f" | {c.get('address') or ''}")
    parts, used = [head], 0
    for n, page in enumerate(pages, 1):
        if used >= MAX_INPUT_CHARS:
            break
        body = page.text[: min(MAX_PAGE_CHARS, MAX_INPUT_CHARS - used)]
        used += len(body)
        parts.append(f"=== PAGE {n} ({page.kind}) {page.url} ===\n{body}")
    return "\n\n".join(parts)


async def extract_programs_for_church(
    repo: ProgramRepository,
    r2: r2mod.R2Client,
    target: dict,
    *,
    call: LLMCall = call_llm,
    api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Returns the outcome: ok, no_program_text, unconfirmed_site, error,
    missing_archive or transient. Only ok, no_program_text and unconfirmed_site
    replace earlier programs; every other outcome keeps them. Transient writes nothing, so the church stays due
    for the next run."""
    church_id = target["church_id"]
    input_ids = sorted(target["artifact_ids"])
    got = await asyncio.to_thread(_read_pages, r2, target)
    if got.unreadable:
        return "transient"
    if got.missing:
        # An archived page we cannot read is incomplete input, not a page
        # without programs: keep what was shown and make no call. The empty
        # input set never equals the due set, so the church stays due and is
        # retried once the object is back, but after churches never tried, so a
        # lost object cannot hold the front of every bounded batch.
        await repo.record_program_extraction(
            church_id, [], status="error", programs=None,
            error_detail=f"archived page missing from R2: {got.missing} of {len(input_ids)}",
            pages_read=0, dropped={}, extractor_version=EXTRACTOR_VERSION, model=None)
        return "missing_archive"
    if not site_is_this_church(target, got.texts):
        # Not tied to this record (a denomination-wide site, another parish's
        # site): no call, and nothing from it is shown for this church.
        await repo.record_program_extraction(
            church_id, input_ids, status="unconfirmed_site", programs=[],
            pages_read=len(input_ids), dropped={},
            extractor_version=EXTRACTOR_VERSION, model=None)
        return "unconfirmed_site"
    if not got.pages:
        # Nothing on these pages is about children or youth: no call, no cost.
        # Earlier programs are cleared: the pages that stated them have changed.
        await repo.record_program_extraction(
            church_id, input_ids, status="no_program_text", programs=[],
            pages_read=len(input_ids), dropped={},
            extractor_version=EXTRACTOR_VERSION, model=None)
        return "no_program_text"
    try:
        raw = await call(model_input(got.pages, target), api_key=api_key, client=client,
                         model=MODEL, system_prompt=SYSTEM_PROMPT)
    except TransientExtractionError as e:
        log.warning("programs transient failure church=%s: %s", church_id, e)
        return "transient"
    except ExtractionError as e:
        error = str(e)
    else:
        error = None if well_formed(raw) else "answer is not {\"programs\": [...]}"
    if error is not None:
        # Keep whatever was shown before; a bad answer is not evidence of absence.
        # Same input, same model: not re-called until the pages change.
        await repo.record_program_extraction(
            church_id, input_ids, status="error", programs=None, error_detail=error[:500],
            pages_read=len(got.pages), dropped={}, extractor_version=EXTRACTOR_VERSION, model=MODEL)
        return "error"
    checked = check_programs(raw, got.pages, target)
    await repo.record_program_extraction(
        church_id, input_ids, status="ok", programs=checked.programs,
        pages_read=len(got.pages), dropped=checked.dropped,
        extractor_version=EXTRACTOR_VERSION, model=MODEL)
    return "ok"


async def run_program_batch(
    repo: ProgramRepository,
    r2: r2mod.R2Client,
    *,
    limit: int,
    apply: bool,
    call: LLMCall = call_llm,
    church_ids: list[int] | None = None,
    sample_seed: str | None = None,
) -> dict:
    """Dry run (default): how many due churches would cost a model call, read
    from R2 only. Apply: extract each, one transaction per church. Counts only;
    nothing here prints page text, so the output is safe for a public log.

    `church_ids` re-reads exactly those churches, due or not (a rule fix for
    rows already written); `sample_seed` picks the due churches in a seeded
    random order instead of oldest first (an evaluation sample)."""
    targets = await repo.due_for_program_extraction(limit=limit, church_ids=church_ids,
                                                    sample_seed=sample_seed)
    counts = {"due": len(targets), "ok": 0, "no_program_text": 0, "unconfirmed_site": 0, "error": 0,
              "missing_archive": 0, "transient": 0,
              "programs_kept": 0, "would_call_model": 0, "input_chars": 0}
    if not apply:
        for t in targets:
            got = await asyncio.to_thread(_read_pages, r2, t)
            if got.unreadable:
                counts["transient"] += 1
            elif got.missing:
                counts["missing_archive"] += 1
            elif not site_is_this_church(t, got.texts):
                counts["unconfirmed_site"] += 1
            elif got.pages:
                counts["would_call_model"] += 1
                counts["input_chars"] += len(model_input(got.pages, t))
            else:
                counts["no_program_text"] += 1
        return counts
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        for t in targets:
            async with repo.con.transaction():
                outcome = await extract_programs_for_church(repo, r2, t, call=call, client=client)
            counts[outcome] += 1
    counts["programs_kept"] = await repo.count_programs([t["church_id"] for t in targets])
    return counts
