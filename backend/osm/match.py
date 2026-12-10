"""Match churches to OSM places of worship by name similarity and distance (#133).

Two ways to reach a match, one confidence scale (0..1), one threshold:

* **Id-anchored.** 99% of church rows came from the v1 importer, which stored
  ``external_id = 'osm:<node id>'`` for an OSM *node* (``backend/scrapers/
  osm_scraper.py`` queried ``node[...]`` only). If that node still exists in the
  extract, is within :data:`ANCHOR_MAX_M` of the row and its name still agrees
  (similarity >= :data:`ANCHOR_MIN_NAME_SIM`, no denomination or ordinal
  conflict), the row was built from this element: confidence 0.97–0.99.
  An id alone is not enough: a node can be retagged for another congregation
  ("Bethany Lutheran" -> "Bethel Lutheran" on the same node scores 0.84 and is
  refused). 0.86 still admits a name that only grew ("Grace Church" -> "Grace
  Memorial Episcopal Church"), since the id carries the rest.
* **Spatial.** Otherwise every Christian place of worship within
  :data:`SPATIAL_MAX_M` is scored ``name_similarity x distance_factor``. The
  best candidate is accepted at :data:`DEFAULT_THRESHOLD` unless a *different*
  place scores within :data:`AMBIGUITY_MARGIN` of it (ambiguous: no match).
  A node and a building way for the same church (same normalized name, a few
  metres apart) are one place, not an ambiguity.

Never accepted: conflicting denomination words ("First Baptist" vs "First
Presbyterian") or ordinals ("First" vs "Second"), whatever the distance.

Pure functions only; no database, network or OSM file access here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import unicodedata
from typing import Any, Iterable, Mapping, Sequence

from rapidfuzz import fuzz

DEFAULT_THRESHOLD = 0.90
ANCHOR_MAX_M = 500.0
ANCHOR_MIN_NAME_SIM = 0.86
SPATIAL_MAX_M = 250.0
FULL_CREDIT_M = 75.0
FAR_FACTOR = 0.75          # distance factor at SPATIAL_MAX_M
AMBIGUITY_MARGIN = 0.05
SAME_PLACE_M = 120.0       # node + building way of one church
GRID_DEG = 0.01

# Expansions applied token by token after lowercasing and punctuation removal.
_ABBREVIATIONS = {
    "st": "saint", "ste": "saint", "sts": "saints",
    "ch": "church", "chr": "church", "chu": "church", "chruch": "church",
    "bapt": "baptist", "bap": "baptist", "meth": "methodist", "luth": "lutheran",
    "presb": "presbyterian", "pres": "presbyterian", "epis": "episcopal",
    "cath": "catholic", "evang": "evangelical", "ev": "evangelical",
    "umc": "united methodist church", "ame": "african methodist episcopal",
    "amez": "african methodist episcopal zion", "cme": "christian methodist episcopal",
    "cogic": "church of god in christ", "sda": "seventh day adventist",
    "lds": "latter day saints", "elca": "evangelical lutheran", "lcms": "lutheran",
    "pca": "presbyterian", "pcusa": "presbyterian", "ucc": "united church of christ",
    "aog": "assembly of god", "mbc": "missionary baptist church", "fbc": "first baptist church",
    "1st": "first", "2nd": "second", "3rd": "third", "4th": "fourth", "5th": "fifth",
    "mt": "mount", "ft": "fort", "n": "north", "e": "east", "w": "west",
    "assemblies": "assembly", "christs": "christ", "adventists": "adventist",
    "witnesses": "witness", "jehovahs": "jehovah",
}

# Words too common to identify a congregation; dropped for the "core" comparison.
_GENERIC = frozenset({
    "the", "of", "a", "an", "at", "in", "and", "on", "church", "inc", "incorporated",
    "congregation", "parish", "corp", "corporation", "llc", "saint", "saints",
})

# Denomination families: two names naming disjoint families are different churches.
_FAMILY = {
    "baptist": "baptist", "methodist": "methodist", "wesleyan": "methodist",
    "lutheran": "lutheran", "presbyterian": "presbyterian", "episcopal": "episcopal",
    "anglican": "episcopal", "catholic": "catholic", "pentecostal": "pentecostal",
    "adventist": "adventist", "orthodox": "orthodox", "nazarene": "nazarene",
    "mennonite": "mennonite", "apostolic": "apostolic", "reformed": "reformed",
    "congregational": "congregational", "brethren": "brethren", "quaker": "quaker",
    "jehovah": "jehovah", "kingdom": "jehovah", "latter": "lds", "mormon": "lds",
    "foursquare": "foursquare", "nondenominational": "nondenominational",
}
_ORDINALS = frozenset({
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth",
    "ninth", "tenth", "eleventh", "twelfth",
})
_NON_WORD = re.compile(r"[^a-z0-9 ]+")
_DIGIT_RUN = re.compile(r"\d+")


def name_tokens(name: Any) -> list[str]:
    """Lowercased, accent-free tokens with church abbreviations expanded."""
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = text.replace("&", " and ").replace("'", "").replace("’", "")
    text = text.replace("seventh-day", "seventh day").replace("non-denominational", "nondenominational")
    text = _NON_WORD.sub(" ", text)
    out: list[str] = []
    for token in text.split():
        out.extend(_ABBREVIATIONS.get(token, token).split())
    return out


def _core(tokens: Sequence[str]) -> list[str]:
    return [t for t in tokens if t not in _GENERIC]


def _families(tokens: Iterable[str]) -> set[str]:
    return {_FAMILY[t] for t in tokens if t in _FAMILY}


def name_conflict(a: Any, b: Any) -> bool:
    """Disjoint denomination families, ordinals or street numbers in the two names."""
    ta, tb = set(name_tokens(a)), set(name_tokens(b))
    fa, fb = _families(ta), _families(tb)
    if fa and fb and not (fa & fb):
        return True
    oa, ob = ta & _ORDINALS, tb & _ORDINALS
    if oa and ob and not (oa & ob):
        return True
    na = {t for t in ta if _DIGIT_RUN.fullmatch(t)}
    nb = {t for t in tb if _DIGIT_RUN.fullmatch(t)}
    return bool(na and nb and not (na & nb))


def name_similarity(a: Any, b: Any) -> float:
    """0..1 similarity of two church names, order- and abbreviation-insensitive.

    When both names have "core" words (generic words like "church", "the",
    "saint" removed) the token-sorted ratio of the core words decides, so shared
    filler ("St ... Church") cannot make "St Mary" look like "St Joseph";
    otherwise the ratio over all words. One name's core words all inside the
    other's ("Grace" / "Grace Community") counts 0.86 for a single shared word
    (enough for an id anchor, never for a spatial match at the 0.90 threshold)
    and 0.92 for two or more (spatial within ~90 m).
    """
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return 0.0
    ca, cb = _core(ta), _core(tb)
    if not ca or not cb:
        return fuzz.token_sort_ratio(" ".join(ta), " ".join(tb)) / 100.0
    core = fuzz.token_sort_ratio(" ".join(ca), " ".join(cb)) / 100.0
    sa, sb = set(ca), set(cb)
    subset = 0.0
    if sa <= sb or sb <= sa:
        smaller = min(len(sa), len(sb))
        subset = 0.92 if smaller >= 2 else 0.86
    return max(core, subset)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def distance_factor(meters: float) -> float:
    """1.0 within FULL_CREDIT_M, falling linearly to FAR_FACTOR at SPATIAL_MAX_M."""
    if meters <= FULL_CREDIT_M:
        return 1.0
    if meters > SPATIAL_MAX_M:
        return 0.0
    span = SPATIAL_MAX_M - FULL_CREDIT_M
    return 1.0 - (1.0 - FAR_FACTOR) * (meters - FULL_CREDIT_M) / span


def anchor_node_id(external_id: Any) -> int | None:
    """``'osm:123'`` (v1 importer, always a node) -> 123; anything else -> None."""
    m = re.fullmatch(r"osm:(\d+)", str(external_id or "").strip())
    return int(m.group(1)) if m else None


def element_key(element: Mapping[str, Any]) -> str:
    return f"{element['osm_type']}/{element['osm_id']}"


def element_name(element: Mapping[str, Any]) -> str:
    return str((element.get("tags") or {}).get("name") or "")


@dataclass(frozen=True)
class Match:
    church_id: Any
    status: str                       # matched | ambiguous | no_candidate | below_threshold
    method: str | None = None         # id_anchor | spatial
    element: Mapping[str, Any] | None = None
    confidence: float = 0.0
    name_sim: float = 0.0
    distance_m: float | None = None
    runner_up_confidence: float | None = None
    candidates: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def matched(self) -> bool:
        return self.status == "matched"


class OsmIndex:
    """Grid index over OSM elements plus a node-id lookup for anchors."""

    def __init__(self, elements: Iterable[Mapping[str, Any]], grid_deg: float = GRID_DEG):
        self.grid_deg = grid_deg
        self.cells: dict[tuple[int, int], list[Mapping[str, Any]]] = {}
        self.nodes: dict[int, Mapping[str, Any]] = {}
        self.size = 0
        for el in elements:
            if el.get("lat") is None or el.get("lon") is None or not element_name(el).strip():
                continue
            self.size += 1
            self.cells.setdefault(self._cell(el["lat"], el["lon"]), []).append(el)
            if el.get("osm_type") == "node":
                self.nodes[int(el["osm_id"])] = el

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return (math.floor(lat / self.grid_deg), math.floor(lon / self.grid_deg))

    def near(self, lat: float, lon: float, radius_m: float) -> list[tuple[float, Mapping[str, Any]]]:
        span_lat = radius_m / 111_000.0
        span_lon = radius_m / max(1.0, 111_000.0 * math.cos(math.radians(lat)))
        r_lat = int(math.ceil(span_lat / self.grid_deg))
        r_lon = int(math.ceil(span_lon / self.grid_deg))
        ci, cj = self._cell(lat, lon)
        out = []
        for i in range(ci - r_lat, ci + r_lat + 1):
            for j in range(cj - r_lon, cj + r_lon + 1):
                for el in self.cells.get((i, j), ()):
                    d = haversine_m(lat, lon, el["lat"], el["lon"])
                    if d <= radius_m:
                        out.append((d, el))
        return out


def _same_place(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) > SAME_PLACE_M:
        return False
    return name_similarity(element_name(a), element_name(b)) >= 0.95


def _useful_tag_count(element: Mapping[str, Any]) -> int:
    tags = element.get("tags") or {}
    keys = ("service_times", "opening_hours", "phone", "contact:phone", "website",
            "contact:website", "denomination", "wheelchair", "addr:street")
    return sum(1 for k in keys if str(tags.get(k) or "").strip())


def match_church(
    church: Mapping[str, Any],
    index: OsmIndex,
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> Match:
    """Best OSM element for one church row (``church_id, name, latitude, longitude,
    external_id``), or the reason there is none."""
    cid = church.get("church_id")
    lat, lon, name = church.get("latitude"), church.get("longitude"), church.get("name") or ""
    if lat is None or lon is None:
        return Match(cid, "no_candidate", notes=("no_coordinates",))

    anchor_id = anchor_node_id(church.get("external_id"))
    if anchor_id is not None and anchor_id in index.nodes:
        el = index.nodes[anchor_id]
        d = haversine_m(lat, lon, el["lat"], el["lon"])
        sim = name_similarity(name, element_name(el))
        if d <= ANCHOR_MAX_M and sim >= ANCHOR_MIN_NAME_SIM and not name_conflict(name, element_name(el)):
            conf = 0.99 if sim >= 0.9 else 0.97
            return Match(cid, "matched", "id_anchor", el, conf, sim, d, candidates=1)

    scored = []
    for d, el in index.near(lat, lon, SPATIAL_MAX_M):
        other = element_name(el)
        if name_conflict(name, other):
            continue
        sim = name_similarity(name, other)
        scored.append((sim * distance_factor(d), sim, d, el))
    if not scored:
        return Match(cid, "no_candidate")
    scored.sort(key=lambda s: (-s[0], -_useful_tag_count(s[3]), s[2], element_key(s[3])))
    best = scored[0]
    rival = next((s for s in scored[1:] if not _same_place(best[3], s[3])), None)
    runner = rival[0] if rival else None
    if best[0] < threshold:
        return Match(cid, "below_threshold", "spatial", best[3], best[0], best[1], best[2],
                     runner, len(scored))
    if runner is not None and runner >= best[0] - AMBIGUITY_MARGIN:
        return Match(cid, "ambiguous", "spatial", best[3], best[0], best[1], best[2],
                     runner, len(scored))
    return Match(cid, "matched", "spatial", best[3], best[0], best[1], best[2], runner, len(scored))


def resolve_shared_elements(matches: Sequence[Match]) -> tuple[list[Match], int]:
    """One OSM place fills at most one church. When several rows matched the same
    element (likely duplicate rows), keep the single id-anchored one if there is
    exactly one; otherwise none of them fills. Returns (matches, demoted count)."""
    by_el: dict[str, list[int]] = {}
    for i, m in enumerate(matches):
        if m.matched and m.element is not None:
            by_el.setdefault(element_key(m.element), []).append(i)
    out = list(matches)
    demoted = 0
    for idxs in by_el.values():
        if len(idxs) < 2:
            continue
        anchored = [i for i in idxs if matches[i].method == "id_anchor"]
        keep = anchored[0] if len(anchored) == 1 else None
        for i in idxs:
            if i == keep:
                continue
            m = matches[i]
            out[i] = Match(m.church_id, "shared_element", m.method, m.element, m.confidence,
                           m.name_sim, m.distance_m, m.runner_up_confidence, m.candidates,
                           m.notes + ("shared_element",))
            demoted += 1
    return out, demoted
