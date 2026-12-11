"""DeepSeek verifier worker: one church per call, tool loop over free search + fetcher.

It follows BRIEF v3.7's fact-by-fact sourcing: every fact the model reports must
name the page it was read on and quote that page verbatim. The model may search
and fetch; directories and social pages are locate-only leads. The finished JSON
is written in the 41-column ``results_TEMPLATE_v3.csv`` shape so
``validate_returns.py`` and ``recheck_sources.py`` can judge it unchanged.

The model is DeepSeek through OpenRouter (the key already in the repo's
``env.local``). Nothing here prints or stores a key.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from search_tools import search
from fetch_tools import FetchSession

ROOT = Path(__file__).resolve().parents[2]
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "deepseek/deepseek-v4-flash"

COLUMNS = [
    "church_id", "entity_type", "status", "status_source_url", "status_source_type", "status_excerpt",
    "current_name", "official_url", "url_evidence", "facebook_page_url", "fb_page_evidence",
    "fb_last_post_date", "street_address", "city", "state", "zip", "address_source_url",
    "address_source_type", "address_excerpt", "address_is_worship_location", "meets_in_building_of",
    "pin_check", "phone", "phone_source_url", "phone_source_type", "phone_excerpt",
    "service_times_verbatim", "service_languages", "service_source_url", "service_source_type",
    "service_excerpt", "kids_program_verbatim", "kids_source_url", "kids_source_type", "kids_excerpt",
    "match_confidence", "duplicate_of_church_id", "notes", "checked_at", "minutes_spent",
]

ENTITY_TYPES = {"congregation", "religious_house", "non_christian", "business", "other", "unknown"}
STATUSES = {"active", "closed", "moved", "merged", "unresolved"}
SOURCE_TYPES = {"own_site", "fb_page", "denomination", "other"}
URL_EVIDENCE = {"address_matches", "phone_matches", "cross_linked", "name_only"}
MATCH_CONF = {"high", "medium", "low"}
WORSHIP = {"yes", "no", "unknown"}
DATE_RE = re.compile(
    r"(?<!\d)20\d\d(?!\d)|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?!\d)"
    r"|(?<!\d)\d{1,2}\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)"
    r"|(?<!\d)\d{1,2}/\d{1,2}(?!\d)", re.I)

SYSTEM_PROMPT = """You are a careful church-research verifier for ChurchMap. Research ONE congregation and return ONE JSON object.

Today is {today} (UTC). A fact is only current if a source states it within the last 12 months.

Hard rules:
- Every quoted excerpt must be copied exactly from text you saw with fetch_page on the cited URL. A search snippet is a lead, never an excerpt.
- Search results marked kind "directory" or "social" (churchfinder, oursweb, thechurchmap, chamberofcommerce, mapquest, facebook, youtube, ...) are locate-only. Use them to find the congregation's own website or denomination page. NEVER cite them as a source URL or excerpt.
- Never fetch or cite facebook, instagram, youtube, vimeo. A Facebook page may be named in notes as a lead only.
- Never invent an address, phone, time, language or date. Blank beats guessing. Do not infer language from a name.
- `official_url` is the congregation's own website (never facebook.com).

Research steps:
1. Search for the congregation's own website in the given city. Open candidates with fetch_page and confirm the page is about THIS congregation in THIS city (name and city visible).
2. Find dated activity: events, calendar, news, sermons, bulletins. status="active" only when a dated page is visible within 12 months; status_source_url is that exact page and status_excerpt contains the visible date plus its text (<=200 chars). A copyright year, a metadata timestamp (2026-01-01T10:00), or a video channel is NOT activity. If nothing dated within 12 months, status="unresolved".
3. Address, phone, service times, children's program: only when the church states them. street_address must start with a house number. For service times the service_excerpt must contain the times. Languages only when the page states them.
4. Identity: current_name as the congregation writes it. url_evidence is "name_only" unless the page itself ties the name to the address or phone you report ("address_matches"/"phone_matches") or links your site and page ("cross_linked").
5. Notes: say what you searched and any conflict. If status is "unresolved", notes MUST contain exactly one line:
   activity checked: events=<url|none>; news=<url|none>; sermons=<url|none>; bulletin=<url|none>; newest date seen=<date|none>
   Add `facebook=<url|none>` if you saw a Page.
6. Only after 5-10 useful pages, or when further search is unlikely to help, stop and answer.

Reply with ONLY a JSON object (no prose, no code fence) with exactly these keys:
entity_type (congregation|religious_house|non_christian|business|unknown),
status (active|closed|moved|merged|unresolved),
status_source_url, status_source_type (own_site|denomination|other), status_excerpt,
current_name, official_url, url_evidence (address_matches|phone_matches|cross_linked|name_only),
street_address, zip, address_source_url, address_source_type, address_excerpt,
address_is_worship_location (yes|no|unknown),
phone, phone_source_url, phone_source_type, phone_excerpt,
service_times_verbatim, service_languages, service_source_url, service_source_type, service_excerpt,
kids_program_verbatim, kids_source_url, kids_source_type, kids_excerpt,
match_confidence (high|medium|low), notes.
Use "" for anything you cannot source."""

TOOL_SCHEMA = [
    {"type": "function", "function": {
        "name": "search_web",
        "description": "Search the web for a church's own site or a denomination page. Returns title, url, kind (own_site/directory/social/other) and snippet.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "fetch_page",
        "description": "Fetch one public page (robots-aware) and return its visible text. Use it to read a candidate site and copy exact excerpts.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
]


def load_key() -> str | None:
    for env in ("OPENROUTER_API_KEY",):
        if os.environ.get(env):
            return os.environ[env]
    path = ROOT / "env.local"
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip().lower() in ("open_router_key", "openrouter_api_key", "openrouter_key"):
            return v.strip().strip('"').strip("'")
    return None


class Chat:
    def __init__(self, key: str, model: str = DEFAULT_MODEL):
        self.key = key
        self.model = model
        self.cost = 0.0
        self.calls = 0
        self.tokens = {"prompt": 0, "completion": 0}

    def complete(self, messages: list[dict], tools: list[dict] | None, max_tokens: int = 2500,
                 temperature: float = 0.2) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "usage": {"include": True},
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        data = json.dumps(payload).encode()
        req = urllib.request.Request(OPENROUTER_URL, data=data, headers={
            "Authorization": "Bearer %s" % self.key,
            "Content-Type": "application/json",
            "HTTP-Referer": "https://churchmap.vercel.app",
            "X-Title": "ChurchMap DeepSeek verifier pilot",
        })
        last_err = None
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    body = json.load(r)
                usage = body.get("usage") or {}
                self.cost += float(usage.get("cost") or 0.0)
                self.calls += 1
                self.tokens["prompt"] += int(usage.get("prompt_tokens") or 0)
                self.tokens["completion"] += int(usage.get("completion_tokens") or 0)
                return body["choices"][0]["message"]
            except urllib.error.HTTPError as e:
                last_err = "%s %s" % (e.code, e.read()[:200])
                time.sleep(2 + attempt * 3)
            except Exception as e:  # network/JSON
                last_err = "%s %s" % (type(e).__name__, str(e)[:160])
                time.sleep(2 + attempt * 3)
        raise RuntimeError("OpenRouter failed after retries: %s" % last_err)


def _extract_json(text: str) -> dict | None:
    if not text:
        return None
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    while start != -1:
        depth, end = 0, -1
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end != -1:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
        start = text.find("{", start + 1)
    return None


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        return str(v)
    return re.sub(r"\s+", " ", str(v)).strip()


def _excerpt(v) -> str:
    v = _s(v)
    if len(v) <= 200:
        return v
    cut = v[:200]
    sp = cut.rfind(" ")
    return cut[:sp] if sp >= 140 else cut


def _url(v) -> str:
    v = _s(v)
    return v if re.match(r"^https?://", v) else ""


def _enum(v, allowed: set, default: str = "") -> str:
    v = _s(v).lower()
    return v if v in allowed else default


def build_user_prompt(row: dict) -> str:
    parts = [
        "Congregation record (public directory data; the street and denomination are leads, not evidence):",
        "- name: %s" % row.get("name", ""),
        "- city: %s, %s" % (row.get("city", ""), row.get("state", "")),
    ]
    if row.get("known_street"):
        parts.append("- known street (lead): %s" % row["known_street"])
    if row.get("directory_denomination"):
        parts.append("- denomination in the directory (lead): %s" % row["directory_denomination"])
    if row.get("known_phone"):
        parts.append("- phone in the directory (lead): %s" % row["known_phone"])
    parts.append("Find this congregation's own site or a denomination page, then report the facts BRIEF v3.7 allows.")
    return "\n".join(parts)


def run_row(row: dict, chat: Chat, session: FetchSession, today: str, max_steps: int = 10,
            trace_path: Path | None = None) -> dict:
    t0 = time.time()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(today=today)},
        {"role": "user", "content": build_user_prompt(row)},
    ]
    trace = []
    fetched = {}
    steps = 0
    parsed = None
    nudged = False
    raw_final = ""
    for step in range(max_steps):
        steps = step + 1
        try:
            msg = chat.complete(messages, TOOL_SCHEMA)
        except RuntimeError as e:
            trace.append({"error": str(e)})
            break
        if step >= max_steps - 2 and not nudged:
            nudged = True
            messages.append({"role": "user", "content": "You have gathered enough. Output the JSON object now with the facts you can source; use \"\" for the rest."})
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tool_calls})
            for tc in tool_calls:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                if name == "search_web":
                    result = search(args.get("query", ""), max_results=8)
                    payload = {"results": result}
                    trace.append({"tool": "search", "query": args.get("query", ""), "n": len(result),
                                  "kinds": sorted({r["kind"] for r in result})})
                elif name == "fetch_page":
                    url = args.get("url", "")
                    res = session.fetch(url)
                    if res.get("verdict") == "fetched":
                        fetched[url] = res.get("text") or ""
                        fetched[res.get("final_url") or url] = res.get("text") or ""
                        payload = {"verdict": "fetched", "final_url": res.get("final_url"), "text": res["text"]}
                        trace.append({"tool": "fetch", "url": url, "verdict": "fetched",
                                      "final_url": res.get("final_url"), "chars": len(res["text"])})
                    else:
                        payload = {"verdict": res.get("verdict"), "note": res.get("note", ""),
                                   "final_url": res.get("final_url", url)}
                        trace.append({"tool": "fetch", "url": url, "verdict": res.get("verdict"),
                                      "note": res.get("note", "")})
                else:
                    payload = {"error": "unknown tool"}
                messages.append({"role": "tool", "tool_call_id": tc["id"],
                                 "content": json.dumps(payload, ensure_ascii=False)[:60000]})
            continue
        parsed = _extract_json(msg.get("content") or "")
        if parsed is not None:
            break
        # Model answered with prose: ask for the JSON only, once more.
        messages.append({"role": "assistant", "content": msg.get("content") or ""})
        messages.append({"role": "user", "content": "Reply with ONLY the JSON object described, no prose."})

    if parsed is None:
        # Last chance: one tool-free call to force a JSON summary from what it read.
        try:
            messages.append({"role": "user", "content": "Stop researching. Output ONLY the JSON object now from what you have. Use \"\" where unsourced."})
            msg = chat.complete(messages, None, max_tokens=3000, temperature=0.0)
            raw_final = msg.get("content") or ""
            parsed = _extract_json(raw_final)
        except RuntimeError as e:
            raw_final = "error: %s" % e
            parsed = None
    if parsed is None:
        parsed = {"status": "unresolved", "notes": "worker produced no parseable JSON"}

    out = normalize(parsed, row, max(1, int(round((time.time() - t0) / 60.0))), fetched)
    if trace_path:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        trace_path.write_text(json.dumps({"church_id": row.get("church_id"), "steps": steps,
                                          "trace": trace, "raw_final": (raw_final or "")[:2000], "out": out},
                                         indent=1, ensure_ascii=False),
                              encoding="utf-8")
    out["_steps"] = steps
    out["_seconds"] = round(time.time() - t0, 1)
    return out


def normalize(p: dict, row: dict, minutes: int, fetched: dict[str, str]) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = _s(p.get("notes"))

    def group(prefix: str, value_key: str | None = None) -> dict:
        val = _s(p.get(value_key or prefix))
        url = _url(p.get(prefix + "_source_url"))
        stype = _enum(p.get(prefix + "_source_type"), SOURCE_TYPES)
        ex = _excerpt(p.get(prefix + "_excerpt"))
        # A fact that cites a page the worker never fetched is not sourced; drop it.
        if val and url and fetched and url not in fetched:
            notes_extra.append("%s left blank: cited page was not fetched" % prefix)
            val, ex = "", ""
        return {value_key or prefix: val, prefix + "_source_url": url,
                prefix + "_source_type": stype if url else "", prefix + "_excerpt": ex if val else ""}

    notes_extra: list[str] = []
    entity = _enum(p.get("entity_type"), ENTITY_TYPES, "unknown")
    status = _enum(p.get("status"), STATUSES, "unresolved")
    out = {c: "" for c in COLUMNS}
    out["church_id"] = _s(row.get("church_id"))
    out["entity_type"] = entity
    out["status"] = status
    out["status_source_url"] = _url(p.get("status_source_url"))
    out["status_source_type"] = _enum(p.get("status_source_type"), SOURCE_TYPES) if out["status_source_url"] else ""
    out["status_excerpt"] = _excerpt(p.get("status_excerpt")) if out["status_source_url"] else ""
    if status not in ("active", "closed", "moved", "merged"):
        out["status_source_url"] = ""
        out["status_source_type"] = ""
        out["status_excerpt"] = ""

    out["current_name"] = _s(p.get("current_name")) or _s(row.get("name"))
    official = _url(p.get("official_url"))
    if "facebook.com" in official:
        if official:
            notes_extra.append("facebook lead in notes")
        official = ""
    out["official_url"] = official
    out["url_evidence"] = _enum(p.get("url_evidence"), URL_EVIDENCE, "name_only" if official else "")
    out["match_confidence"] = _enum(p.get("match_confidence"), MATCH_CONF, "low")
    if out["match_confidence"] == "high" and out["url_evidence"] == "name_only":
        out["match_confidence"] = "medium"

    street = _s(p.get("street_address"))
    if street and not re.match(r"^\d", street):
        notes_extra.append("street address dropped: no leading house number")
        street = ""
    out["street_address"] = street
    out["zip"] = _s(p.get("zip")) if re.fullmatch(r"\d{5}", _s(p.get("zip"))) else ""
    out["city"] = _s(row.get("city"))
    out["state"] = _s(row.get("state"))
    ad_url = _url(p.get("address_source_url"))
    ad_ex = _excerpt(p.get("address_excerpt")) if street else ""
    if street and ad_url and fetched and ad_url not in fetched:
        notes_extra.append("address left blank: cited page was not fetched")
        street, ad_url, ad_ex = "", "", ""
    out["street_address"] = street
    out["address_source_url"] = ad_url if street else ""
    out["address_source_type"] = _enum(p.get("address_source_type"), SOURCE_TYPES) if street and ad_url else ""
    out["address_excerpt"] = ad_ex
    out["address_is_worship_location"] = _enum(p.get("address_is_worship_location"), WORSHIP, "unknown")
    out["pin_check"] = "unknown"

    phone = _s(p.get("phone"))
    ph_url = _url(p.get("phone_source_url"))
    ph_ex = _excerpt(p.get("phone_excerpt")) if phone else ""
    if phone and ph_url and fetched and ph_url not in fetched:
        notes_extra.append("phone left blank: cited page was not fetched")
        phone, ph_url, ph_ex = "", "", ""
    out["phone"] = phone
    out["phone_source_url"] = ph_url if phone else ""
    out["phone_source_type"] = _enum(p.get("phone_source_type"), SOURCE_TYPES) if phone and ph_url else ""
    out["phone_excerpt"] = ph_ex

    for prefix, key in (("service", "service_times_verbatim"), ("kids", "kids_program_verbatim")):
        val = _s(p.get(key))
        url = _url(p.get(prefix + "_source_url"))
        ex = _excerpt(p.get(prefix + "_excerpt")) if val else ""
        if val and url and fetched and url not in fetched:
            notes_extra.append("%s left blank: cited page was not fetched" % prefix)
            val, url, ex = "", "", ""
        out[key] = val
        out[prefix + "_source_url"] = url if val else ""
        out[prefix + "_source_type"] = _enum(p.get(prefix + "_source_type"), SOURCE_TYPES) if val and url else ""
        out[prefix + "_excerpt"] = ex
    out["service_languages"] = _s(p.get("service_languages"))
    out["notes"] = " ".join(x for x in [notes] + notes_extra if x)
    out["checked_at"] = now
    out["minutes_spent"] = str(max(1, minutes))
    return out
