"""Offline identity evidence, not independent confirmation of a congregation.

A single, same-site Church JSON-LD entity bound by its stated name stays the
strongest channel; when that is absent, a generic Organization, or unparseable,
the page's plain visible text (footer, navigation, `<address>`, `tel:` links and
contact/visit pages) is used instead. Contacts on a page that cannot be tied to
the reference by name, city or street are not treated as this church's evidence,
though other-state/foreign postcodes are still recorded. Multiple distinct
street addresses abstain instead of picking whichever matches first.

Only a result whose comparable channel agrees is a `match`; only both address
AND phone contradicting blocks extraction. A different office address or second
phone alone is not enough. No network, database writes, or model calls.
Consumers must use allow_extraction and must not relabel a match as verified
activity or a verified worship location.

`check_identity` (one archived page) keeps its identity.v1 signature and return
attributes; `check_identity_pages` accepts several in-scope archived pages.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from html.parser import HTMLParser

from lxml import html as lxml_html

from backend.scrapers_v2.html_text import (
    AU_POSTCODE,
    CA_POSTCODE,
    COMMON_NAME_WORDS,
    DIRECTIONS,
    SHORT_FORM,
    US_POSTCODE,
    US_STATES,
    campus_base_name,
    fold,
    host_path,
    identity_words,
    page_text,
    sanitize_html,
    stem,
)
from muse_handoff.validate_returns import street_key

VERSION = "identity.v3"

_CHURCH_TYPES = {"Church", "https://schema.org/Church", "http://schema.org/Church"}
_STREET_SUFFIXES = (
    "street", "avenue", "boulevard", "drive", "road", "lane", "court",
    "highway", "parkway", "place", "terrace", "plaza", "square", "circle",
    "alley", "expressway", "center",
    "st", "ave", "av", "blvd", "dr", "rd", "ln", "ct", "hwy", "pkwy",
    "pl", "ter", "plz", "sq", "aly", "expy", "ctr",
)
_STREET_SUFFIX = "(?:" + "|".join(_STREET_SUFFIXES) + ")"
_UNIT_WORDS = "(?:suite|ste|unit|apt|bldg|building|floor|fl|room|rm|#)"
# A full address needs a house number + street + city + state, so a bare
# "23 Main Street" sentence is not mistaken for a comparable address. Units
# (Suite/Ste/Unit/Apt/#/Bldg) are recognized and dropped, matching
# validate_returns.street_key; directions and full suffixes are kept, so
# "23 E Main St" never equals "23 W Main Ave" or "123 Main St".
_ADDRESS_RE = re.compile(
    r"(?<![\w])(?<!\d[:.\-/])(?P<num>\d{1,6}[a-z]?)\s+"
    r"(?P<street>[a-z0-9][a-z0-9.'-]*(?:\s+[a-z0-9][a-z0-9.'-]*){0,4}?)\s+"
    r"(?P<suffix>" + _STREET_SUFFIX + r")\b\.?"
    r"(?:\s*,?\s*" + _UNIT_WORDS + r"\s*[a-z0-9-]+)?"
    r"\s*,?\s*"
    r"(?P<city>[a-z][a-z.'-]*(?:\s+[a-z][a-z.'-]*){0,3})\s*,?\s+"
    r"(?P<state>" + "|".join(US_STATES) + r")\b\.?"
    r"(?:\s+(?P<zip>\d{5}(?:-\d{4})?))?",
    re.I,
)
# A valid 10-digit North American phone in visible text; dates, years, ZIP
# codes and shorter runs do not have this shape.
_PHONE_TEXT = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?\(?(\d{3})\)?[\s.\-]?(\d{3})[\s.\-]?(\d{4})(?!\d)")

NON_HTML_DOCUMENT = "non_html_document"
_NON_HTML_SUFFIX = re.compile(r"\.(?:pdf|jpe?g|png|gif|webp|docx?|pptx?|xlsx?|mp3|mp4)$", re.I)
_NON_HTML_MAGIC = (b"%PDF", b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"PK\x03\x04", b"RIFF")


def _is_non_html(raw: bytes, url: str) -> bool:
    """A PDF, image or office file (by leading bytes or URL suffix)."""
    from urllib.parse import urlsplit

    head = raw.lstrip()[:8]
    if any(head.startswith(magic) for magic in _NON_HTML_MAGIC):
        return True
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return bool(_NON_HTML_SUFFIX.search(path)) and b"<html" not in raw[:2048].lower()


_HOUSE_NUMBER = re.compile(r"\d{1,6}[a-z]?")


def _house_number_start(num: str, street: str) -> str:
    """`num street` starting at the last house-number token.

    Visible text runs times and phone tails into addresses ("9:30a Irvine
    5001 Newport Coast Dr", "334-1332 267 N. Mills Ave"): the number nearest
    the street name is the house number. Ordinals ("15th") are street words.
    """
    tokens = [num, *street.split()]
    start = 0
    for index, token in enumerate(tokens[:-1]):
        if _HOUSE_NUMBER.fullmatch(token):
            start = index
    return " ".join(tokens[start:])


def _words(value: object) -> str:
    return " ".join(re.findall(r"[^\W_]+", value.casefold())) if isinstance(value, str) else ""


def _host(url: object) -> str:
    from urllib.parse import urlsplit

    if not isinstance(url, str):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
            return ""
        host = (parsed.hostname or "").lower().removeprefix("www.")
        return host if "." in host else ""
    except ValueError:
        return ""


def _phone(value: object) -> str:
    if not isinstance(value, str):
        return ""
    value = value.removeprefix("tel:").strip()
    if not re.fullmatch(r"\+?[\d ().-]+", value):
        return ""  # extensions / multiple numbers need an explicit interpretation
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def phone_key(value: object) -> str:
    """Stable salted hash of a normalized 10-digit phone, or "" when invalid.

    Routing compares site phones with corpus reference phones through this
    hash so no phone number is ever written to a report or private record.
    """
    digits = _phone(value)
    return hashlib.sha256(("identity.phone:" + digits).encode()).hexdigest() if digits else ""


def _address(value: object) -> tuple[str, str, str] | None:
    if not isinstance(value, dict):
        return None
    street = _words(value.get("streetAddress"))
    city = _words(value.get("addressLocality"))
    state = _words(value.get("addressRegion"))
    if state == "california":
        state = "ca"
    # Keep units and directions; never equate 23 with 123 or E with W.
    if not re.match(r"^\d+[a-z]?\s+\S", street) or not city or not state:
        return None
    aliases = {"street": "st", "road": "rd", "avenue": "ave", "boulevard": "blvd",
               "drive": "dr", "lane": "ln", "court": "ct"}
    street = " ".join(aliases.get(word, word) for word in street.split())
    return street, city, state


class _JSONLD(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.blocks: list[str] = []
        self.current: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type", "").lower() == "application/ld+json":
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            self.blocks.append("".join(self.current))
            self.current = None


def _nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from _nodes(item)
    elif isinstance(value, dict):
        yield value
        for item in value.values():
            if isinstance(item, (dict, list)):
                yield from _nodes(item)


@dataclass(frozen=True)
class IdentityResult:
    verdict: str
    address_matches: bool | None
    phone_matches: bool | None
    reason: str
    raw_sha256: str
    reference_sha256: str
    source_url: str
    fetched_at: str
    checker_version: str = VERSION
    evidence_source: str = "none"
    observed_address_count: int = 0
    observed_phone_count: int = 0
    observed_states: tuple[str, ...] = ()
    observed_foreign_postcode: bool = False
    name_bound: bool = False
    raw_sha256_list: tuple[str, ...] = ()
    # Private keys used only by identity_routing's corpus collision checks:
    # normalized street keys (house number + tokens) and salted phone hashes.
    # They are deliberately left out of report() so no plaintext leaks.
    observed_address_keys: tuple[tuple[str, tuple[str, ...]], ...] = ()
    observed_phone_hashes: tuple[str, ...] = ()

    @property
    def allow_extraction(self) -> bool:
        return self.verdict != "conflict"

    def report(self) -> dict:
        data = asdict(self)
        for private in ("observed_address_keys", "observed_phone_hashes"):
            data.pop(private, None)
        return {**data, "allow_extraction": self.allow_extraction}


# ----- plain visible-HTML evidence -------------------------------------------------


@dataclass(frozen=True)
class _Plain:
    addresses: tuple[dict, ...]
    phones: tuple[str, ...]
    states: tuple[str, ...]
    foreign_postcode: bool
    name_bound: bool


def _in_site_scope(reference: dict, url: str) -> bool:
    """Only pages under a website path that names this congregation are its own.

    Mirrors programs.in_site_scope; a path like "/home" names nothing, so the
    whole host stays in scope.
    """
    host, path = host_path(reference.get("website"))
    if path and "." in path.rsplit("/", 1)[-1]:
        path = path.rsplit("/", 1)[0] if "/" in path else ""
    address = reference.get("address") if isinstance(reference.get("address"), dict) else {}
    words = {w for w in identity_words(reference.get("name")) | identity_words(address.get("addressLocality"))
             if len(w) >= 4}
    if not path or not any(w in fold(path) for w in words):
        return True
    page_host, page_path = host_path(url)
    return page_host != host or page_path == path or page_path.startswith(path + "/")


_DOMAIN_MENTION = re.compile(r"(?<![a-z0-9.-])([a-z0-9][a-z0-9-]{3,})\.(?:org|com|net|church|us|info|co|tv)\b")
_ACRONYM_SKIP = frozenset("of the and de la el at in".split())


def _native_name_on_page(native: object, texts: list[str]) -> bool:
    """A non-Latin native name (e.g. Korean, Chinese) stated on the page."""
    if not isinstance(native, str):
        return False
    compact = "".join(native.split())
    if sum(1 for ch in compact if ord(ch) > 0x2E7F and ch.isalpha()) < 2:
        return False
    return any(compact in "".join(text.split()) for text in texts)


def _acronym_on_site(raw_name: list[str], website: object) -> bool:
    """Initials of the name (>= 4 letters) as a whole host label or path segment.

    "Ventura County Korean Presbyterian Church" -> vckpc.example.net, or
    "/sbpc/" on a hosting service. Only the page's own URL counts, never the
    old domain of a redirect.
    """
    host, path = host_path(website if isinstance(website, str) else None)
    labels = set(host.split(".")) | set(path.split("/"))
    for words in (raw_name, [w for w in raw_name if w not in _ACRONYM_SKIP]):
        acronym = "".join(w[0] for w in words if w)
        if len(acronym) >= 4 and acronym in labels:
            return True
    return False


def _name_bound(reference: dict, texts: list[str]) -> bool:
    """Whether this site is tied to the reference by name, city or street.

    Mirrors the name/city/street part of programs.site_is_this_church (shared
    words, short forms and joined domains); a name made only of common words
    ("Grace", "Mount Zion") needs the city or street as well. Shared-site and
    government-site rejection are card 2's C1 job, not this binding check.
    """
    website = reference.get("website")
    address = reference.get("address") if isinstance(reference.get("address"), dict) else {}
    folded_texts = [fold(t) for t in texts]
    words = {stem(w) for t in folded_texts for w in re.findall(r"[a-z]{2,}", t)}
    site = re.sub(r"[^a-z0-9]", "", re.sub(r"^[a-z]+://(www\.)?", "", fold(website).strip()))
    # Domains written in the page text ("STOCKTONBANSUKCHURCH.ORG" on a hosted
    # page) carry the name as one joined word.
    mentioned = {m.replace("-", "") for t in folded_texts for m in _DOMAIN_MENTION.findall(t)}

    def on_site(word: str) -> bool:
        short = SHORT_FORM.get(word)
        return (word in words or (len(word) >= 4 and word in site) or site.startswith(word)
                or (len(word) >= 4 and any(word in label for label in mentioned))
                or (short is not None and (short in words or short in site)))

    # The full name, and the name without a campus suffix ("- Dublin Campus")
    # or trailing own city: either one binding is enough.
    full = reference.get("name")
    base = campus_base_name(full, address.get("addressLocality"))
    raw_names = [re.findall(r"[a-z0-9]+", fold(full)), re.findall(r"[a-z0-9]+", base)]
    joined = {a + b for raw in raw_names for a, b in zip(raw, raw[1:])
              if len(a + b) >= 6 and (a + b in site or any(a + b in label for label in mentioned))}

    def named(word: str) -> bool:
        return on_site(word) or any(word in j for j in joined)

    if _native_name_on_page(reference.get("native_name"), texts) \
            or any(_acronym_on_site(raw, website) for raw in raw_names):
        return True
    street = identity_words(address.get("streetAddress")) - DIRECTIONS
    city = identity_words(address.get("addressLocality"))
    city_joined = "".join(re.findall(r"[a-z0-9]+", fold(address.get("addressLocality"))))
    street_ok = bool(street) and all(map(on_site, street))
    city_ok = (bool(city) and all(map(on_site, city))) or (len(city_joined) >= 5 and city_joined in site)

    def bound(name: set[str]) -> bool:
        found = [w for w in name if named(w)]
        if len(found) == len(name):
            return not name <= COMMON_NAME_WORDS or city_ok or street_ok
        return bool(found) and street_ok

    names = [n for n in (identity_words(full), identity_words(base)) if n]
    if names:
        return any(bound(name) for name in names)
    return city_ok


def _tel_phones(raw: bytes) -> set[str]:
    """Numbers stated in `<a href="tel:...">` links."""
    try:
        doc = lxml_html.document_fromstring(sanitize_html(raw))
    except Exception:
        return set()
    out: set[str] = set()
    for anchor in doc.iter("a"):
        href = anchor.get("href")
        if isinstance(href, str) and href.strip().lower().startswith("tel:"):
            value = _phone(href.strip()[4:])
            if value:
                out.add(value)
    return out


def _page_contacts(raw: bytes, text: str) -> tuple[list[dict], set[str], set[str], bool]:
    flat = " ".join(text.split())
    lower = flat.lower()
    addresses: dict[tuple[str, tuple[str, ...]], dict] = {}
    for match in _ADDRESS_RE.finditer(lower):
        street = f"{_house_number_start(match.group('num'), match.group('street'))} {match.group('suffix')}"
        key = street_key(street)
        if not key or key in addresses:
            continue
        addresses[key] = {
            "key": key,
            "street": street,
            "city": _words(match.group("city")),
            "state": _words(match.group("state")),
        }
    phones = {value for value in (_phone(m.group(0)) for m in _PHONE_TEXT.finditer(flat)) if value}
    phones |= _tel_phones(raw)
    # The shared postcode patterns name uppercase state/province codes, so scan
    # an uppercased copy; the page may state them in either case.
    upper = flat.upper()
    states = {m.group(1) for m in US_POSTCODE.finditer(upper)}
    states |= {a["state"].upper() for a in addresses.values() if a["state"]}
    foreign = bool(AU_POSTCODE.search(upper) or CA_POSTCODE.search(upper))
    return list(addresses.values()), phones, states, foreign


def _plain_evidence(pages: list[tuple[bytes, str, str, str]], reference: dict) -> _Plain:
    addresses: dict[tuple[str, tuple[str, ...]], dict] = {}
    phones: set[str] = set()
    states: set[str] = set()
    foreign = False
    bound = False
    for raw, _source_url, _fetched_at, _sha in pages:
        text = page_text(raw)
        page_addresses, page_phones, page_states, page_foreign = _page_contacts(raw, text)
        bound = bound or _name_bound(reference, [text])
        for address in page_addresses:
            addresses.setdefault(address["key"], address)
        phones |= page_phones
        states |= page_states
        foreign = foreign or page_foreign
    return _Plain(tuple(addresses.values()), tuple(sorted(phones)), tuple(sorted(states)),
                  foreign, bound)


def _state_word(value: str) -> str:
    word = _words(value)
    return "ca" if word == "california" else word


def _expected_address(reference: dict) -> dict | None:
    address = reference.get("address")
    if not isinstance(address, dict):
        return None
    street, city, state = address.get("streetAddress"), address.get("addressLocality"), address.get("addressRegion")
    if not isinstance(street, str) or not isinstance(city, str) or not isinstance(state, str):
        return None
    key = street_key(street)
    if not key:
        return None
    return {"key": key, "city": _words(city), "state": _state_word(state)}


def _plain_address_matches(expected: dict | None, observed: dict) -> bool:
    if expected is None or expected["key"] != observed["key"]:
        return False
    if expected["state"] and observed["state"] and expected["state"] != observed["state"]:
        return False
    return set(expected["city"].split()) <= set(observed["city"].split())


def _plain_confirms(plain: _Plain, reference: dict) -> bool:
    expected = _expected_address(reference)
    if expected and any(_plain_address_matches(expected, a) for a in plain.addresses):
        return True
    expected_phone = _phone(reference.get("phone"))
    return bool(expected_phone) and expected_phone in plain.phones


# ----- entry points ----------------------------------------------------------------


def _reference_sha(reference: dict) -> str:
    return hashlib.sha256(json.dumps(
        reference, sort_keys=True, ensure_ascii=False,
        separators=(",", ":")).encode()).hexdigest()


def _aggregate_raw_sha(hashes: list[str]) -> str:
    if len(hashes) == 1:
        return hashes[0]
    return hashlib.sha256("|".join(hashes).encode()).hexdigest()


def check_identity_pages(pages: list[dict], reference: dict) -> IdentityResult:
    """Compare 1..N archived pages of one site with one input reference.

    Each page is `{"raw_html": bytes, "source_url": str, "fetched_at": str}`,
    optionally with `requested_url` when `source_url` is the final URL after
    redirects. Pages whose host is not the reference's website (or the final
    host of a page requested on that website), or whose path is a sibling of a
    campus path named by that website, are ignored. The reference is the
    intended congregation/campus: name, website, address (schema.org
    PostalAddress) and phone. Missing comparable evidence is nonblocking.
    """
    entries: list[tuple[bytes, str, str, str]] = []
    for page in pages:
        try:
            raw = page["raw_html"]
            source_url = page["source_url"]
            fetched_at = page["fetched_at"]
        except (KeyError, TypeError):
            raise ValueError("invalid page") from None
        if not isinstance(raw, (bytes, bytearray)) or not isinstance(source_url, str) \
                or not isinstance(fetched_at, str):
            raise ValueError("invalid page")
        entries.append((bytes(raw), source_url, fetched_at, hashlib.sha256(raw).hexdigest()))
    if not entries:
        raise ValueError("at least one page is required")

    reference_sha = _reference_sha(reference)
    all_hashes = [entry[3] for entry in entries]

    def make(verdict, reason, address, phone, hashes, first, *, evidence_source="none",
             observed_address_count=0, observed_phone_count=0, observed_states=(),
             observed_foreign_postcode=False, name_bound=False, observed_address_keys=(),
             observed_phone_hashes=()):
        return IdentityResult(
            verdict=verdict,
            address_matches=address,
            phone_matches=phone,
            reason=reason,
            raw_sha256=_aggregate_raw_sha(hashes),
            reference_sha256=reference_sha,
            source_url=first[1],
            fetched_at=first[2],
            checker_version=VERSION,
            evidence_source=evidence_source,
            observed_address_count=observed_address_count,
            observed_phone_count=observed_phone_count,
            observed_states=tuple(observed_states),
            observed_foreign_postcode=observed_foreign_postcode,
            name_bound=name_bound,
            raw_sha256_list=tuple(hashes),
            observed_address_keys=tuple(observed_address_keys),
            observed_phone_hashes=tuple(observed_phone_hashes),
        )

    expected_host = _host(reference.get("website"))
    if not expected_host:
        return make("no_comparable", "source_not_bound_to_reference", None, None, all_hashes, entries[0])
    # A recorded redirect (`requested_url` on the reference host, `source_url`
    # = final URL elsewhere) makes the destination host this site's pages too.
    # Binding is still decided below from the destination pages themselves;
    # an off-host page without such a record stays ignored.
    site_hosts = {expected_host}
    for page in pages:
        requested = page.get("requested_url") if isinstance(page, dict) else None
        if isinstance(requested, str) and _host(requested) == expected_host:
            final_host = _host(page["source_url"])
            if final_host:
                site_hosts.add(final_host)
    kept = [entry for entry in entries
            if _host(entry[1]) in site_hosts and _in_site_scope(reference, entry[1])]
    if not kept:
        return make("no_comparable", "source_not_bound_to_reference", None, None, all_hashes, entries[0])
    # PDFs and images are not comparable pages: drop them, and when nothing
    # else is left say so instead of reading binary bytes as a mismatch.
    documents = [entry for entry in kept if not _is_non_html(entry[0], entry[1])]
    if not documents:
        return make("no_comparable", NON_HTML_DOCUMENT, None, None,
                    [entry[3] for entry in kept], kept[0])
    kept = documents
    hashes = [entry[3] for entry in kept]
    canonical = kept[0]

    churches: list[dict] = []
    unreadable = 0
    for raw, _source_url, _fetched_at, _sha in kept:
        try:
            document = raw.decode("utf-8")
        except UnicodeError:
            unreadable += 1
            continue
        parser = _JSONLD()
        try:
            parser.feed(document)
        except (ValueError, UnicodeError):
            continue
        for block in parser.blocks:
            try:
                nodes = list(_nodes(json.loads(block)))
            except (ValueError, RecursionError):
                continue
            for node in nodes:
                kinds = node.get("@type", [])
                if isinstance(kinds, str):
                    kinds = [kinds]
                if not isinstance(kinds, list):
                    continue
                if any(kind in _CHURCH_TYPES for kind in kinds if isinstance(kind, str)):
                    churches.append(node)
    binding_reference = reference
    if _host(canonical[1]) != expected_host:
        # Redirected: the old domain naming this church says nothing about the
        # destination page, so name binding must come from the destination.
        binding_reference = {**reference, "website": canonical[1]}
    plain = _plain_evidence(kept, binding_reference)
    plain_address_keys = tuple(address["key"] for address in plain.addresses)
    plain_phone_hashes = tuple(phone_key(value) for value in plain.phones)
    if unreadable == len(kept) and not plain.addresses and not plain.phones:
        # Strict decoding failed and lenient visible text still has nothing
        # comparable: unknown HTML rather than a contact verdict.
        return make("no_comparable", "unreadable_html", None, None, hashes, canonical,
                    observed_states=plain.states,
                    observed_foreign_postcode=plain.foreign_postcode,
                    name_bound=plain.name_bound,
                    observed_address_keys=plain_address_keys,
                    observed_phone_hashes=plain_phone_hashes)

    if len(churches) > 1:
        # Do not choose one campus just because it happens to match first.
        return make("no_comparable", "missing_or_multiple_church_entities", None, None, hashes, canonical,
                    observed_address_count=len(plain.addresses),
                    observed_phone_count=len(plain.phones),
                    observed_states=plain.states,
                    observed_foreign_postcode=plain.foreign_postcode,
                    name_bound=False,
                    observed_address_keys=plain_address_keys,
                    observed_phone_hashes=plain_phone_hashes)

    if len(churches) == 1:
        church = churches[0]
        name = _words(reference.get("name"))
        if not name or _words(church.get("name")) != name or _host(church.get("url")) not in site_hosts:
            return make("no_comparable", "entity_not_bound_to_reference", None, None, hashes, canonical,
                        observed_address_count=len(plain.addresses),
                        observed_phone_count=len(plain.phones),
                        observed_states=plain.states,
                        observed_foreign_postcode=plain.foreign_postcode,
                        name_bound=False,
                        observed_address_keys=plain_address_keys,
                        observed_phone_hashes=plain_phone_hashes)
        expected_address, observed_address = _address(reference.get("address")), _address(church.get("address"))
        expected_phone, observed_phone = _phone(reference.get("phone")), _phone(church.get("telephone"))
        church_address = church.get("address") if isinstance(church.get("address"), dict) else {}
        jsonld_key = (street_key(church_address.get("streetAddress"))
                      if isinstance(church_address.get("streetAddress"), str) else None)
        jsonld_phone = phone_key(church.get("telephone"))
        address = expected_address == observed_address if expected_address and observed_address else None
        phone = expected_phone == observed_phone if expected_phone and observed_phone else None
        if address is False and phone is False:
            verdict, reason = "conflict", "address_and_phone_contradict"
        elif address is False or phone is False:
            verdict, reason = "no_comparable", "mixed_or_incomplete_evidence"
        elif address is True or phone is True:
            verdict, reason = "match", "comparable_evidence_matches"
        else:
            verdict, reason = "no_comparable", "missing_comparable_fields"
        confirmation = verdict == "match" and _plain_confirms(plain, reference)
        return make(verdict, reason, address, phone, hashes, canonical,
                    evidence_source="both" if confirmation else "jsonld",
                    observed_address_count=1 if observed_address else 0,
                    observed_phone_count=1 if observed_phone else 0,
                    observed_states=plain.states,
                    observed_foreign_postcode=plain.foreign_postcode,
                    name_bound=True,
                    observed_address_keys=(jsonld_key,) if jsonld_key else plain_address_keys,
                    observed_phone_hashes=(jsonld_phone,) if jsonld_phone else plain_phone_hashes)

    # No usable Church JSON-LD: fall back to plain visible HTML.
    if not plain.name_bound:
        # Contacts on an unbound page are not this church's evidence; the states
        # and foreign postcode above stay available for the card-2 C3 check.
        return make("no_comparable", "entity_not_bound_to_reference", None, None, hashes, canonical,
                    observed_address_count=len(plain.addresses),
                    observed_phone_count=len(plain.phones),
                    observed_states=plain.states,
                    observed_foreign_postcode=plain.foreign_postcode,
                    name_bound=False,
                    observed_address_keys=plain_address_keys,
                    observed_phone_hashes=plain_phone_hashes)
    if len(plain.addresses) >= 2:
        # Several places on one site: do not pick the first that matches.
        # The record's own phone among the site's phones still binds it; no
        # address is chosen, so the verdict stays no_comparable.
        listed_phone = _phone(reference.get("phone"))
        multi_phone = True if listed_phone and listed_phone in plain.phones else None
        return make("no_comparable", "multi_address_ambiguous", None, multi_phone, hashes, canonical,
                    evidence_source="plain_html",
                    observed_address_count=len(plain.addresses),
                    observed_phone_count=len(plain.phones),
                    observed_states=plain.states,
                    observed_foreign_postcode=plain.foreign_postcode,
                    name_bound=True,
                    observed_address_keys=plain_address_keys,
                    observed_phone_hashes=plain_phone_hashes)
    expected = _expected_address(reference)
    address = _plain_address_matches(expected, plain.addresses[0]) if expected and plain.addresses else None
    expected_phone = _phone(reference.get("phone"))
    # The record's phone among several on a bound site confirms it (office,
    # school and pastor lines are common); a lone different phone contradicts.
    if expected_phone and expected_phone in plain.phones:
        phone = True
    elif expected_phone and len(plain.phones) == 1:
        phone = False
    else:
        phone = None
    if address is False and phone is False:
        verdict, reason = "conflict", "address_and_phone_contradict"
    elif address is False or phone is False:
        verdict, reason = "no_comparable", "mixed_or_incomplete_evidence"
    elif address is True or phone is True:
        verdict, reason = "match", "comparable_evidence_matches"
    elif not plain.addresses and not plain.phones:
        verdict, reason = "no_comparable", "no_page_contact_evidence"
    else:
        verdict, reason = "no_comparable", "missing_comparable_fields"
    has_contact = bool(plain.addresses or plain.phones)
    return make(verdict, reason, address, phone, hashes, canonical,
                evidence_source="plain_html" if has_contact else "none",
                observed_address_count=len(plain.addresses),
                observed_phone_count=len(plain.phones),
                observed_states=plain.states,
                observed_foreign_postcode=plain.foreign_postcode,
                name_bound=True,
                observed_address_keys=plain_address_keys,
                observed_phone_hashes=plain_phone_hashes)


def check_identity(raw_html: bytes, reference: dict, *, source_url: str,
                   fetched_at: str) -> IdentityResult:
    """Compare one archived page with one input reference (identity.v1 shape).

    reference: name, website, address (schema.org PostalAddress), phone. The
    caller must supply the intended congregation/campus, not a merged household
    or denomination. Missing comparable evidence is explicitly nonblocking.
    """
    return check_identity_pages(
        [{"raw_html": raw_html, "source_url": source_url, "fetched_at": fetched_at}], reference)
