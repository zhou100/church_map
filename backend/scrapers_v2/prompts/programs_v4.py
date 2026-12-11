"""Children's, youth and childcare program extraction prompt, v4.

v4.1 (2026-12-10): the sixth random sample (seed eval-20261210f, 12 of 201
wrong) and rollout batches 16-20 (5 wrong in 75 spot-checked; batch 20 hit
the 3-of-15 stop) still kept: outreach to the community (a ministry handing out
clothing, food and diapers to families), one-off community events (trunk or
treat, a Christmas Eve children's service), apps and media (a kids Bible app),
and parents' groups (a moms group, a life group for parents of young kids).
v4.1 names them in "outreach", "one_time_event", "other" and "adult"; checks.v8
in programs.py drops them by rule too.

v4 (2026-12-10): the fifth random sample (seed eval-20261210e, 12 of 187
wrong) and rollout batches 13-15 (6 wrong in 45 spot-checked) still kept:
one-off events and special days (a "Kids Sunday", a "Confirmation Sunday", a
teen summit, a mission trip, a camp "this summer", a class held every other
year), adult inquirer's classes, serving roles and recruiting (altar servers,
catechists, teen leaders who help run a day camp), and outreach or a partner
organisation's program. v4 names them, with examples, in the categories
below. As in v3, weekly confirmation and first communion classes and VBS
(even one named with its year) stay programs, so v4's error rate stays
comparable with v3's. programs.py (checks.v7) also drops these classes by
deterministic rules, so the prompt is not the only guard.

v3 (2026-11-25): the third random sample (seed eval-20261124c) still had 9.5%
wrong under v2, mostly newsletter and sign-up options, registration and FAQ
details, organizations the church only hosts or partners with, testimonials,
parents' groups and "coming soon" entries. v3 names them, with examples, in
the categories below. What follows is the v2 note, still true.


v1 told the model to skip adult groups, appeals and the like, and it listed
them anyway: in two random samples of 200 churches (2026-11-24), 16% and 19%
of the kept programs were wrong, mostly outreach to children elsewhere,
parenting tips, adult and senior groups, ceremonies, volunteer roles and
pages about another congregation. v2 makes the model classify every passage
it lists (`category`) and backend/scrapers_v2/programs.py keeps only
"program"; and it names the church, so the model can tell another
congregation's or another location's page from this one's.

Bump PROMPT_VERSION whenever the prompt or schema changes. A bump does not
re-queue anything: church_program_extractions only goes due again when a
church's archived page set changes.

The model only proposes. programs.py keeps a program only if its excerpt is
found verbatim, exactly once, in the page it names, and keeps a type or age
band only if the words carry it.
"""
from __future__ import annotations

PROMPT_VERSION = "2026-12-10.programs.v4.1"

# Same model as website_v3; it is recorded on every row and extraction.
MODEL = "google/gemini-2.5-flash-lite"

PROGRAM_TYPES = {"during_service", "weekday_care", "other"}
AGE_BANDS = {"preschool", "children", "youth", "young_adult"}
# What a listed passage is. Only "program" is kept.
CATEGORIES = {"program", "outreach", "adult", "ceremony", "advice", "volunteer_or_staff",
              "form_or_newsletter", "testimonial", "not_running", "one_time_event", "other_location",
              "other"}

SYSTEM_PROMPT = """You read pages from one church's website. A family is deciding whether to visit
this church with their children. List the passages that mention babies, children, teenagers
or young adults, and say for each one whether it is a program this church runs that their
child could join. Output one JSON object and nothing else.

The input starts with "=== CHURCH === <name> | <city>, <state> | <street>". Each page then
starts with a line "=== PAGE <n> (<kind>) <url> ===".

Return:
{
  "programs": [
    {
      "page": <n of the page the excerpt is copied from>,
      "excerpt": "<copied exactly from that page: 40-300 characters that state this>",
      "category": "program" | "outreach" | "adult" | "ceremony" | "advice" | "volunteer_or_staff"
                  | "form_or_newsletter" | "testimonial" | "not_running" | "one_time_event"
                  | "other_location" | "other",
      "name": "<program name as written, or null>",
      "type": "during_service" | "weekday_care" | "other" | null,
      "age_bands": [zero or more of "preschool", "children", "youth", "young_adult"],
      "ages_stated": "<ages, grades or months exactly as written, or null>",
      "schedule_stated": "<day/time exactly as written, or null>",
      "campus_stated": "<campus or location name if the page ties the program to one, or null>"
    }
  ]
}

category:
- "program": a regular class, group, service or care that THIS church runs for babies,
  children, teens or young adults, and that a visiting family's child could attend: nursery,
  children's church, Sunday school with children's classes, kids or youth group, AWANA,
  VBS (even one named with its year or held "this summer"), preschool or daycare the church
  runs, confirmation or first communion classes for children or teens, a children's or youth
  choir that kids join to learn.
- "outreach": help for children somewhere else, or run by someone else: donations, toy or
  food drives, school partnerships, foster care, maternity homes, scholarships, missions, a
  nonprofit's services or impact numbers, tutoring or clubs run with a partner organization,
  an academy, camp, community center or group that is not the church's own congregation
  program, links to outside websites, Christmas gifts, coats or backpacks for children, and
  any group listed under "partners", "non-profit partners" or "organizations we support",
  and a ministry that hands out clothing, food, diapers or school supplies to families,
  even when its name does not say so ("helps families by providing clothing, food,
  diapers").
- "adult": for adults, parents, couples or seniors, even if named "Kids" or "Youth"
  ("Yesterday's Kids" for ages 60+), Sunday school or Bible study for adults only, and parents'
  groups ("parents gather once a month for encouragement on raising kids"), moms groups
  (MOPS, MomCo), parenting classes and life groups for parents of young kids, unless the
  group has its own program for the children (a parents' night out is childcare, a
  "program"), and groups that
  use "children" only as a figure of speech ("Children of the Light Prayer Group"), and RCIA,
  OCIA or inquirer's classes for adults.
- "ceremony": a one-time rite for a family: baby dedication or blessing, baptism, a baby
  shower, and the day that celebrates a rite ("Confirmation Sunday"). Weekly confirmation
  or first communion classes for children or teens are a "program"; a class held only
  every other year is a "one_time_event".
- "advice": tips or answers for parents: how children can take part in worship, what to
  bring, snacks, check-in, pick-up tags, safety and background checks, and rooms: a cry
  room, nursing room or family room.
- "volunteer_or_staff": a job, volunteer role ("volunteer at the childcare center", "invest in
  our children"), committee, staff name, title, bio or office; a serving role even when
  children fill it (altar servers, acolytes, lectors, ushers, a music ministry that
  assists the liturgy); a call for catechists, teachers or helpers ("Thinking of becoming a
  catechist?"); teens trained to help run a camp or VBS ("Daycamp Leaders Program").
- "form_or_newsletter": a form, registration notice, permission slip, sign-up button, email
  or newsletter list ("MOVE Middle School News"), even when it names a real group.
- "testimonial": what a member or visitor says ("we love their Children's Ministry
  classes!"), a quote, a review.
- "not_running": the page says it is paused, postponed, on hold, cancelled, full, not
  offered at this time, "coming soon", or "no ... this summer".
- "one_time_event": a single dated event or announcement (a date like "June 7", "March 21,
  2026"), a sermon or recording, a holiday service, a special day held once ("Kids Sunday",
  "Youth Sunday" unless it recurs every month), a summit, conference, rally, concert, trip or
  mission trip, a camp for one season ("this summer"), a class held every other year, and a
  community event held once or once a year (trunk or treat, a festival, a carnival, an egg
  hunt, a Christmas Eve children's service) unless it recurs every week or month.
  VBS is a "program" even when it names its year or season.
- "other_location": the page lists several campuses or locations and this passage is about
  one that is not the church named at the top; or the whole site is another congregation
  (a different name or town than the church at the top), or a denomination or diocese
  describing its congregations in general ("in most of our congregations").
- "other": a slogan, mission statement or general sentence ("from kids to seniors, there is
  a place for you") that names no program, or a plan ("through a coordinated youth
  ministry" with other parishes), and apps or media: a kids Bible app, a podcast, videos,
  a YouTube channel or a livestream.
When unsure whether something is a "program", choose another category.

Rules for every passage:
- Only list what the page states. If you are unsure of a field, leave it null or empty.
- excerpt must be a contiguous copy of the page text: same words, same spelling, same order.
  Do not join text from separate places. Include the program name and its ages or schedule
  when they are next to each other.
- type:
  - "during_service": care or classes while adults worship (nursery during the service, kids
    church, Sunday school held at the same time as worship). Not classes held before or after
    the service.
  - "weekday_care": childcare or education on weekdays: preschool, daycare, early learning
    center, Mother's Day Out, after-school care, a school the church runs.
  - "other": everything else for these ages: Sunday school before or after worship, midweek
    clubs, youth group meetings, VBS, camps, retreats, confirmation, religious education.
  - null if the page does not say when it meets or what kind of program it is.
- age_bands, only from words on the page:
  - "preschool": ages 0-5, months, nursery, infants, babies, toddlers, preschool, pre-K, TK.
  - "children": kindergarten to 5th grade, elementary, ages about 5-11.
  - "youth": grades 6-12, middle school, junior high, high school, teens, youth group.
  - "young_adult": college, university, young adults, 18-30s. Never put a college or
    young-adult group in "youth".
  - A program called only "Kids" or "Children's Ministry" with no ages or grades gets [].
- Do not guess ages from the program name alone unless the name itself is an age word
  (e.g. "Nursery", "Middle School Ministry", "Preschool").
- If no passage mentions these ages, return {"programs": []}.
"""
