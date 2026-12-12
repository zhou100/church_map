"""DeepSeek verifier worker: one church per call, tool loop over free search + fetcher.

Two modes share the same tools and BRIEF v3.7 sourcing rules:

* ``verify``  -> ``results_TEMPLATE_v3.csv`` rows (does it meet, address, phone,
  service times, kids), accepted by ``validate_returns.py`` + ``recheck_sources.py``.
* ``worship`` -> ``worship_location_W_TEMPLATE.csv`` rows (is the recorded street
  where Sunday worship happens; if not, where), accepted by re-check plus the
  TASK.md rules.

The model is DeepSeek through OpenRouter (the key already in the repo's
``env.local``). Nothing here prints or stores a key.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from search_tools import search_with_backend
from fetch_tools import FetchSession

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "muse_handoff"))
import validate_returns as vr  # stdlib only; gives the project's own street matcher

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

WORSHIP_COLUMNS = [
    "subject_type", "subject_id", "address_is_worship_location", "worship_street_address",
    "worship_city", "worship_zip", "source_url", "source_type", "excerpt", "checked_at", "notes",
]

ENTITY_TYPES = {"congregation", "religious_house", "non_christian", "business", "other", "unknown"}
STATUSES = {"active", "closed", "moved", "merged", "unresolved"}
SOURCE_TYPES = {"own_site", "fb_page", "denomination", "other"}
URL_EVIDENCE = {"address_matches", "phone_matches", "cross_linked", "name_only"}
MATCH_CONF = {"high", "medium", "low"}
WORSHIP = {"yes", "no", "unknown"}
WORSHIP_CONTEXT = re.compile(
    r"\b(worship|worship service|services?|mass|masses|sunday|join us|gather|meet|meets|visit|location|located|"
    r"directions|campus|sanctuary|come)\b", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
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
- `official_url` is the congregation's own website (never facebook.com). An excerpt is never longer than 200 characters.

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
Use "" for anything you cannot source. Never put an email address in any field."""

SYSTEM_PROMPT_WORSHIP = """You are a careful church-research verifier for ChurchMap. For ONE congregation, decide whether the recorded street address is where Sunday worship happens.

Today is {today} (UTC).

Hard rules:
- Every excerpt must be copied exactly from text you saw with fetch_page on the cited source_url. A search snippet is a lead, never an excerpt. Keep it under 200 characters.
- Search results marked kind "directory" or "social" (churchfinder, oursweb, thechurchmap, chamberofcommerce, mapquest, facebook, youtube, ...) are locate-only: never cite them as source_url or excerpt.
- Never fetch or cite facebook, instagram, youtube, vimeo.
- Use the congregation's own website or its denomination's page. Do not infer; sources must settle it. Never put an email address in any field.

Answer one of:
- "yes": the recorded address IS where Sunday worship happens. The excerpt must show that address in a worship/visit/location context ("Join us Sundays at 10am at 123 Main St"), not just a bare footer address.
- "no": they worship elsewhere. Give the worship address in full (house number + every street word) in worship_street_address, plus worship_city and a 5-digit worship_zip if stated; the excerpt must state that address.
- "unknown": the sources do not settle it. Say in notes which pages you checked.

Research: search for the congregation's own site in the recorded city; open its visit/location/worship/contact/bulletin pages; confirm the page is about THIS congregation in THIS city. 5-10 useful pages is enough.

Reply with ONLY a JSON object (no prose, no code fence):
address_is_worship_location (yes|no|unknown), worship_street_address, worship_city, worship_zip,
source_url, source_type (own_site|denomination|other), excerpt, notes.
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
    v = EMAIL_RE.sub("[removed]", _s(v))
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


def build_worship_prompt(row: dict) -> str:
    return "\n".join([
        "Congregation record (public directory data):",
        "- name: %s" % row.get("name", ""),
        "- city: %s" % row.get("city", ""),
        "- recorded street_address: %s" % row.get("street_address", ""),
        "- current value: %s" % (row.get("current_value") or "unknown"),
        "- current source (lead only): %s" % row.get("current_source_url", ""),
        "Question: is the recorded street_address the place where Sunday worship happens?",
    ])


def _address_window(street: str, texts: list[tuple[str, str]],
                    require_context: bool = False) -> tuple[str, str]:
    """Find a verbatim <=200-char window that states this full street address.

    With ``require_context`` the window must also read as a worship/visit/location
    statement, so a bare footer or copyright line is not enough (task W).
    """
    if not vr.street_key(street):
        return "", ""

    def ok(text: str) -> bool:
        return vr.excerpt_supports_street(text, street) and (
            not require_context or bool(WORSHIP_CONTEXT.search(text)))
    number = re.match(r"\s*(\d+[A-Za-z]?)", street)
    num = number.group(1) if number else ""
    for url, text in texts:
        if not text:
            continue
        for line in re.split(r"[\n\r]+", text):
            line = re.sub(r"\s+", " ", line).strip()
            if not line:
                continue
            if len(line) <= 200 and ok(line):
                return url, line
            if len(line) > 200 and ok(line):
                idx = line.find(num) if num else -1
                if idx == -1:
                    idx = 0
                start = max(0, idx - 40)
                window = line[start:start + 200].strip()
                if ok(window):
                    return url, window
        if num:
            for m in re.finditer(r"(?<!\d)%s(?!\d)" % re.escape(num), text):
                start = max(0, m.start() - 60)
                window = re.sub(r"\s+", " ", text[start:start + 200]).strip()
                if ok(window):
                    return url, window
    return "", ""


def _compact_repair(chat: Chat, row: dict, pages: list[tuple[str, str]], mode: str, today: str):
    """One fresh, compact call when the tool loop produced no parseable JSON."""
    prompt = build_user_prompt(row) if mode == "verify" else build_worship_prompt(row)
    parts, seen = [prompt], set()
    for url, text in pages:
        if url in seen:
            continue
        seen.add(url)
        if len(seen) > 8:
            break
        parts.append("PAGE %s\n%s" % (url, (text or "")[:1500]))
    parts.append('Return the JSON object now, using only these pages. Use "" where unsourced. '
                 'Do not include an email address.')
    system = (SYSTEM_PROMPT if mode == "verify" else SYSTEM_PROMPT_WORSHIP).format(today=today)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": "\n\n".join(parts)}]
    raw = ""
    for attempt in range(2):
        try:
            msg = chat.complete(messages, None, max_tokens=3000, temperature=0.0)
            raw = msg.get("content") or ""
            parsed = _extract_json(raw)
            if parsed is not None:
                return parsed, raw
        except RuntimeError:
            pass
    return None, raw


def run_row(row: dict, chat: Chat, session: FetchSession, today: str, max_steps: int = 10,
            trace_path: Path | None = None, mode: str = "verify") -> dict:
    t0 = time.time()
    system = (SYSTEM_PROMPT if mode == "verify" else SYSTEM_PROMPT_WORSHIP).format(today=today)
    user = build_user_prompt(row) if mode == "verify" else build_worship_prompt(row)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    trace, pages, page_text = [], [], {}
    steps, parsed, nudged, raw_final = 0, None, False, ""
    for step in range(max_steps):
        steps = step + 1
        if step >= max_steps - 2 and not nudged:
            nudged = True
            messages.append({"role": "user", "content": 'You have gathered enough. Output the JSON object now with the facts you can source; use "" for the rest.'})
        try:
            msg = chat.complete(messages, TOOL_SCHEMA)
        except RuntimeError as e:
            trace.append({"error": str(e)})
            break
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
                    backend, result = search_with_backend(args.get("query", ""), max_results=8)
                    payload = {"results": result}
                    trace.append({"tool": "search", "query": args.get("query", ""), "n": len(result),
                                  "backend": backend, "kinds": sorted({r["kind"] for r in result})})
                elif name == "fetch_page":
                    url = args.get("url", "")
                    res = session.fetch(url)
                    if res.get("verdict") == "fetched":
                        final = res.get("final_url") or url
                        text = res.get("text") or ""
                        pages.append((final, text))
                        page_text[url] = text
                        page_text[final] = text
                        payload = {"verdict": "fetched", "final_url": final, "text": text}
                        trace.append({"tool": "fetch", "url": url, "verdict": "fetched",
                                      "final_url": final, "chars": len(text)})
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
        messages.append({"role": "assistant", "content": msg.get("content") or ""})
        messages.append({"role": "user", "content": "Reply with ONLY the JSON object described, no prose."})

    if parsed is None:
        parsed, raw_final = _compact_repair(chat, row, pages, mode, today)
    if parsed is None:
        parsed = ({"status": "unresolved", "notes": "worker produced no parseable JSON"}
                  if mode == "verify"
                  else {"address_is_worship_location": "unknown",
                        "notes": "worker produced no parseable JSON"})

    minutes = max(1, int(round((time.time() - t0) / 60.0)))
    out = normalize(parsed, row, minutes, page_text) if mode == "verify" \
        else normalize_worship(parsed, row, minutes, page_text)
    if trace_path:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        trace_path.write_text(json.dumps({"church_id": row.get("church_id") or row.get("subject_id"),
                                          "mode": mode, "steps": steps, "trace": trace,
                                          "raw_final": (raw_final or "")[:2000], "out": out},
                                         indent=1, ensure_ascii=False),
                              encoding="utf-8")
    out["_steps"] = steps
    out["_seconds"] = round(time.time() - t0, 1)
    return out


def _fact_group(p, prefix: str, value_key: str, page_text: dict, notes_extra: list[str]) -> dict:
    val = _s(p.get(value_key))
    url = _url(p.get(prefix + "_source_url"))
    ex = _excerpt(p.get(prefix + "_excerpt")) if val else ""
    if val and not url:
        notes_extra.append("%s left blank: no source URL" % prefix)
        val = ""
    if val and url and page_text and url not in page_text:
        notes_extra.append("%s left blank: cited page was not fetched" % prefix)
        val, url, ex = "", "", ""
    return {
        value_key: val,
        prefix + "_source_url": url,
        prefix + "_source_type": _enum(p.get(prefix + "_source_type"), SOURCE_TYPES) if val and url else "",
        prefix + "_excerpt": ex,
    }


def normalize(p: dict, row: dict, minutes: int, page_text: dict[str, str]) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = _s(p.get("notes"))
    notes_extra: list[str] = []
    out = {c: "" for c in COLUMNS}
    out["church_id"] = _s(row.get("church_id"))
    out["entity_type"] = _enum(p.get("entity_type"), ENTITY_TYPES, "unknown")
    out["status"] = _enum(p.get("status"), STATUSES, "unresolved")
    out["status_source_url"] = _url(p.get("status_source_url"))
    out["status_source_type"] = _enum(p.get("status_source_type"), SOURCE_TYPES) if out["status_source_url"] else ""
    out["status_excerpt"] = _excerpt(p.get("status_excerpt")) if out["status_source_url"] else ""
    if out["status"] not in ("active", "closed", "moved", "merged"):
        out["status_source_url"] = out["status_source_type"] = out["status_excerpt"] = ""
    elif not out["status_source_url"]:
        out["status"] = "unresolved"
        out["status_source_url"] = out["status_source_type"] = out["status_excerpt"] = ""
        notes_extra.append("status downgraded to unresolved: no source URL")
    elif out["status"] == "active" and (
            not DATE_RE.search(out["status_excerpt"]) or vr.COPYRIGHT_RE.search(out["status_excerpt"])):
        out["status"] = "unresolved"
        out["status_source_url"] = out["status_source_type"] = out["status_excerpt"] = ""
        notes_extra.append("status downgraded to unresolved: excerpt has no activity date (or is a copyright line)")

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
    ad_url = _url(p.get("address_source_url"))
    ad_ex = _excerpt(p.get("address_excerpt")) if street else ""
    if street and not ad_url:
        notes_extra.append("address left blank: no source URL")
        street = ""
    if street and ad_url and page_text and ad_url not in page_text:
        notes_extra.append("address left blank: cited page was not fetched")
        street, ad_url, ad_ex = "", "", ""
    # Hygiene: the excerpt must state the full street (house number + street words).
    if street and (not ad_ex or not vr.excerpt_supports_street(ad_ex, street)):
        rep_url, rep_ex = _address_window(street, [(ad_url, page_text.get(ad_url, ""))]) if ad_url else ("", "")
        if rep_ex:
            ad_ex = rep_ex
        else:
            notes_extra.append("address left blank: excerpt does not state the full street")
            street, ad_url, ad_ex = "", "", ""
    out["street_address"] = street
    out["zip"] = _s(p.get("zip")) if re.fullmatch(r"\d{5}", _s(p.get("zip"))) else ""
    out["city"] = _s(row.get("city"))
    out["state"] = _s(row.get("state"))
    out["address_source_url"] = ad_url if street else ""
    out["address_source_type"] = _enum(p.get("address_source_type"), SOURCE_TYPES) if street and ad_url else ""
    out["address_excerpt"] = ad_ex
    out["address_is_worship_location"] = _enum(p.get("address_is_worship_location"), WORSHIP, "unknown")
    out["pin_check"] = "unknown"

    out.update(_fact_group(p, "phone", "phone", page_text, notes_extra))
    out.update(_fact_group(p, "service", "service_times_verbatim", page_text, notes_extra))
    out["service_languages"] = _s(p.get("service_languages"))
    out.update(_fact_group(p, "kids", "kids_program_verbatim", page_text, notes_extra))

    out["notes"] = " ".join(x for x in [notes] + notes_extra if x)
    out["checked_at"] = now
    out["minutes_spent"] = str(max(1, minutes))
    return out


def normalize_worship(p: dict, row: dict, minutes: int, page_text: dict[str, str]) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = _s(p.get("notes"))
    notes_extra: list[str] = []
    ans = _enum(p.get("address_is_worship_location"), WORSHIP, "unknown")
    url = _url(p.get("source_url"))
    ex = _excerpt(p.get("excerpt"))
    if url and page_text and url not in page_text:
        notes_extra.append("cited page was not fetched; answer downgraded")
        url, ex = "", ""
    if not url:
        ans = "unknown"

    recorded = _s(row.get("street_address"))
    ws = _s(p.get("worship_street_address"))
    wc = _s(p.get("worship_city"))
    wz = _s(p.get("worship_zip"))

    def window_for(street: str, require_context: bool = False) -> str:
        if not street or not url:
            return ""
        _, found = _address_window(street, [(url, page_text.get(url, ""))], require_context=require_context)
        return found

    if ans == "yes":
        if not (vr.excerpt_supports_street(ex, recorded) and WORSHIP_CONTEXT.search(ex)):
            ex2 = window_for(recorded, require_context=True)
            if ex2:
                ex = ex2
            else:
                ans = "unknown"
                notes_extra.append("answer downgraded to unknown: cited excerpt does not state the recorded street in a worship/location context")
        ws = wc = wz = ""
    elif ans == "no":
        if not ws or not re.match(r"^\d", ws):
            ans = "unknown"
            ws = wc = wz = ""
            notes_extra.append("answer downgraded to unknown: no full worship street")
        elif not vr.excerpt_supports_street(ex, ws):
            ex2 = window_for(ws)
            if ex2:
                ex = ex2
            else:
                ans = "unknown"
                ws = wc = wz = ""
                notes_extra.append("answer downgraded to unknown: excerpt does not state the full worship street")
    else:
        ws = wc = wz = ""

    if ans != "no":
        ws = wc = wz = ""
    out = {c: "" for c in WORSHIP_COLUMNS}
    out.update({
        "subject_type": _s(row.get("subject_type")),
        "subject_id": _s(row.get("subject_id")),
        "address_is_worship_location": ans,
        "worship_street_address": ws,
        "worship_city": wc,
        "worship_zip": wz if re.fullmatch(r"\d{5}", wz) else "",
        "source_url": url,
        "source_type": _enum(p.get("source_type"), SOURCE_TYPES) if url else "",
        "excerpt": ex,
        "checked_at": now,
        "notes": " ".join(x for x in [notes] + notes_extra if x),
    })
    return out
