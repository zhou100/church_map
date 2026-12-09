"""Visible page text and word/postcode helpers shared by offline checks.

These are pure functions over bytes/text: no network, no database, no model
calls. `programs.py` and `identity.py` share them so one page parser and one set
of name/postcode rules cannot drift apart; each module keeps its own *decision*
rules (fail-closed program display vs. identity evidence), per the owner's
answer to Q4 in docs/plans/identity-conflict-muse-routing.md.

`page_text` returns every visible word, footer and navigation included (an
address or a phone often sits there), not trafilatura's article text. It drops
`script`/`style`/`noscript`/`template`/`svg`/`head`/`iframe` and normalizes
whitespace and typographic quotes/dashes.
"""
from __future__ import annotations

import re
import unicodedata

from lxml import html as lxml_html

# ----- visible text -----------------------------------------------------------

_DROP_TAGS = ("script", "style", "noscript", "template", "svg", "head", "iframe")
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "nav", "ol", "option", "p", "section", "table",
    "td", "th", "tr", "ul",
}
_CHAR_MAP = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
    "​": None, "‌": None, "‍": None, "﻿": None, "­": None,
})
_SPACES = re.compile(r"[^\S\n]+")
# Characters XML forbids. lxml parses HTML containing them but refuses to set
# them as element text, so one such page (a stray form feed or NUL) would stop
# the whole batch. They carry no words; a space keeps the words apart.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def sanitize_html(raw: bytes) -> str:
    """Decoded HTML with XML-forbidden control characters replaced by spaces."""
    return _NOT_XML.sub(" ", raw.decode("utf-8", errors="replace"))


def normalize_text(text: str) -> str:
    """NFKC, straight quotes and hyphens, one space between words, one line
    per block. The same rules apply to the page and to a stated excerpt."""
    text = unicodedata.normalize("NFKC", text).translate(_CHAR_MAP)
    lines = (_SPACES.sub(" ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def page_text(raw: bytes) -> str:
    """Every visible word of the archived HTML, footer and navigation included
    (an address or a phone often sits there), not trafilatura's article text."""
    try:
        doc = lxml_html.document_fromstring(sanitize_html(raw))
    except Exception:
        return ""
    for el in [e for e in doc.iter(*_DROP_TAGS)]:
        el.drop_tree()
    for el in doc.iter():
        if isinstance(el.tag, str) and el.tag.lower() in _BLOCK_TAGS:
            el.tail = "\n" + (el.tail or "")
            if el.tag.lower() != "br":
                el.text = "\n" + (el.text or "")
    return normalize_text(doc.text_content())


# ----- words that identify a congregation ------------------------------------

# Name words that do not tell one congregation from another: church types,
# denominations (often abbreviated on the site: AME, SDA, UMC) and fillers.
NAME_GENERIC = frozenset("""
    church churches the and saint saints iglesia parish parroquia congregation ministries
    ministry inc community fellowship chapel center centre temple assembly assemblies mission
    capilla baptist lutheran methodist episcopal african presbyterian pentecostal adventist
    seventh catholic roman christian apostolic evangelical orthodox greek congregational united
    reformed nazarene gospel full bible holy christ jesus lord lords first second third kingdom
    hall jehovah jehovahs witnesses latter missionary independent memorial evangelistic
    interdenominational nondenominational international worship family house street avenue
    road drive boulevard lane highway our his her new san los las del des god sts
    ame sda umc cogic pca lcms elca ucc coc upc fwb freewill brethren mennonite wesleyan
""".split())
# The 80 most frequent distinctive name words (as identity_words returns
# them), each in at least 0.25% of the 134,377 church records on 2026-11-23.
# A name made only of these ("Mount Zion", "Grace") is shared by many
# congregations, so finding it on a site does not say which one the site is.
COMMON_NAME_WORDS = frozenset("""
    mount grove hill zion pleasant creek bethel faith day hope john grace calvary trinity union
    paul spring life valley oak tabernacle mary free olive greater salem holiness rock ridge west
    antioch pine park bethlehem peter liberty jame north friendship view lake central little east
    primitive good old city bethany joseph shiloh lady macedonia south mark star pilgrim luke
    branch living emmanuel mountain river cedar covenant victory height ebenezer immanuel carmel
    heart home white light fairview providence andrew point prayer shepherd
""".split())
DIRECTIONS = frozenset("north south east west calle court place parkway way suite".split())
# A word on the site may be the short form: "Mt. Zion", "St. John's", "Ft. Myers".
SHORT_FORM = {"mount": "mt", "saint": "st", "fort": "ft"}

_SPELLING = re.compile(r"(savi|neighb)our")


def fold(text: str | None) -> str:
    """ASCII, lower case, one spelling ("Saviour's" on a "Savior's" record)."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return _SPELLING.sub(r"\1or", text)


def stem(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word


def identity_words(text: str | None) -> set[str]:
    return {stem(w) for w in re.findall(r"[a-z]{3,}", fold(text))
            if w not in NAME_GENERIC and stem(w) not in NAME_GENERIC}


_CAMPUS_WORDS = frozenset("campus campuses location site sitio sede".split())
_NAME_SEPARATOR = re.compile(r"\s+[-–—|:]\s+|\s*\(")


def campus_base_name(name: str | None, locality: str | None = None) -> str:
    """The organisation part of a campus name, folded.

    "Brave Church - Dublin Campus" -> "brave church"; "Saddleback Church
    Anaheim" (locality Anaheim) -> "saddleback church". A separated tail is
    dropped only when it names a campus/location or the record's own city, and
    trailing campus/city words are removed; anything else is kept unchanged.
    """
    # fold() drops non-ASCII dashes, so turn them into "-" first.
    folded = " ".join(fold(re.sub("[‐-―]", "-", name or "")).split())
    city = [w for w in re.findall(r"[a-z0-9]+", fold(locality))]
    parts = _NAME_SEPARATOR.split(folded, maxsplit=1)
    if len(parts) == 2:
        tail = set(re.findall(r"[a-z0-9]+", parts[1]))
        if tail & _CAMPUS_WORDS or (city and set(city) <= tail):
            folded = parts[0]
    words = re.findall(r"[a-z0-9&']+", folded)
    while words and words[-1] in _CAMPUS_WORDS:
        words.pop()
    if city and len(words) > len(city) and words[-len(city):] == city:
        words = words[:-len(city)]
    while words and words[-1] in _CAMPUS_WORDS:
        words.pop()
    return " ".join(words) or " ".join(fold(name).split())


def host_path(url: str | None) -> tuple[str, str]:
    from urllib.parse import urlsplit

    u = urlsplit(url if url and "://" in url else f"http://{url or ''}")
    segs = [x for x in u.path.split("/") if x]
    return (u.hostname or "").removeprefix("www."), "/".join(segs).lower()


# ----- postcodes -------------------------------------------------------------

# A postal code after a US state or an Australian state: "NY 10030", "QLD, 4305".
# Named states only, so "VBS 2026" is not an address.
US_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
             "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR").split()
US_POSTCODE = re.compile(rf"\b({'|'.join(US_STATES)}),?\s+\d{{5}}(?:-\d{{4}})?\b")
AU_POSTCODE = re.compile(r"\b(?:NSW|QLD|VIC|TAS|ACT|NT|SA|WA),?\s+\d{4}\b")
POSTCODE = re.compile(f"{US_POSTCODE.pattern}|{AU_POSTCODE.pattern}")
# A Canadian postal code: "M1S 3K7".
CA_POSTCODE = re.compile(r"\b[ABCEGHJ-NPRSTVXY]\d[A-Z]\s?\d[A-Z]\d\b")
