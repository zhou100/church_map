"""Deterministic identity conflict taxonomy (C0-C7) and corpus collision routing.

Pure and offline: no network, database, model, R2 or filesystem reads. It adds
the corpus-level layer on top of one subject's `IdentityResult`
(backend/scrapers_v2/identity.py) and a caller-supplied light `CorpusIndex`,
then assigns exactly one class and one disposition:

    C0 match                         auto_accept
    C1 non_congregation_site         auto_reject
    C2 two_channel_contradiction     muse_review P1
    C3 cross_state_or_country        muse_review P2
    C4a shared small site cluster    muse_review P2
    C4b matches another subject      muse_review P1
    C5a single channel mismatch      discard (extraction still allowed)
    C5b multi-campus ambiguity       muse_review P3 or discard (Q1=B)
    C5c name mismatch contact match  muse_review P3
    C6 no comparable evidence        discard (extraction still allowed)
    C7 unarchived/invalid            discard, counted separately

Order is fixed: C1 -> C2 -> C4b -> C3 -> C4a -> C5 -> C0 -> C6. Shared sites
and shared buildings are never merged automatically: collisions only become
Muse review tickets (AGENTS.md).

Privacy: `public_summary` is aggregate counts only. `private_record` (subject
id, URL, collision targets) is for a 0600 private file. No raw phone/address is
stored here; corpus and site phones are compared through identity.phone_key.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
from typing import Iterable, Mapping

from backend.scrapers_v2.html_text import US_STATES, campus_base_name, fold, host_path, identity_words
from backend.scrapers_v2.identity import VERSION, IdentityResult, phone_key
from muse_handoff.validate_returns import DIRECTORY_HOSTS, street_key

SHARED_SITE_LIMIT = 10
DISPOSITIONS = ("auto_accept", "auto_reject", "muse_review", "discard")
MUSE_PRIORITIES = ("P1", "P2", "P3")

MATCH = "none"
NON_CONGREGATION_SITE = "non_congregation_site"
TWO_CHANNEL_CONTRADICTION = "two_channel_contradiction"
CROSS_STATE_OR_COUNTRY_MISMATCH = "cross_state_or_country_mismatch"
MULTI_CHURCH_COLLISION = "multi_church_collision"
MIXED_OR_SELF_CONTRADICTORY = "mixed_or_self_contradictory"
NO_COMPARABLE = "no_comparable"
UNARCHIVED_OR_INVALID = "unarchived_or_invalid"

_C6_REASONS = {
    "missing_reference_fields",
    "no_page_contact_evidence",
    "unreadable_html",
    "malformed_jsonld_no_html_fallback",
    "non_html_document",
}
_SUBJECT_TYPES = ("church", "candidate")


def _host(url: object) -> str:
    """Lower-case host without ``www.``; empty for anything that is not a host."""
    try:
        host, _path = host_path(url if isinstance(url, str) else None)
    except ValueError:
        return ""
    return host if "." in host else ""


def _is_facebook(url: object) -> bool:
    return _host(url).endswith("facebook.com")


def _address_dict(reference: Mapping) -> Mapping:
    address = reference.get("address") if isinstance(reference, Mapping) else None
    return address if isinstance(address, Mapping) else {}


def _state(reference: Mapping) -> str:
    """Two-letter US state for the reference, or "" when absent/unrecognized."""
    word = " ".join(re.findall(r"[^\W_]+", str(_address_dict(reference).get("addressRegion") or "").casefold()))
    if word == "california":
        word = "ca"
    return word.upper() if word.upper() in US_STATES else ""


def _street_key(reference: Mapping) -> tuple[str, tuple[str, ...]] | None:
    street = _address_dict(reference).get("streetAddress")
    return street_key(street) if isinstance(street, str) else None


def _subject_id(reference: Mapping) -> str:
    for key in ("subject_id", "church_id", "candidate_ref", "candidate_id"):
        value = reference.get(key)
        if value is not None and str(value).strip():
            return str(value)
    raise ValueError("reference missing subject id")


def _in_site_scope(reference: Mapping, url: str) -> bool:
    """Mirror of identity/programs in_site_scope: sibling campus paths are out."""
    host, path = host_path(reference.get("website"))
    if path and "." in path.rsplit("/", 1)[-1]:
        path = path.rsplit("/", 1)[0] if "/" in path else ""
    words = {w for w in identity_words(reference.get("name"))
             | identity_words(_address_dict(reference).get("addressLocality")) if len(w) >= 4}
    if not path or not any(w in fold(path) for w in words):
        return True
    page_host, page_path = host_path(url)
    return page_host != host or page_path == path or page_path.startswith(path + "/")


def _scope_names_campus(reference: Mapping) -> bool:
    """True when the record's website path itself names this congregation/city."""
    _host_name, path = host_path(reference.get("website"))
    if path and "." in path.rsplit("/", 1)[-1]:
        path = path.rsplit("/", 1)[0] if "/" in path else ""
    if not path:
        return False
    words = {w for w in identity_words(reference.get("name"))
             | identity_words(_address_dict(reference).get("addressLocality")) if len(w) >= 4}
    return bool(words) and any(w in fold(path) for w in words)


@dataclass(frozen=True)
class CorpusIndex:
    """Offline reverse indexes over reference records; no database involved."""

    site_shared_by: Mapping[str, int]
    address_subjects: Mapping[tuple, frozenset[str]]
    phone_subjects: Mapping[str, frozenset[str]]
    subject_states: Mapping[str, str]
    subject_hosts: Mapping[str, str]
    subject_count: int
    host_org_keys: Mapping[str, frozenset[str]] = field(default_factory=dict)


def _org_key(reference: Mapping) -> str:
    """Organisation key: the name without a campus suffix or trailing own city."""
    base = campus_base_name(reference.get("name"), _address_dict(reference).get("addressLocality"))
    words = identity_words(base) or set(re.findall(r"[a-z0-9]+", base))
    return " ".join(sorted(words))


def _name_key(reference: Mapping) -> str:
    """Normalised name; falls back to all folded words when every word is common."""
    words = identity_words(reference.get("name")) or set(re.findall(r"[a-z0-9]+", fold(reference.get("name"))))
    return " ".join(sorted(words))


def _same_church_candidate_groups(rows: list[tuple[str, frozenset]]) -> int:
    """Distinct churches among candidate rows on one host.

    Candidate rows are the same church (Muse D4 spirit: name and address/phone)
    when their normalised names are equal and they share a phone or street key;
    the relation is closed transitively.
    """
    parent = list(range(len(rows)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, (name_i, contacts_i) in enumerate(rows):
        for j in range(i):
            name_j, contacts_j = rows[j]
            if name_i and name_i == name_j and contacts_i & contacts_j:
                parent[find(i)] = find(j)
    return len({find(i) for i in range(len(rows))})


def build_corpus_index(references: Iterable[Mapping]) -> CorpusIndex:
    """Count hosts and reverse-index (street key, phone hash) -> subject ids.

    `site_shared_by` counts distinct churches per host: references marked
    `subject_type == "candidate"` that are the same church (same normalised
    name plus a shared phone or street) count once. Directory records are
    counted as given; merging them is not this index's decision.
    """
    host_counts: Counter[str] = Counter()
    candidate_rows: dict[str, list[tuple[str, frozenset]]] = {}
    address_subjects: dict[tuple, set[str]] = {}
    phone_subjects: dict[str, set[str]] = {}
    subject_states: dict[str, str] = {}
    host_orgs: dict[str, set[str]] = {}
    subject_hosts: dict[str, str] = {}
    seen: set[str] = set()
    for reference in references:
        if not isinstance(reference, Mapping):
            raise ValueError("invalid reference")
        subject_id = _subject_id(reference)
        if subject_id in seen:
            raise ValueError("duplicate subject in corpus")
        seen.add(subject_id)
        host = _host(reference.get("website"))
        if host:
            subject_hosts[subject_id] = host
            host_orgs.setdefault(host, set()).add(_org_key(reference))
            if reference.get("subject_type") == "candidate":
                contacts = frozenset(item for item in (("street", _street_key(reference)),
                                                       ("phone", phone_key(reference.get("phone"))))
                                     if item[1])
                candidate_rows.setdefault(host, []).append((_name_key(reference), contacts))
            else:
                host_counts[host] += 1
        state = _state(reference)
        if state:
            subject_states[subject_id] = state
        key = _street_key(reference)
        if key:
            address_subjects.setdefault(key, set()).add(subject_id)
        hashed = phone_key(reference.get("phone"))
        if hashed:
            phone_subjects.setdefault(hashed, set()).add(subject_id)
    for host, rows in candidate_rows.items():
        host_counts[host] += _same_church_candidate_groups(rows)
    return CorpusIndex(
        site_shared_by=dict(host_counts),
        address_subjects={key: frozenset(ids) for key, ids in address_subjects.items()},
        phone_subjects={key: frozenset(ids) for key, ids in phone_subjects.items()},
        subject_states=subject_states,
        subject_hosts=subject_hosts,
        subject_count=len(seen),
        host_org_keys={key: frozenset(values) for key, values in host_orgs.items()},
    )


@dataclass(frozen=True)
class RoutingDecision:
    subject_id: str
    subject_type: str
    verdict: str
    conflict_class: str
    disposition: str
    muse_priority: str | None
    allow_extraction: bool
    reason: str
    collision_kind: str | None
    matched_other_subject_ids: tuple[str, ...]
    site_shared_by: int
    in_site_scope: bool
    needs_campus_binding: bool
    address_matches: bool | None
    phone_matches: bool | None
    observed_address_count: int
    observed_phone_count: int
    observed_states: tuple[str, ...]
    observed_foreign_postcode: bool
    name_bound: bool
    evidence_source: str
    raw_sha256: str
    reference_sha256: str
    source_url: str
    fetched_at: str
    checker_version: str

    def private_record(self) -> dict:
        """Per-subject evidence for a 0600 private JSONL; never public stdout."""
        return {
            "subject_id": self.subject_id,
            "subject_type": self.subject_type,
            "verdict": self.verdict,
            "conflict_class": self.conflict_class,
            "disposition": self.disposition,
            "muse_priority": self.muse_priority,
            "allow_extraction": self.allow_extraction,
            "reason": self.reason,
            "collision_kind": self.collision_kind,
            "matched_other_subject_ids": list(self.matched_other_subject_ids),
            "site_shared_by": self.site_shared_by,
            "in_site_scope": self.in_site_scope,
            "needs_campus_binding": self.needs_campus_binding,
            "address_matches": self.address_matches,
            "phone_matches": self.phone_matches,
            "observed_address_count": self.observed_address_count,
            "observed_phone_count": self.observed_phone_count,
            "observed_states": list(self.observed_states),
            "observed_foreign_postcode": self.observed_foreign_postcode,
            "name_bound": self.name_bound,
            "evidence_source": self.evidence_source,
            "raw_sha256": self.raw_sha256,
            "reference_sha256": self.reference_sha256,
            "source_url": self.source_url,
            "fetched_at": self.fetched_at,
            "checker_version": self.checker_version,
        }

    @staticmethod
    def public_summary(decisions: Iterable["RoutingDecision"]) -> dict:
        """Aggregate counts only: no subject id, URL, name, phone or address."""
        items = list(decisions)
        dispositions = Counter(item.disposition for item in items)
        classes = Counter(item.conflict_class for item in items)
        priorities = Counter(item.muse_priority for item in items if item.muse_priority)
        return {
            "subjects": len(items),
            "disposition": {key: dispositions.get(key, 0) for key in DISPOSITIONS},
            "conflict_class": dict(sorted(classes.items())),
            "muse_priority": {key: priorities.get(key, 0) for key in MUSE_PRIORITIES},
            "skipped_no_archive": sum(1 for item in items
                                      if item.conflict_class == UNARCHIVED_OR_INVALID),
        }


def _collision_targets(subject_id: str, result: IdentityResult, observed_states: tuple[str, ...],
                       corpus: CorpusIndex | None) -> set[str]:
    """Other subject ids whose reference contact equals the (mismatching) site."""
    if corpus is None:
        return set()
    # Only the channel that contradicts this record may carry the collision:
    # a matching phone must not pull in an unrelated shared number.
    match_address = result.address_matches is False
    match_phone = result.phone_matches is False
    allowed_state = observed_states[0] if len(observed_states) == 1 else ""
    found: set[str] = set()
    if match_address:
        for key in result.observed_address_keys:
            if not key:  # never use a missing house number as a collision key
                continue
            for other in corpus.address_subjects.get(key, ()):
                if other == subject_id:
                    continue
                state = corpus.subject_states.get(other, "")
                if allowed_state and state and state != allowed_state:
                    continue
                found.add(other)
    if match_phone:
        for hashed in result.observed_phone_hashes:
            if not hashed:  # empty phone is not a key
                continue
            for other in corpus.phone_subjects.get(hashed, ()):
                if other != subject_id:
                    found.add(other)
    return found


def classify_identity(subject_id: str, subject_type: str, result: IdentityResult,
                      reference: Mapping, corpus: CorpusIndex | None = None) -> RoutingDecision:
    """Assign exactly one C0-C7 class and disposition to one subject."""
    if subject_type not in _SUBJECT_TYPES:
        raise ValueError("invalid subject type")
    if not isinstance(result, IdentityResult):
        raise ValueError("invalid identity result")

    host = _host(reference.get("website"))
    shared = int(corpus.site_shared_by.get(host, 0)) if corpus is not None and host else 0
    if not shared:
        shared = int(reference.get("site_shared_by") or 0)
    expected_state = _state(reference)
    expected_street = _street_key(reference)
    observed_states = tuple(str(state).upper() for state in result.observed_states)
    street_match = bool(expected_street and expected_street in result.observed_address_keys)
    in_scope = _in_site_scope(reference, result.source_url)

    base = dict(
        subject_id=subject_id,
        subject_type=subject_type,
        site_shared_by=shared,
        in_site_scope=in_scope,
        address_matches=result.address_matches,
        phone_matches=result.phone_matches,
        observed_address_count=result.observed_address_count,
        observed_phone_count=result.observed_phone_count,
        observed_states=observed_states,
        observed_foreign_postcode=result.observed_foreign_postcode,
        name_bound=result.name_bound,
        evidence_source=result.evidence_source,
        raw_sha256=result.raw_sha256,
        reference_sha256=result.reference_sha256,
        source_url=result.source_url,
        fetched_at=result.fetched_at,
        checker_version=result.checker_version,
    )

    def make(verdict, conflict_class, disposition, priority, allow, reason, *,
             collision_kind=None, matched_other_subject_ids=(), needs_campus_binding=False):
        return RoutingDecision(
            verdict=verdict,
            conflict_class=conflict_class,
            disposition=disposition,
            muse_priority=priority,
            allow_extraction=allow,
            reason=reason,
            collision_kind=collision_kind,
            matched_other_subject_ids=tuple(sorted(matched_other_subject_ids)),
            needs_campus_binding=needs_campus_binding,
            **base,
        )

    # C1: a host that is certainly not one congregation's own site.
    if shared >= SHARED_SITE_LIMIT:
        return make("reject", NON_CONGREGATION_SITE, "auto_reject", None, False,
                    "shared_denomination_site")
    if host and re.search(r"\.(?:gov|mil)$", host):
        return make("reject", NON_CONGREGATION_SITE, "auto_reject", None, False, "gov_or_mil_site")
    if host and any(host == directory or host.endswith("." + directory)
                    for directory in DIRECTORY_HOSTS):
        return make("reject", NON_CONGREGATION_SITE, "auto_reject", None, False, "directory_host")
    if _is_facebook(reference.get("website")):
        return make("reject", NON_CONGREGATION_SITE, "auto_reject", None, False,
                    "facebook_in_website")

    # C2: a single explicit address AND phone both contradict this record.
    if (result.address_matches is False and result.phone_matches is False
            and result.observed_address_count == 1 and result.observed_phone_count == 1):
        return make("conflict", TWO_CHANNEL_CONTRADICTION, "muse_review", "P1", False,
                    "address_and_phone_contradict")

    # C4b: the mismatching channel exactly matches another record in the corpus.
    if result.address_matches is False or result.phone_matches is False:
        matched = _collision_targets(subject_id, result, observed_states, corpus)
        if matched:
            return make("conflict", MULTI_CHURCH_COLLISION, "muse_review", "P1", False,
                        "matches_other_subject", collision_kind="matches_other_subject",
                        matched_other_subject_ids=matched)

    # C3: a valid reference state and every observed place is elsewhere.
    if expected_state and result.address_matches is not True and not street_match \
            and result.phone_matches is not True:
        if observed_states and expected_state not in observed_states:
            return make("conflict", CROSS_STATE_OR_COUNTRY_MISMATCH, "muse_review", "P2", False,
                        "other_state_only")
        if result.observed_foreign_postcode and expected_state not in observed_states:
            return make("conflict", CROSS_STATE_OR_COUNTRY_MISMATCH, "muse_review", "P2", False,
                        "foreign_postcode_only")
        # A recorded redirect makes the destination pages this site's evidence
        # (identity.check_identity_pages); flag it only when those pages do not
        # bind to this congregation or one contact channel contradicts it.
        page_host = _host(result.source_url)
        contradicts = result.address_matches is False or result.phone_matches is False
        if page_host and page_host != host and result.reason != "non_html_document" \
                and (not result.name_bound or contradicts):
            return make("conflict", CROSS_STATE_OR_COUNTRY_MISMATCH, "muse_review", "P2", False,
                        "cross_host_unrelated_redirect")

    # C4a: 2-9 records share the host and the page cannot be tied to this one.
    if 2 <= shared < SHARED_SITE_LIMIT:
        # Chains and multi-campus sites list several addresses, so
        # address_matches stays None; this record's own street among them
        # still ties the page to it (the C5b campus rule below then applies).
        uniquely_bound = result.name_bound and (result.address_matches is True
                                                 or result.phone_matches is True
                                                 or street_match)
        if not uniquely_bound:
            # Every record on this host is the same organisation (campuses of
            # one church, or a parish and its mission): that is a campus
            # binding question (C5b), not a collision between churches.
            # The page must name the organisation; an unbound page stays C4a.
            orgs = corpus.host_org_keys.get(host) if corpus is not None else None
            if result.name_bound and orgs and orgs == {_org_key(reference)}:
                return make("conflict", MIXED_OR_SELF_CONTRADICTORY, "muse_review", "P3", False,
                            "multi_campus_ambiguous", needs_campus_binding=True)
            return make("conflict", MULTI_CHURCH_COLLISION, "muse_review", "P2", False,
                        "shared_site_small_cluster", collision_kind="shared_site_small_cluster")

    # C5b: several addresses (or several Church entities) with no single campus.
    multi_campus = (result.observed_address_count >= 2
                    or result.reason == "missing_or_multiple_church_entities")
    if multi_campus and not _scope_names_campus(reference):
        any_address_match = bool(expected_street and expected_street in result.observed_address_keys)
        # Owner Q1=B: only Muse when the site is also a shared cluster, or when
        # no observed address matches this record; otherwise keep extraction.
        if shared >= 2 or not any_address_match:
            return make("conflict", MIXED_OR_SELF_CONTRADICTORY, "muse_review", "P3", False,
                        "multi_campus_ambiguous", needs_campus_binding=True)
        return make("no_comparable", MIXED_OR_SELF_CONTRADICTORY, "discard", None, True,
                    "multi_campus_ambiguous", needs_campus_binding=True)

    # C5c: an entity named for another church but its contact matches this one.
    if not result.name_bound and (result.address_matches is True or result.phone_matches is True):
        return make("conflict", MIXED_OR_SELF_CONTRADICTORY, "muse_review", "P3", False,
                    "name_mismatch_contact_match")

    # C5a: one channel contradicts; the other does not. Not blocked, not Muse.
    if ((result.address_matches is False and result.phone_matches is not False)
            or (result.phone_matches is False and result.address_matches is not False)):
        return make("no_comparable", MIXED_OR_SELF_CONTRADICTORY, "discard", None, True,
                    "single_channel_mismatch")

    # C0: at least one channel confirms and none contradicts.
    if ((result.address_matches is True or result.phone_matches is True)
            and result.address_matches is not False and result.phone_matches is not False):
        return make("match", MATCH, "auto_accept", None, True, "comparable_evidence_matches")

    # C6: nothing comparable; keep extraction but mark identity unconfirmed.
    if result.reason == "missing_comparable_fields":
        reason = "missing_reference_fields"
    elif result.reason in _C6_REASONS:
        reason = result.reason
    else:
        reason = "no_page_contact_evidence"
    return make("no_comparable", NO_COMPARABLE, "discard", None, True, reason)


def missing_archive_decision(subject_id: str, subject_type: str = "church",
                             reason: str = "missing_archive") -> RoutingDecision:
    """C7: a subject without a usable archived page gets no identity verdict."""
    if subject_type not in _SUBJECT_TYPES:
        raise ValueError("invalid subject type")
    return RoutingDecision(
        subject_id=subject_id,
        subject_type=subject_type,
        verdict="unarchived",
        conflict_class=UNARCHIVED_OR_INVALID,
        disposition="discard",
        muse_priority=None,
        allow_extraction=True,
        reason=reason,
        collision_kind=None,
        matched_other_subject_ids=(),
        site_shared_by=0,
        in_site_scope=False,
        needs_campus_binding=False,
        address_matches=None,
        phone_matches=None,
        observed_address_count=0,
        observed_phone_count=0,
        observed_states=(),
        observed_foreign_postcode=False,
        name_bound=False,
        evidence_source="none",
        raw_sha256="",
        reference_sha256="",
        source_url="",
        fetched_at="",
        checker_version=VERSION,
    )
