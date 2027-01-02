"""Build dbt seeds from the gitignored Muse returns.

Reads muse_handoff/returns/ (raw returns contain verbatim website and Facebook
excerpts and stay out of git) and writes sanitized seeds to analytics/dbt/seeds/.
Muse-derived seeds are gitignored too, because this repo is public and Muse's
output-reuse terms are open (plan §12).

  muse_manifest.csv     every OSM manifest sent to Muse (public OSM data)
  muse_results.csv      one current verdict per manifest church across all passes;
                        no excerpts or notes; D-2 personal phones removed
  muse_candidates.csv   congregations Muse found outside the directory, v2 (A, B)
                        and v3 (CN, C, D, E, F, L) unified; task E's full v3 rows
                        replace the A/B rows they rebuild
  source_checks.csv     re-verification verdict per (subject, fact group), taken
                        from returns/recheck/<file that produced the row>.csv; a verdict
                        whose fact fingerprint no longer matches the row is "stale";
                        first_failure_at is the first failed check after the last
                        successful check of the current fact fingerprint
  check_history.csv     per-fact check history dates for fallback label verification
                        dates (no excerpts); written from returns/recheck/history
  quality_reviews.csv   the owner's blind audit, scored against Muse's answers
  dedup_candidates.csv  May dedup report (OSM duplicate pairs)
  geocodes.csv          Census pins from analytics/exports/geocode_output.csv, each with
                        the address it was geocoded from (the input whose sha256 the
                        run recorded), so dbt can tell when the record has moved on

Static seeds (denomination_scope.csv, fact_holds.csv) are hand-maintained.

    python3 analytics/scripts/build_seeds.py [--returns DIR]

Every local seed is written to a temporary file and replaced only once all of
them are built. When the private seeds are symlinks into the private store
($CHURCHMAP_PRIVATE_DIR/seeds), the store's seeds and muse_manifest.csv are
written into a new immutable generation directory and published by writing the
small regular `.current` pointer file last. The store itself contains no
symlinks (Google Drive does not sync them reliably); readers resolve `.current`
once (current_store_generation), so they never expose results from one build
with a manifest from another, even if a write is interrupted; a failed build
changes no seed.

Returns that have not arrived yet are skipped, so the build works at every
stage. A package recorded in received.csv with no return file, or a processed
package with no re-check file, stops the build before anything is published:
silently dropping them would publish seeds from an incomplete private store.
The stop lists only package ids and counts; --allow-missing-inputs overrides it
explicitly. A returned file without a re-check still has its web facts hidden
until recheck_sources.py has run on it.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
from urllib.parse import urlparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEEDS = Path(os.environ.get("CHURCHMAP_SEEDS_DIR", str(ROOT / "analytics" / "dbt" / "seeds")))
HANDOFF = ROOT / "muse_handoff"
EXPORTS = ROOT / "analytics" / "exports"  # geocoding files (gitignored)
# Registries (status.csv / received.csv) can live in the shared private store.
REGISTRY = Path(os.environ["CHURCHMAP_REGISTRY_DIR"]) if os.environ.get("CHURCHMAP_REGISTRY_DIR") else None

sys.path.insert(0, str(HANDOFF))
sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from muse_handoff.dataless_io import allow_dataless_materialization  # noqa: E402

allow_dataless_materialization()

from call_first_screen import (  # noqa: E402
    RECEIPT_FILENAME, call_first_live_flags, call_first_screen_flags, load_call_first_receipts,
)
from fact_fingerprint import FACT_FIELDS, fact_fingerprint  # noqa: E402
from validate_returns import NEGATED_PERSONAL_RE, PERSONAL_PHONE_RE, STRICT_TS_RE  # noqa: E402
from validate_returns import excerpt_supports_service, excerpt_supports_street, notes_have_conflict  # noqa: E402
from validate_returns import TIME_RE as EXCERPT_TIME_RE  # noqa: E402  (grading has its own TIME_RE)

RET = HANDOFF / "returns"  # replaced by --returns

# checked_at values the batch A run log admits were reconstructed after the fact.
UNRELIABLE_STAMPS = {"2026-10-19T17:40:00Z", "2026-10-19T16:55:00Z",
                     "2026-10-19T16:51:38Z", "2026-10-19T16:48:35Z"}

# When each return reached us (UTC). A checked_at that is malformed or later than
# this cannot be a real check time (seen in batch A and task D).
RECEIVED_AT = {
    "results_A.csv": "2026-10-19T17:27:00Z", "new_candidates_A.csv": "2026-10-19T17:27:00Z",
    "results_B.csv": "2026-10-19T18:13:07Z", "new_candidates_B.csv": "2026-10-19T18:13:07Z",
    "results_FB.csv": "2026-10-19T19:53:34Z", "new_candidates_CN.csv": "2026-10-20T17:31:34Z",
    "results_E.csv": "2026-10-20T17:31:34Z", "new_candidates_E.csv": "2026-10-20T17:31:34Z",
    "results_D.csv": "2026-10-20T20:20:41Z", "new_candidates_D.csv": "2026-10-20T20:20:41Z",  # fill pass
    "results_C.csv": "2026-10-20T19:56:50Z", "new_candidates_C.csv": "2026-10-20T19:56:50Z",
    "results_F.csv": "2026-10-20T23:34:24Z",
    "new_candidates_F.csv": "2026-10-21T17:46:01Z", "new_candidates_L.csv": "2026-10-21T17:46:37Z",
    # round 6, read from the shared Drive folder (file times there)
    "service_fixes_S.csv": "2026-10-21T18:40:02Z", "worship_location_W.csv": "2026-10-21T18:40:12Z",
    "results_H.csv": "2026-10-21T18:48:32Z", "new_candidates_H.csv": "2026-10-21T18:48:33Z",
}

# Work packages delivered through the shared Drive folder (muse_handoff/drive_sync.py)
# land as <kind>_WP0001.csv; their receive times are in returns/received.csv.
PACKAGE_RE = re.compile(r"^(results|new_candidates|service_fixes|worship_location)_(WP\d{4})\.csv$")
WP_RE = re.compile(r"^WP-?\d{4}$")
RECHECKED_PACKAGE_KINDS = ("results", "new_candidates", "service_fixes", "worship_location")
ALLOW_MISSING_INPUTS = False


class IntakeGuardError(RuntimeError):
    """A received return or a processed package's re-check is missing."""


def package_files(kind: str) -> list[tuple[str, str]]:
    """[(file name, package id)] for one kind, in package order (a later package wins)."""
    out = []
    for p in sorted(RET.glob(f"{kind}_WP*.csv")):
        m = PACKAGE_RE.match(p.name)
        if m and m.group(1) == kind:
            out.append((p.name, m.group(2)))
    return out


# received.csv is read through a symlink into the private Drive store, and a build
# asks for it once per result row. Load it once per path: re-reading it per row made
# a build issue ~500k Drive opens / 7 GiB of reads and let one transient Drive I/O
# error abort the rebuild.
_RECEIVED_CACHE: dict[Path, tuple[list[dict], dict[str, str]]] = {}


def _received_path() -> Path:
    return (REGISTRY / "received.csv") if REGISTRY else (RET / "received.csv")


def _received_data(path: Path) -> tuple[list[dict], dict[str, str]]:
    if path not in _RECEIVED_CACHE:
        rows: list[dict] = []
        times: dict[str, str] = {}
        if path.exists():
            with path.open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            for r in rows:
                times.setdefault(r["file"], r["received_at"])
        _RECEIVED_CACHE[path] = (rows, times)
    return _RECEIVED_CACHE[path]


def received_rows() -> list[dict]:
    return _received_data(_received_path())[0]


def received_at(fname: str) -> str:
    if fname in RECEIVED_AT:
        return RECEIVED_AT[fname]
    return _received_data(_received_path())[1].get(fname, "")


def _package_id(wp_id: str, fname: str = "") -> str:
    """Package id in WP-0001 form, from the registry row or the return file name."""
    m = re.match(r"^WP-?(\d{4})$", (wp_id or "").strip())
    if m:
        return f"WP-{m.group(1)}"
    m = PACKAGE_RE.match(fname or "")
    if m:
        return f"WP-{m.group(2)[2:]}"
    return (wp_id or fname or "").strip()


def _package_order(pkg: str) -> tuple[int, str]:
    m = re.search(r"(\d+)", pkg)
    return (int(m.group(1)) if m else 10**9, pkg)


def missing_package_inputs() -> tuple[list[str], list[str]]:
    """(received packages with no return file, processed packages with no re-check).

    A package recorded in received.csv is expected to have its return file. A
    return file that the build can process for facts that cite sources is expected
    to have its re-check file; lead_outcomes.csv is not source-citing, so it needs
    none. Returned files that have not arrived yet are not processed at all; the
    registry is what distinguishes them from a package the build silently skipped.
    """
    missing_returns: set[str] = set()
    for r in received_rows():
        fname = (r.get("file") or "").strip()
        wp_id = (r.get("wp_id") or "").strip()
        if not fname or (not WP_RE.match(wp_id) and not PACKAGE_RE.match(fname)):
            continue
        if not (RET / fname).is_file():
            missing_returns.add(_package_id(wp_id, fname))
    missing_rechecks: set[str] = set()
    for kind in RECHECKED_PACKAGE_KINDS:
        for fname, pkg in package_files(kind):
            if not (RET / "recheck" / f"{Path(fname).stem}.csv").is_file():
                missing_rechecks.add(_package_id(pkg, fname))
    return (sorted(missing_returns, key=_package_order),
            sorted(missing_rechecks, key=_package_order))


def _guard_message(missing_returns: list[str], missing_rechecks: list[str]) -> str:
    lines = ["intake seed guard: missing inputs; refusing to build seeds:"]
    if missing_returns:
        lines.append(
            f"  {len(missing_returns)} received package(s) have no return file: "
            + ", ".join(missing_returns)
        )
    if missing_rechecks:
        lines.append(
            f"  {len(missing_rechecks)} processed package(s) have no re-check file: "
            + ", ".join(missing_rechecks)
        )
    lines.append("  restore the missing files, or pass --allow-missing-inputs to build anyway")
    return "\n".join(lines)


def check_intake_inputs(allow_missing: bool | None = None) -> None:
    """Stop the build when received returns or processed re-checks are missing."""
    if allow_missing is None:
        allow_missing = ALLOW_MISSING_INPUTS
    missing_returns, missing_rechecks = missing_package_inputs()
    if not missing_returns and not missing_rechecks:
        return
    message = _guard_message(missing_returns, missing_rechecks)
    if allow_missing:
        print("intake seed guard override enabled: continuing with "
              f"{len(missing_returns)} missing return file package(s) and "
              f"{len(missing_rechecks)} missing re-check file package(s)", file=sys.stderr)
        return
    raise IntakeGuardError(message)


MANIFESTS = [  # (file, batch for rows whose manifest has no batch column)
    ("peninsula_seed_v1.csv", None),
    ("batch_C_manifest.csv", "C_main"),
    ("batch_D_manifest.csv", "D_main"),
    ("batch_F_manifest.csv", "F_main"),
]
MANIFEST_COLS = ["church_id", "name", "known_city", "state", "latitude", "longitude", "known_street",
                 "known_website", "known_phone", "osm_ref", "denomination_hint", "gaps", "handling", "batch"]

# Result files in override order: a later file wins for the same church_id.
RESULT_FILES = [("results_current.csv", None), ("results_E.csv", "E"),
                ("results_C.csv", "C"), ("results_D.csv", "D"), ("results_F.csv", "F"), ("results_H.csv", "H")]
GROUPS = ("status", "address", "phone", "service", "kids")
# Each fact group keeps the return date that produced it. A carried group keeps
# its old date even when another field in the row is newly checked.
CHECKED_AT_COLUMNS = ("status_checked_at", "address_checked_at", "phone_checked_at",
                       "service_checked_at", "kids_checked_at", "website_checked_at",
                       "facebook_checked_at")
HOLD_COLUMNS = ("notes_conflict", "call_first_note_blocked", "call_first_pre2023_stale")
CARRY_META_COLS = ("entity_type", "duplicate_of_church_id", "possible_match_id", "match_confidence")
SOURCE_CHECK_COLS = ["subject_type", "subject_id", "fact_group", "verdict", "http_status",
                     "match_mode", "checked_at", "carried_over", "fact_fingerprint",
                     "first_failure_at", "last_success_at"]
CHECK_HISTORY_COLS = ["subject_type", "subject_id", "fact_group", "fact_fingerprint",
                      "latest_checked_at", "latest_verdict", "first_failure_at", "last_success_at"]
QUALITY_REVIEW_COLS = ["review_id", "church_id", "stratum", "field", "auditor_value",
                       "muse_value", "verdict", "evidence_url", "reviewer", "reviewed_on"]
RESULT_COLS = [
    "church_id", "batch", "entity_type", "status", "status_source_url", "status_source_type",
    "current_name", "official_url", "url_evidence", "facebook_page_url", "fb_page_evidence",
    "fb_last_post_date", "street_address", "city", "state", "zip", "address_source_url",
    "address_source_type", "address_is_worship_location", "meets_in_building_of", "pin_check",
    "phone", "phone_source_url", "phone_source_type", "service_times_verbatim",
    "service_languages", "service_source_url", "service_source_type", "kids_program_verbatim",
    "kids_source_url", "kids_source_type", "match_confidence", "duplicate_of_church_id",
    "checked_at", "personal_phone_withheld", "checked_at_reliable", "service_times_unsupported",
    "address_unsupported", "call_first_note_blocked", "call_first_pre2023_stale",
    "call_first_live_verified", "call_first_live_checked_at",
    "notes_conflict", "website_live_verified", "last_pass", "source_file",
    *CHECKED_AT_COLUMNS,
]

# Fact groups and their proof/value columns. A later answer that leaves a group
# blank or unclear must not erase the stored group: carry it, with its source
# URL, excerpt and re-check date, from the previous return for the same subject.
CARRY_GROUPS = ("status", "address", "phone", "service", "kids", "website", "facebook")
GROUP_VALUE_COLUMNS = {
    "status": ("status",),
    "address": ("street_address",),
    "phone": ("phone",),
    "service": ("service_times_verbatim", "service_languages"),
    "kids": ("kids_program_verbatim",),
    "website": ("official_url",),
    "facebook": ("facebook_page_url",),
}
GROUP_COLUMNS = {
    "status": ("status", "status_source_url", "status_source_type", "status_excerpt"),
    "address": ("street_address", "city", "state", "zip", "address_source_url",
                "address_source_type", "address_excerpt", "address_is_worship_location",
                "meets_in_building_of", "pin_check", "source_url", "excerpt"),
    "phone": ("phone", "phone_source_url", "phone_source_type", "phone_excerpt"),
    "service": ("service_times_verbatim", "service_languages", "service_source_url",
                "service_source_type", "service_excerpt"),
    "kids": ("kids_program_verbatim", "kids_source_url", "kids_source_type", "kids_excerpt"),
    "website": ("official_url", "url_evidence"),
    "facebook": ("facebook_page_url", "fb_page_evidence", "fb_last_post_date"),
}
# Raw columns of the carried groups and meta fields, kept per subject so a carried
# value is restored in the form the old re-check fingerprinted (not sanitized).
CARRY_RAW_COLUMNS = tuple(dict.fromkeys(
    [col for group in CARRY_GROUPS for col in GROUP_COLUMNS[group]] + list(CARRY_META_COLS)
))


def _truthy_text(value: object) -> bool:
    return str(value or "").strip().lower() in {"true", "1", "yes", "t"}


def _answer_hold_flags(raw: dict) -> dict[str, str]:
    """Computed hold flags for one raw answer (raw returns only carry notes/excerpts)."""
    flags = call_first_screen_flags(raw)
    flags["notes_conflict"] = "true" if notes_have_conflict(raw.get("notes") or "") else "false"
    return flags


def _carry_blocked(raw: dict) -> bool:
    """True when the new answer is a real closure/hidden/hold result, not a blank."""
    status = (raw.get("status") or "").strip().lower()
    if status in {"closed", "merged", "moved", "out_of_scope", "not_a_congregation", "duplicate"}:
        return True
    entity_type = (raw.get("entity_type") or "").strip().lower()
    if entity_type in {"non_christian", "religious_house", "business"}:
        return True
    if (raw.get("duplicate_of_church_id") or "").strip():
        return True
    flags = _answer_hold_flags(raw)
    if _truthy_text(flags.get("call_first_note_blocked")) or _truthy_text(flags.get("call_first_pre2023_stale")):
        return True
    return _truthy_text(flags.get("notes_conflict"))


def _row_has_hold(row: dict) -> bool:
    if any(_truthy_text(row.get(col)) for col in HOLD_COLUMNS):
        return True
    flags = _answer_hold_flags(row)
    return any(_truthy_text(flags.get(col)) for col in HOLD_COLUMNS)


def _carry_snapshot(raw: dict) -> dict:
    """The raw values of the carried groups/meta columns for the next return pass."""
    return {col: raw.get(col, "") for col in CARRY_RAW_COLUMNS}


def _decisive_entity_type(value: object) -> str:
    """A real entity_type verdict; 'unknown' is an absence of one (see int_scope)."""
    text = str(value or "").strip()
    return "" if text.lower() in ("", "unknown") else text


def _new_clean_core(raw: dict, present: list[str], answer_status: str = "",
                   answer_status_url: str = "") -> bool:
    """A later clean answer with a proven address and explicit status.

    Such an answer settles an old conflict/hold; a blank answer (or one that
    leaves address missing) keeps it. An explicit ``unresolved`` return is a
    complete status answer for call-first screening (no active proof is needed),
    so it must not let an old carried note hold block a freshly supported row.
    The answer's own status is read before missing groups are carried from the
    previous pass.
    """
    status = (answer_status or (raw.get("status") or "")).strip().lower()
    has_status = "status" in present or status == "unresolved"
    if not (has_status and "address" in present):
        return False
    status_ok = bool((answer_status_url or "").strip()) or status == "unresolved"
    return bool(status_ok
                and (raw.get("address_source_url") or "").strip()
                and (raw.get("address_excerpt") or "").strip())


def _merge_notes(prev_notes: str, new_notes: str) -> str:
    prev_notes = (prev_notes or "").strip()
    new_notes = (new_notes or "").strip()
    if not prev_notes:
        return new_notes
    if not new_notes or prev_notes in new_notes:
        return new_notes or prev_notes
    if new_notes in prev_notes:
        return prev_notes
    return f"{prev_notes} | {new_notes}"


def _group_missing(raw: dict, group: str) -> bool:
    if group == "status":
        status = (raw.get("status") or "").strip().lower()
        if not status:
            return True
        if status in {"active", "unresolved"}:
            return not (raw.get("status_source_url") or "").strip()
        return False
    return not any((raw.get(col) or "").strip() for col in GROUP_VALUE_COLUMNS[group])


def _carry_missing_groups(raw: dict, previous: dict | None, previous_raw: dict | None = None
                          ) -> tuple[dict, list[str], dict[str, str], list[str]]:
    """Carry stored fact groups whose value/proof is missing from the new answer.

    Values are restored in their raw returned form (so the fingerprint still
    matches the old check) together with their source URL, source type, excerpt
    and group check date. A real closure, hidden scope, conflict note or computed
    hold flag blocks the carry. A blank answer keeps an old conflict/hold; a
    clean answer with new proven status and address clears it. Old notes are
    never merged before sanitizing, so they cannot suppress a new fact they do
    not belong to.
    """
    missing = {group for group in CARRY_GROUPS if _group_missing(raw, group)}
    present = [group for group in CARRY_GROUPS if group not in missing]
    answer_status = raw.get("status") or ""
    answer_status_url = raw.get("status_source_url") or ""
    if not previous or _carry_blocked(raw):
        return raw, [], {}, present
    raw = dict(raw)
    source = previous_raw if previous_raw is not None else previous
    carried = []
    holds = {}
    for group in CARRY_GROUPS:
        if group not in missing:
            continue
        if not any((previous.get(col) or "").strip() for col in GROUP_VALUE_COLUMNS[group]):
            continue
        for col in GROUP_COLUMNS[group]:
            if col in source:
                raw[col] = source.get(col, "")
        carried.append(group)
    clean_core = _new_clean_core(raw, present, answer_status, answer_status_url)
    carry_holds = _row_has_hold(previous) and not clean_core
    # Duplicate/possible-match/confidence metadata is a property of the old answer:
    # keep it when the new answer does not prove both status and address; a clean
    # answer with those fields blank clears it instead of sticking forever.
    if not clean_core:
        for col in CARRY_META_COLS:
            if col in previous and not (raw.get(col) or "").strip() and (previous.get(col) or "").strip():
                raw[col] = previous[col]
    # 'unknown' (and blank) is not an entity_type verdict: a blank answer must not
    # turn a hidden church visible. A real entity_type in the new answer still wins.
    if not _decisive_entity_type(raw.get("entity_type")):
        prev_entity = _decisive_entity_type(previous.get("entity_type"))
        if prev_entity:
            raw["entity_type"] = prev_entity
    if carry_holds:
        for col in HOLD_COLUMNS:
            if _truthy_text(previous.get(col)):
                raw[col] = "true"
                holds[col] = "true"
        raw["_carry_holds_from_previous"] = True
    if not present and (carried or _row_has_hold(previous)):
        raw["checked_at"] = previous.get("checked_at", "")
        raw["_carried_checked_at_reliable"] = previous.get("checked_at_reliable", "")
    return raw, carried, holds, present


def _finalize_carried_row(r: dict, previous: dict | None, carried: list[str],
                          holds: dict[str, str], present: list[str]) -> None:
    """Preserve carried hold flags/notes, checked_at reliability and per-group check dates."""
    carry_holds = r.pop("_carry_holds_from_previous", False)
    prev_rel = r.pop("_carried_checked_at_reliable", None)
    if previous:
        if carry_holds:
            r["notes"] = _merge_notes(previous.get("notes", ""), r.get("notes", ""))
        r.update(holds)
        if ("phone" in carried or not (r.get("phone") or "").strip()) and _truthy_text(previous.get("personal_phone_withheld")):
            r["personal_phone_withheld"] = "true"
    else:
        r.update(holds)
    if prev_rel == "false":
        r["checked_at"] = ""
        r["checked_at_reliable"] = "false"
    for group in CARRY_GROUPS:
        col = f"{group}_checked_at"
        if group in carried and previous:
            r[col] = (previous.get(col) or previous.get("checked_at") or "")
        elif group in present:
            r[col] = r.get("checked_at", "")
        else:
            r[col] = ""


# Candidate files in override order; task E rebuilds A/B rows under the same ref.
CANDIDATE_FILES = [("new_candidates_A.csv", "A"), ("new_candidates_B.csv", "B"),
                   ("new_candidates_CN.csv", "CN"), ("new_candidates_C.csv", "C"),
                   ("new_candidates_D.csv", "D"), ("new_candidates_E.csv", "E"),
                   ("new_candidates_F.csv", "F"), ("new_candidates_L.csv", "L"),
                   ("new_candidates_H.csv", "H")]

# Overlay files: answers to targeted follow-up tasks, applied on top of the latest row
# for the same subject before fingerprinting and sanitizing, so every gate applies.
OVERLAY_S = "service_fixes_S.csv"      # task S: service times re-quoted from the page
OVERLAY_W = "worship_location_W.csv"   # task W: is this where they meet / corrected street
STALE_W: set[tuple[str, str]] = set()  # W answers dropped because the address they answered changed
SERVICE_COLS = ("service_times_verbatim", "service_languages", "service_source_url", "service_source_type",
                "service_excerpt")
CAND_COLS = [
    "candidate_id", "task", "format", "candidate_name", "current_name_native", "denomination_stated",
    "city", "state", "zip", "official_url", "url_evidence", "facebook_page_url", "fb_page_evidence",
    "fb_last_post_date", "status", "status_source_url", "status_source_type", "street_address",
    "address_source_url", "address_source_type", "address_is_worship_location", "host_church_id",
    "host_venue_name", "phone", "phone_source_url", "phone_source_type", "service_times_verbatim",
    "service_languages", "service_source_url", "service_source_type", "kids_program_verbatim",
    "kids_source_url", "kids_source_type", "possible_match_church_id", "possible_match_candidate_id",
    "duplicate_of_church_id", "match_confidence", "found_via", "checked_at", "checked_at_reliable",
    "personal_phone_withheld", "service_times_unsupported", "address_unsupported",
    "call_first_note_blocked", "call_first_pre2023_stale",
    "call_first_live_verified", "call_first_live_checked_at",
    "notes_conflict", "website_live_verified", "last_pass", "source_file",
    *CHECKED_AT_COLUMNS,
]

# Identity/locality fields a later return for the same candidate_ref must not erase
# by leaving them blank. Re-check packages (new_candidates_WP*.csv) are generated
# from recheck_input.csv, which has no state column: a re-check row therefore
# arrives with a blank state and would overwrite the discovery row's state. State
# is not part of a fact fingerprint, so restoring it changes no verified excerpt;
# city and candidate_name are the same kind of identity input (while zip and
# denomination can be deliberately blanked under the source rules, so they stay
# as the re-check returned them).
CANDIDATE_IDENTITY_COLS = ("candidate_name", "city", "state")

# Duplicates we established that Muse did not mark (plan §6: B outcome, CN outcome).
# C-030 and C-064: same name, address and website as a directory church; found when
# their Census pins landed on that church's pin (dbt assert_new_congregations_are_not_in_the_directory).
# WP0026-004 and WP0026-026: same name and street as a directory church (same dbt test).
# WP0028-015, WP0028-017 and WP0028-018: same street and website as a directory church
# in the known list Muse was given (same dbt test; -017 surfaced once WP-0036 verified
# its address).
# L-045: same name, website, ZIP, city and matched address as a directory church, once the
# WP-0059 identity re-check corrected its address (same dbt test; owner decision 2026-12-11).
# WP0021-058: same name and display address as directory church 25462 once WP-0053's
# verified address joined it (same dbt test; surfaced by the 2026-12-11 geocode refresh).
CANDIDATE_DUPLICATES = {"CN-025": "78022", "C-030": "76688", "C-064": "77437",
                        "WP0026-004": "76313", "WP0026-026": "76294",
                        "WP0028-015": "76396", "WP0028-017": "78028", "WP0028-018": "77612",
                        "L-045": "77752", "WP0021-058": "25462",
                        # Exact name + verified street + city the dbt duplicate test found.
                        "WP0043-082": "46826", "WP0045-023": "26523", "WP0045-033": "26398",
                        "WP0045-036": "26213", "WP0045-072": "23266", "WP0046-053": "25368",
                        "WP0046-064": "23121", "WP0083-001": "22896",
                        "WP0021-042": "24476", "WP0041-006": "24358"}
def _auto_duplicates() -> dict[str, str]:
    """Exact duplicates recorded by dedup_review.py: candidate_id -> church_id."""
    path = SEEDS / "dedup_auto.csv"
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    with path.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            cid = (r.get("candidate_id") or "").strip()
            church = (r.get("church_id") or "").strip()
            if cid and church:
                out[cid] = church
    return out


CANDIDATE_DUPLICATES.update(_auto_duplicates())

CANDIDATE_DUPLICATES_BY_NAME = {("B", "Bridge City Church"): "76692"}
# A candidate found again after its first candidate was published (source = 'muse'
# in production, so not a directory church_id): the later one points at the first.
# Found by mart_new_congregation_directory_matches once published rows joined the
# check (#80); each pair has the same name, street and city, plus:
CANDIDATE_DUPLICATES_OF_CANDIDATE = {
    "WP0028-031": "D-082",  # Calvary Chapel Fremont, 42986 Osgood Rd: same ZIP and website
    "WP0028-007": "F-022",  # First Presbyterian Church of Berkeley, 2407 Dana St: same ZIP, website, phone
    "WP0028-027": "F-069",  # Walnut Creek Presbyterian Church, 1801 Lacassie Ave: same denomination
    "L-016": "D-043",  # same street, city, ZIP, website and phone (seen once the 2026-12-11 snapshot had D-043)
}

# Verification packages that listed a congregation already published from Muse
# (source = 'muse' in production) as if it were a directory record. The candidate owns
# that row's facts (stg_published_candidates), so these church_ids are dropped from the
# package manifests and from muse_results. WP-0070 (no-website pilot, Los Angeles):
# 10 rows; owner decision 2026-12-11. The no-website pool query now excludes source = 'muse'.
PUBLISHED_MUSE_IN_MANIFESTS = frozenset({
    "134413", "134607", "134608", "134641", "134655",
    "134669", "134688", "134763", "134765", "134768",
})

# Facts cited only from a source older than 12 months (brief v3.5, N6: leave blank). Muse kept
# these and flagged them for us (WP-0037 run log). Keyed on the cited URL, so a later pass that
# cites a current source keeps its value.
STALE_CANDIDATE_FACTS = {
    ("WP0020-097", "address"): "https://www.eadventist.net/search/iframe?locale=en&org=ANPPFB",  # updated 2022-08-19
    ("WP0020-097", "phone"): "https://www.eadventist.net/search/iframe?locale=en&org=ANPPFB",
    ("WP0021-033", "address"): "https://bunny-wp-pullzone-dyowhdxdks.b-cdn.net/wp-content/uploads/2023/03/MRBook_091711.pdf",
    ("WP0021-033", "phone"): "https://bunny-wp-pullzone-dyowhdxdks.b-cdn.net/wp-content/uploads/2023/03/MRBook_091711.pdf",
    ("WP0022-028", "address"): "https://www.chinesecong.org/story",
    ("WP0022-028", "phone"): ("https://static1.squarespace.com/static/5aa6ca2f4cde7abcb31b8d9b/t/"
                              "62c66e513aa09d13dd110125/1657171537810/Mission+Policy.pdf"),
}
STALE_FACT_COLS = {
    "address": ("street_address", "zip", "address_source_url", "address_source_type", "address_excerpt",
                "address_is_worship_location"),
    "phone": ("phone", "phone_source_url", "phone_source_type", "phone_excerpt"),
}

LANGUAGE_NAMES = {
    "mandarin": "Mandarin", "國語": "Mandarin", "国语": "Mandarin", "普通話": "Mandarin", "普通话": "Mandarin",
    "cantonese": "Cantonese", "粵語": "Cantonese", "粤语": "Cantonese", "廣東話": "Cantonese",
    "taiwanese": "Taiwanese", "台語": "Taiwanese", "台语": "Taiwanese", "chinese": "Chinese", "中文": "Chinese",
    "english": "English", "spanish": "Spanish", "español": "Spanish", "korean": "Korean",
    "vietnamese": "Vietnamese", "tagalog": "Tagalog", "filipino": "Tagalog", "japanese": "Japanese",
}


# ---------------------------------------------------------------- helpers

def read(name: str) -> list[dict] | None:
    path = RET / name
    if not path.exists():
        return None
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


# main() sets STAGED to a list: each seed is then written to a temporary file next to
# its real target and replaced only by publish_staged(), after every seed has been
# built. Left None (tests, one builder at a time), write() replaces the seed at once.
STAGED: list[tuple[Path, Path]] | None = None
STAGED_STORE: dict[str, tuple[list[str], list[dict]]] = {}
MANIFEST = "muse_manifest.csv"
STORE_SEED_NAMES = frozenset({
    "muse_results.csv", "muse_candidates.csv", "source_checks.csv",
    "check_history.csv", "quality_reviews.csv", "geocodes.csv", "dedup_auto.csv",
})
STORE_META = ".generations"
STORE_CURRENT = ".current"


def _target(path: Path) -> Path:
    """The file a seed write lands in: a private seed may be a symlink into the store."""
    return path.resolve() if path.is_symlink() else path


def _direct_target(path: Path) -> Path:
    """One symlink hop, so a checkout link into the store keeps the store path."""
    if not path.is_symlink():
        return path
    raw = os.readlink(path)
    target = Path(raw) if os.path.isabs(raw) else path.parent / raw
    return Path(os.path.abspath(str(target)))


def _store_root_for(path: Path) -> Path:
    """The store's seeds dir that owns a file or a generation path."""
    parent = path.parent
    if parent.name == STORE_CURRENT:
        return parent.parent
    if parent.parent.name == STORE_META:
        return parent.parent.parent
    if parent.name == STORE_META:
        return parent.parent
    return parent


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def store_seeds_dir() -> Path | None:
    """The private store's seeds folder, when this checkout's private seeds link into it.

    The private seeds (muse_results.csv and the rest) are symlinks into
    $CHURCHMAP_PRIVATE_DIR/seeds, so writing them writes the store. muse_manifest.csv
    is tracked in git and cannot be a link; the store needs its own copy, or a
    reader of the store (the Mac sidecar rebuild) pairs new results with an old
    manifest and fails assert_one_muse_row_per_manifest_church.
    """
    link = SEEDS / "muse_results.csv"
    if not link.is_symlink():
        return None
    target = _direct_target(link)
    store = _store_root_for(target)
    if (not _inside(target, store) or not store.is_dir()
            or os.path.abspath(str(store)) == os.path.abspath(str(SEEDS))):
        return None
    return store


def _store_seed_names(store: Path) -> set[str]:
    """Seed files in this checkout that are links into the store."""
    names: set[str] = set()
    try:
        entries = list(SEEDS.iterdir())
    except FileNotFoundError:
        return names
    for path in entries:
        if path.is_symlink() and _inside(_direct_target(path), store):
            names.add(path.name)
    return names


def _write_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
        f.flush()
        os.fsync(f.fileno())


def _stage(target: Path, cols: list[str], rows: list[dict]) -> None:
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    _write_csv(tmp, cols, rows)
    STAGED.append((tmp, target))


def write(name: str, cols: list[str], rows: list[dict]) -> None:
    link = SEEDS / name
    if STAGED is None:
        _write_csv(_target(link), cols, rows)
    else:
        store = store_seeds_dir()
        if store is not None and _inside(_direct_target(link), store):
            STAGED_STORE[name] = (cols, rows)
        else:
            _stage(_target(link), cols, rows)
        if name == MANIFEST and store is not None:
            STAGED_STORE[MANIFEST] = (cols, rows)
    print(f"{name}: {len(rows)} rows")


def discard_staged() -> None:
    for tmp, _ in STAGED or []:
        tmp.unlink(missing_ok=True)
    STAGED_STORE.clear()


def _generation_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{os.getpid()}-{secrets.token_hex(4)}"


def _atomic_symlink(target: str, link_path: Path) -> None:
    """Point link_path at target with one replace, leaving the old link on failure."""
    tmp = link_path.with_name(
        f".{link_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _temp_path(path: Path, suffix: str = ".tmp") -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}{suffix}")


def _atomic_text(path: Path, text: str) -> None:
    """Write a small regular file (the generation pointer) through a temp file."""
    tmp = _temp_path(path)
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_copy(src: Path, dst: Path) -> None:
    tmp = _temp_path(dst)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _backup_file(path: Path) -> Path | None:
    if not path.exists() and not path.is_symlink():
        return None
    backup = _temp_path(path, ".bak.tmp")
    try:
        shutil.copy2(path.resolve() if path.is_symlink() else path, backup)
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return backup


def _store_pointer(store: Path) -> str | None:
    """The generation id named by the .current pointer file, or None on a flat store.

    The pointer is a regular file so Google Drive syncs it (unlike a symlink). A
    legacy .current symlink from an earlier local test layout is still readable.
    """
    current = store / STORE_CURRENT
    if current.is_symlink():
        target = current.resolve()
        gen_root = (store / STORE_META).resolve()
        if target.parent != gen_root or not target.is_dir():
            raise RuntimeError(
                f"store generation pointer {current} does not resolve into {gen_root}"
            )
        return target.name
    if not current.exists():
        return None
    if not current.is_file():
        raise RuntimeError(f"store generation pointer is not a file: {current}")
    try:
        raw = current.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"cannot read store generation pointer {current}: {exc}") from exc
    if not raw or "/" in raw or "\\" in raw or raw in (".", ".."):
        raise RuntimeError(f"invalid store generation pointer {current}: {raw!r}")
    return raw


def current_store_generation(store: Path) -> Path:
    """The store generation a reader should use; read .current once and pin it.

    The generation directory is immutable. A reader that pins this path reads one
    complete set of seeds and its manifest even while a new generation is published.
    A legacy flat store with no .current pointer returns the store directory itself.
    """
    pointer = _store_pointer(store)
    if pointer is None:
        return store
    generation = store / STORE_META / pointer
    if not generation.is_dir():
        raise RuntimeError(
            f"store generation {pointer!r} named by {store / STORE_CURRENT} is missing"
        )
    return generation.resolve()


def _publish_store(store: Path) -> None:
    """Write a complete generation and publish its pointer file last.

    Everything in the private store is a regular file or directory: the immutable
    generation lives under .generations/<id>/ and the small .current file names it.
    Flat seed files remain as a regular-file mirror for older readers, updated only
    after the pointer; readers that resolve the pointer once never see a mixed set.
    """
    current = store / STORE_CURRENT
    old_symlink: str | None = None
    old_pointer: str | None = None
    if current.is_symlink():
        old_symlink = os.readlink(current)
        old_gen = current_store_generation(store)
    elif current.exists():
        old_pointer = _store_pointer(store)
        old_gen = current_store_generation(store)
    else:
        old_gen = store
    names = _store_seed_names(store) | set(STAGED_STORE) | {MANIFEST} | STORE_SEED_NAMES
    gen_root = store / STORE_META
    gen_root.mkdir(exist_ok=True)
    new_id = _generation_id()
    new_dir = gen_root / new_id
    new_dir.mkdir()
    switched = False
    rolled_back = True
    backups: list[tuple[Path, Path | None]] = []
    flat_backups: list[tuple[Path, Path | None]] = []
    flat_updated: set[Path] = set()
    link_backups: list[tuple[Path, str]] = []
    relinked: set[Path] = set()
    replaced: set[Path] = set()
    published: list[str] = []
    try:
        for name in sorted(names):
            if name in STAGED_STORE:
                cols, rows = STAGED_STORE[name]
                _write_csv(new_dir / name, cols, rows)
                published.append(name)
            else:
                src = old_gen / name
                if src.is_file():
                    shutil.copy2(src, new_dir / name)
                    published.append(name)
        for _, target in STAGED or []:
            backups.append((target, _backup_file(target)))
        for name in published:
            flat = store / name
            flat_backups.append((flat, _backup_file(flat)))
        if SEEDS.is_dir():
            for path in sorted(SEEDS.iterdir()):
                if path.is_symlink() and _inside(_direct_target(path), store):
                    link_backups.append((path, os.readlink(path)))
        _atomic_text(current, f"{new_id}\n")
        switched = True
        for name in published:
            flat = store / name
            _atomic_copy(new_dir / name, flat)
            flat_updated.add(flat)
        for path, _ in link_backups:
            src = new_dir / path.name
            if src.is_file():
                _atomic_symlink(str(src.resolve()), path)
                relinked.add(path)
        for tmp, target in STAGED or []:
            os.replace(tmp, target)
            replaced.add(target)
    except BaseException:
        if switched:
            try:
                if old_symlink is not None:
                    _atomic_symlink(old_symlink, current)
                elif old_pointer is not None:
                    _atomic_text(current, f"{old_pointer}\n")
                else:
                    current.unlink(missing_ok=True)
            except OSError:
                rolled_back = False
        if rolled_back:
            shutil.rmtree(new_dir, ignore_errors=True)
        for path, old_target in link_backups:
            if path in relinked:
                try:
                    _atomic_symlink(old_target, path)
                except OSError:
                    pass
        for flat, backup in flat_backups:
            if flat not in flat_updated:
                continue
            try:
                if backup is not None and backup.exists():
                    os.replace(backup, flat)
                elif backup is None:
                    flat.unlink(missing_ok=True)
            except OSError:
                pass
        for target, backup in backups:
            if target not in replaced:
                continue
            try:
                if backup is not None and backup.exists():
                    os.replace(backup, target)
                elif backup is None:
                    target.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        for _, backup in backups:
            if backup is not None:
                backup.unlink(missing_ok=True)
        for _, backup in flat_backups:
            if backup is not None:
                backup.unlink(missing_ok=True)


def publish_staged() -> None:
    """Replace every staged seed, and the store's generation with it.

    Runs only after the whole build succeeded. On a linked store all store seeds
    and the manifest are written to a new immutable generation and published by
    writing the .current pointer file last; local tracked seeds follow, and a
    failure rolls the pointer, flat mirror and local seeds back to the old state.
    """
    store = store_seeds_dir()
    if store is not None and STAGED_STORE:
        _publish_store(store)
        return
    for tmp, target in STAGED or []:
        os.replace(tmp, target)


def normalize_languages(value: str) -> str:
    out = []
    for part in re.split(r"[;,/、]|\band\b", value or ""):
        p = part.strip()
        if not p:
            continue
        name = LANGUAGE_NAMES.get(p.lower(), p[:1].upper() + p[1:])
        if name not in out:
            out.append(name)
    return ";".join(out)


BULK_STAMP_ROWS = 10  # more rows than this sharing one checked_at = stamped at write time, not per check


def bulk_stamps(rows: list[dict]) -> set[str]:
    counts: dict[str, int] = {}
    for r in rows:
        if r.get("checked_at"):
            counts[r["checked_at"]] = counts.get(r["checked_at"], 0) + 1
    return {ts for ts, n in counts.items() if n > BULK_STAMP_ROWS}


SOURCE_FACT_GROUPS = (
    ("status", "status_source_type", "status_source_url"),
    ("address", "address_source_type", "address_source_url"),
    ("phone", "phone_source_type", "phone_source_url"),
    ("service", "service_source_type", "service_source_url"),
    ("kids", "kids_source_type", "kids_source_url"),
)
# Official denomination pages named in owner rule R5; a source here is typed
# denomination rather than other. A host already carrying a denomination-typed
# fact on the same row is treated the same way.
DENOMINATION_OFFICIAL_HOSTS = (
    "local.churchofjesuschrist.org",
    "churchofjesuschrist.org",
    "lds.org",
    "pccweb.ca",
)
# Shared platforms and denomination hosts are never classified on host alone:
# the normalised host+path must match the official_url (B2/R5).
SHARED_SOURCE_HOSTS = (
    "sites.google.com", "facebook.com", "fb.com", "wixsite.com",
    "weebly.com", "wordpress.com", "squarespace.com", "blogspot.com",
    "blogger.com", "tumblr.com", "jimdofree.com", "jimdo.com",
    "strikingly.com", "webflow.io", "github.io", "netlify.app",
    "vercel.app", "godaddysites.com", "sharepoint.com", "notion.site",
    "carrd.co", "linktr.ee", "pccweb.ca",
    "local.churchofjesuschrist.org", "churchofjesuschrist.org", "lds.org",
)
# Directories, bulletin hosts and list aggregators stay "other" (R5).
SOURCE_OTHER_HOSTS = (
    "parishesonline.com", "ecatholic.com", "discovermass.com",
    "church-bulletin.org", "constantcontact.com", "mailchi.mp",
    "mcusercontent.com", "wsimg.com", "subsplash.com", "subspla.sh",
    "churchcenter.com", "dq5pwpg1q8ru0.cloudfront.net",
    "catholicconnect.io", "masstimesnearme.org", "joyproject.com",
    "sunbiz.org",
)


def _source_host(url: object) -> str:
    try:
        host = (urlparse(str(url or "").strip()).netloc or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host.split(":")[0]


def _host_matches(host: str, suffix: str) -> bool:
    return bool(host) and (host == suffix or host.endswith("." + suffix))


def _url_key(url: object) -> str:
    """Normalised host+path (same shape as the dbt url_key macro): lower-case,
    scheme and www removed, query/fragment dropped, trailing slashes removed."""
    import re
    text = str(url or "").strip()
    text = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text)
    text = re.sub(r"^www[.]", "", text, flags=re.I)
    text = re.sub(r"[?#].*$", "", text)
    return text.rstrip("/").lower()


def classify_source_types(row: dict) -> dict:
    """Classify an `other` source on the church's own/denomination site (R5).

    A source URL whose host is the official_url host (or a known official
    denomination host, or a host another fact on this row already typed as
    denomination) is own_site/denomination, never `other`. Hosts that are list
    aggregators or bulletin/directory services stay `other`.
    """
    official = _source_host(row.get("official_url"))
    official_key = _url_key(row.get("official_url"))
    declared_denomination_hosts = {
        _source_host(row.get(url_col))
        for _, type_col, url_col in SOURCE_FACT_GROUPS
        if (row.get(type_col) or "").strip() == "denomination"
    }
    out: dict[str, str] = {}
    for _, type_col, url_col in SOURCE_FACT_GROUPS:
        current = (row.get(type_col) or "").strip()
        if current != "other":
            continue
        source_url = row.get(url_col)
        host = _source_host(source_url)
        if not host or any(_host_matches(host, suffix) for suffix in SOURCE_OTHER_HOSTS):
            continue
        source_key = _url_key(source_url)
        url_match = bool(official_key) and source_key == official_key
        denom_host = (
            any(_host_matches(host, suffix) for suffix in DENOMINATION_OFFICIAL_HOSTS)
            or host in declared_denomination_hosts
        )
        shared = any(_host_matches(host, suffix) for suffix in SHARED_SOURCE_HOSTS)
        if denom_host:
            if url_match:
                out[type_col] = "denomination"
        elif official and host == official:
            if url_match or not shared:
                out[type_col] = "own_site"
    return out


def attach_call_first_live_flags(row: dict, subject_type: str, subject_id: str,
                                 receipts: dict | None) -> dict:
    """Attach live-page flags; a verified current page clears an old FB stale flag (R6)."""
    row.update(call_first_live_flags(subject_type, str(subject_id), row, receipts))
    if _truthy_text(row.get("call_first_live_verified")):
        row["call_first_pre2023_stale"] = "false"
    return row


def sanitize(r: dict, fname: str = "", bulk: frozenset = frozenset()) -> dict:
    """D-2 personal phones, unreliable timestamps, unsupported times, language format."""
    ctx = NEGATED_PERSONAL_RE.sub("", r.get("notes", "") + " " + r.get("phone_excerpt", ""))
    personal = bool(r.get("phone")) and bool(PERSONAL_PHONE_RE.search(ctx))
    if personal or "personal number withheld" in r.get("notes", "").lower():
        r.update(phone="", phone_source_url="", phone_source_type="")
        r["personal_phone_withheld"] = "true"
    else:
        r["personal_phone_withheld"] = "false"
    ts, received = r.get("checked_at", ""), received_at(fname)
    reliable = (ts not in UNRELIABLE_STAMPS and ts not in bulk
                and (not ts or STRICT_TS_RE.match(ts) is not None)
                and not (received and ts > received))
    r["checked_at_reliable"] = "true" if reliable else "false"
    if not reliable:
        r["checked_at"] = ""
    # The service group has one excerpt for times and languages. If it backs only the
    # languages (no time in it), the times are unsupported and are not published.
    if r.get("service_times_verbatim") and r.get("service_excerpt") and (
            not EXCERPT_TIME_RE.search(r["service_excerpt"])
            or not excerpt_supports_service(r["service_excerpt"], r["service_times_verbatim"])):
        # The excerpt has no time, or not the same times on the same days.
        r["service_times_verbatim"] = ""
        r["service_times_unsupported"] = "true"
    else:
        r["service_times_unsupported"] = "false"
    # An address is published only if its excerpt states that exact street address
    # (house number + every street word). "107 San Mateo Avenue" is not evidence for
    # "107 San Pedro Road", even when the passage is really on the cited page.
    addr_ex = r.get("address_excerpt") if "address_excerpt" in r else r.get("excerpt", "")
    if r.get("street_address") and not excerpt_supports_street(addr_ex or "", r["street_address"]):
        r["street_address"] = ""
        r["address_unsupported"] = "true"
    else:
        r["address_unsupported"] = "false"
    wl = (r.get("address_is_worship_location") or "").strip().lower()
    r["address_is_worship_location"] = {"true": "yes", "false": "no"}.get(wl, wl)  # agent wrote True/False
    r["service_languages"] = normalize_languages(r.get("service_languages", ""))
    r.update(classify_source_types(r))
    r.update(call_first_screen_flags(r))
    r["notes_conflict"] = "true" if notes_have_conflict(r.get("notes", "")) else "false"
    return r


def pilot_pass_map() -> dict[str, str]:
    m: dict[str, str] = {}
    for name, label in (("results_A.csv", "A"), ("results_B.csv", "B"), ("results_A_redo.csv", "A_redo")):
        m.update({r["church_id"]: label for r in read(name) or []})
    # Rows taken from the logged-in Facebook check when building results_A_v3.
    m.update({cid: "A_fbcheck" for cid in ("76673", "76674", "76677", "76678", "76683", "77956")})
    m.update({r["church_id"]: "FB1" for r in read("results_FB.csv") or []})
    return m


# ---------------------------------------------------------------- builders

def build_manifest() -> dict[str, str]:
    rows, batch_of = [], {}
    # A verification work package carries its own manifest: outbox/WP-0001/manifest.csv.
    # It counts once its results are in: before that, the records it re-lists would
    # fail assert_one_muse_row_per_manifest_church (and block every other rebuild).
    delivered = {pkg for _, pkg in package_files("results")}
    packages = [(str(p.relative_to(HANDOFF)), p.parent.name.replace("-", ""))
                for p in sorted((HANDOFF / "outbox").glob("WP-[0-9][0-9][0-9][0-9]/manifest.csv"))
                if p.parent.name.replace("-", "") in delivered]
    for fname, batch in MANIFESTS + packages:
        path = HANDOFF / fname
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["church_id"] in PUBLISHED_MUSE_IN_MANIFESTS:
                    continue
                r["batch"] = r.get("batch") or batch
                r["handling"] = r.get("handling") or "full"
                batch_of[r["church_id"]] = r["batch"]
                rows.append(r)
    write("muse_manifest.csv", MANIFEST_COLS, rows)
    return batch_of


def w_input_path(fname: str) -> Path:
    """The input a W answer file was asked from: round 6's, or its package's."""
    m = PACKAGE_RE.match(fname)
    if m:
        return HANDOFF / "outbox" / f"WP-{m.group(2)[2:]}" / "worship_location_input.csv"
    return HANDOFF / "outbox" / "worship_location_W_input.csv"


def asked_address(r: dict) -> str:
    """The recorded address a W question was about (street + city, case and spacing ignored)."""
    return "|".join(" ".join((r.get(f) or "").split()).casefold() for f in ("street_address", "city"))


def load_overlays() -> tuple[dict, dict]:
    """(S rows, W rows) keyed by (subject_type, subject_id). A W answer is used only if
    its own excerpt re-verified on its page with the same fingerprint; otherwise the
    record keeps what it had (an unproven "yes" must not make an address visit-ready).
    It is also bound to the address it was asked about (`_asked`); an answer whose
    question we can't find is not used."""
    s_rows, w_rows = {}, {}
    for fname in [OVERLAY_S] + [f for f, _ in package_files("service_fixes")]:
        for r in read(fname) or []:
            s_rows[(r["subject_type"], r["subject_id"])] = {**r, "_file": fname}
    for fname in [OVERLAY_W] + [f for f, _ in package_files("worship_location")]:
        checks_path = RET / "recheck" / f"{Path(fname).stem}.csv"
        checks = {}
        if checks_path.exists():
            with checks_path.open(encoding="utf-8") as f:
                checks = {r["row_key"]: r for r in csv.DictReader(f) if r["group"] == "worship"}
        asked = {}
        if w_input_path(fname).exists():
            with w_input_path(fname).open(encoding="utf-8") as f:
                asked = {(r["subject_type"], r["subject_id"]): asked_address(r) for r in csv.DictReader(f)}
        for r in read(fname) or []:
            key = (r["subject_type"], r["subject_id"])
            c = checks.get(r["subject_id"])
            if key in asked and c and c["verdict"] == "verified" and \
                    c.get("fact_fingerprint") == fact_fingerprint(r, "worship"):
                w_rows[key] = {**r, "_file": fname, "_asked": asked[key]}
    return s_rows, w_rows


def release(used: dict, subject_type: str, sid: str) -> None:
    """A newer record for this subject replaces the older one: whatever S/W owned for
    the older record is decided again for the newer one."""
    for group in ("service", "address"):
        used.pop((subject_type, sid, group), None)


def apply_overlays(raw: dict, subject_type: str, sid: str, overlays: tuple[dict, dict],
                   used: dict) -> dict:
    """Merge S/W answers into a raw returned row; record which fact groups they now own.
    Called for every pass in order, so ownership always describes the latest record."""
    s_rows, w_rows = overlays
    raw = dict(raw)
    release(used, subject_type, sid)
    o = s_rows.get((subject_type, sid))
    if o:
        for c in SERVICE_COLS:
            raw[c] = o.get(c, "")  # S is newer and stricter; a blank answer clears the old schedule
        used[(subject_type, sid, "service")] = (o["_file"], "service", o)
    o = w_rows.get((subject_type, sid))
    if o and o["_asked"] != asked_address(raw):
        # The record's address changed after W was asked: the answer is about another
        # address (a "yes" for 100 Main St says nothing about 200 Main St). Ask again.
        STALE_W.add((subject_type, sid))
        o = None
    if o:
        ans = (o.get("address_is_worship_location") or "").strip().lower()
        if o.get("worship_street_address") and ans == "no":
            # "no" answers for the recorded address; the worship address W gives in its
            # place is, by the task's definition, where they meet.
            ans = "yes"
        if ans in ("yes", "no", "unknown"):
            raw["address_is_worship_location"] = ans
        if o.get("worship_street_address"):
            raw.update(street_address=o["worship_street_address"], city=o.get("worship_city") or raw.get("city", ""),
                       zip=o.get("worship_zip") or raw.get("zip", ""), address_source_url=o.get("source_url", ""),
                       address_source_type=o.get("source_type", ""), address_excerpt=o.get("excerpt", ""))
            used[(subject_type, sid, "address")] = (o["_file"], "worship", o)
    return raw


def load_website_probes() -> dict[tuple[str, str], dict]:
    """Verified live website probes from analytics/exports/website_probes.csv, if any."""
    path = EXPORTS / "website_probes.csv"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig") as f:
        return {(r.get("subject_type", ""), r.get("subject_id", "")): r
                for r in csv.DictReader(f) if r.get("verdict") == "verified"}


def _probe_norm(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def website_probe_verified(subject_type: str, row: dict, id_col: str, name_col: str,
                           probes: dict[tuple[str, str], dict]) -> str:
    """True only when a verified probe still matches this row's URL, address and name."""
    probe = probes.get((subject_type, str(row.get(id_col, "")).strip()))
    if not probe:
        return "false"
    if _norm_url(str(probe.get("official_url", ""))) != _norm_url(str(row.get("official_url", ""))):
        return "false"
    if _probe_norm(probe.get("expected_street")) != _probe_norm(row.get("street_address")):
        return "false"
    if _probe_norm(probe.get("expected_city")) != _probe_norm(row.get("city")):
        return "false"
    if _probe_norm(probe.get("expected_name")) != _probe_norm(row.get(name_col)):
        return "false"
    return "true"


def raw_fingerprints(raw: dict, groups) -> dict[str, str]:
    """Fingerprints of the facts in a raw returned row (before sanitizing)."""
    return {g: fact_fingerprint(raw, g) for g in groups}


def build_results(batch_of: dict[str, str], overlays: tuple[dict, dict] = ({}, {}), used: dict | None = None,
                  carried_files: dict[tuple[str, str, str], str] | None = None
                  ) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Returns ({church_id: source file}, {(church_id, group): fact fingerprint})."""
    used = {} if used is None else used
    carried_files = {} if carried_files is None else carried_files
    pilot_passes = pilot_pass_map()
    live_receipts = load_call_first_receipts(RET / "recheck" / RECEIPT_FILENAME)
    probes = load_website_probes()
    current: dict[str, dict] = {}
    current_raw: dict[str, dict] = {}
    source_of_group: dict[tuple[str, str], str] = {}
    fps: dict[tuple[str, str], str] = {}
    for fname, label in RESULT_FILES + package_files("results"):
        rows = read(fname)
        if rows is None:
            continue
        bulk = frozenset(bulk_stamps(rows))
        for raw in rows:
            if raw["church_id"] in PUBLISHED_MUSE_IN_MANIFESTS:
                continue
            raw = apply_overlays(raw, "church", raw["church_id"], overlays, used)
            cid = raw["church_id"]
            previous = current.get(cid)
            previous_raw = current_raw.get(cid)
            raw, carried, holds, present = _carry_missing_groups(raw, previous, previous_raw)
            for group in carried:
                old_file = source_of_group.get((cid, group), previous.get("source_file", ""))
                if old_file:
                    carried_files[("church", cid, group)] = old_file
                    source_of_group[(cid, group)] = old_file
            for group in present:
                if group in GROUPS:
                    carried_files.pop(("church", cid, group), None)
                    source_of_group[(cid, group)] = fname
            for g, fp in raw_fingerprints(raw, GROUPS).items():
                fps[(cid, g)] = fp
            raw_snapshot = _carry_snapshot(raw)
            r = sanitize(dict(raw), fname, bulk)
            _finalize_carried_row(r, previous, carried, holds, present)
            r["last_pass"] = label or pilot_passes.get(cid, "A")
            r["source_file"] = fname
            r["batch"] = batch_of.get(cid, "")
            attach_call_first_live_flags(r, "church", cid, live_receipts)
            r["website_live_verified"] = website_probe_verified("church", r, "church_id", "current_name", probes)
            current[cid] = r
            current_raw[cid] = raw_snapshot
    out = sorted(current.values(), key=lambda r: int(r["church_id"]))
    write("muse_results.csv", RESULT_COLS, out)
    return {r["church_id"]: r["source_file"] for r in out}, fps


def candidate_from_v2(r: dict, cid: str, task: str) -> dict:
    """A/B rows carry one source for the whole row; it backs the address if there is one."""
    has_addr = bool(r.get("street_address"))
    return {
        **r, "candidate_id": cid, "task": task, "format": "v2", "status": "",
        "address_source_url": r.get("source_url", "") if has_addr else "",
        "address_source_type": r.get("source_type", "") if has_addr else "",
        "possible_match_id": r.get("possible_match_church_id", ""),
    }


def drop_stale_facts(raw: dict, cid: str) -> dict:
    """Blank the fact groups STALE_CANDIDATE_FACTS names, while they still cite that source."""
    raw = dict(raw)
    for g, cols in STALE_FACT_COLS.items():
        url = STALE_CANDIDATE_FACTS.get((cid, g))
        if url and raw.get(f"{g}_source_url", "").strip() == url:
            raw.update(dict.fromkeys(cols, ""))
    return raw


def build_candidates(overlays: tuple[dict, dict] = ({}, {}), used: dict | None = None,
                     carried_files: dict[tuple[str, str, str], str] | None = None
                     ) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    used = {} if used is None else used
    carried_files = {} if carried_files is None else carried_files
    live_receipts = load_call_first_receipts(RET / "recheck" / RECEIPT_FILENAME)
    probes = load_website_probes()
    current: dict[str, dict] = {}
    current_raw: dict[str, dict] = {}
    source_of_group: dict[tuple[str, str], str] = {}
    fps: dict[tuple[str, str], str] = {}
    for fname, task in CANDIDATE_FILES + package_files("new_candidates"):
        rows = read(fname)
        if rows is None:
            continue
        bulk = frozenset(bulk_stamps(rows))
        for i, r in enumerate(rows, 1):
            if "candidate_ref" in r:  # v3
                cid = r["candidate_ref"]
                r = apply_overlays(r, "candidate", cid, overlays, used)
                r = drop_stale_facts(r, cid)
                previous = current.get(cid)
                previous_raw = current_raw.get(cid)
                if previous:
                    for col in CANDIDATE_IDENTITY_COLS:
                        if not (r.get(col) or "").strip() and (previous.get(col) or "").strip():
                            r[col] = previous[col]
                r, carried, holds, present = _carry_missing_groups(r, previous, previous_raw)
                for group in carried:
                    old_file = source_of_group.get((cid, group), previous.get("source_file", ""))
                    if old_file:
                        carried_files[("candidate", cid, group)] = old_file
                        source_of_group[(cid, group)] = old_file
                for group in present:
                    if group in GROUPS:
                        carried_files.pop(("candidate", cid, group), None)
                        source_of_group[(cid, group)] = fname
                for g, fp in raw_fingerprints(r, GROUPS).items():
                    fps[(cid, g)] = fp
                r = {**r, "candidate_id": cid, "task": r.get("task") or task, "format": "v3"}
                # A work package that re-delivers a ref is a re-check (refs are permanent, D11):
                # the region/round the candidate came from stays. Task E's rebuild of A/B is a pass of its own.
                if previous and re.match(r"WP\d{4}$", task):
                    r["task"] = previous["task"]
            else:
                cid = f"{task}-{i:02d}"
                release(used, "candidate", cid)
                for g in GROUPS:
                    fps.pop((cid, g), None)
                fps[(cid, "address")] = fact_fingerprint(r, "candidate")  # v2 source backs the address
                previous = None; carried = []; holds = {}
                present = [g for g in CARRY_GROUPS if not _group_missing(r, g)]
                r = candidate_from_v2(r, cid, task)
            raw_snapshot = _carry_snapshot(r)
            r = sanitize(r, fname, bulk)
            _finalize_carried_row(r, previous, carried, holds, present)
            host = r.get("meets_in_building_of", "")
            r["host_church_id"] = host if host.isdigit() else ""
            r["host_venue_name"] = "" if host.isdigit() else host
            pm = r.get("possible_match_id", "")
            r["possible_match_church_id"] = pm if pm.isdigit() else ""
            r["possible_match_candidate_id"] = CANDIDATE_DUPLICATES_OF_CANDIDATE.get(cid) or ("" if pm.isdigit() else pm)
            r["duplicate_of_church_id"] = (CANDIDATE_DUPLICATES.get(cid)
                                           or CANDIDATE_DUPLICATES_BY_NAME.get((task, r["candidate_name"]), ""))
            r["last_pass"] = task
            r["source_file"] = fname
            attach_call_first_live_flags(r, "candidate", cid, live_receipts)
            r["website_live_verified"] = website_probe_verified(
                "candidate", r, "candidate_id", "candidate_name", probes)
            current[cid] = r
            current_raw[cid] = raw_snapshot
    out = sorted(current.values(), key=lambda r: r["candidate_id"])
    write("muse_candidates.csv", CAND_COLS, out)
    return {r["candidate_id"]: r["source_file"] for r in out}, fps


TRANSIENT_HTTP = {"", "408", "425", "429", "500", "502", "503", "504"}  # "" = timeout / connection error
DECISIVE = {"verified", "not_found", "partial", "not_an_excerpt", "source_gone"}  # verdicts that judge the fact
CARRY_DAYS = 30


def load_history(stem: str) -> dict[tuple[str, str, str], list[tuple[str, str]]]:
    """Every (checked_at, verdict) per (row_key, group, fact_fingerprint) in the re-check history."""
    path = RET / "recheck" / "history" / f"{stem}.csv"
    hist: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("fact_fingerprint"):
                    hist.setdefault((r["row_key"], r["group"], r["fact_fingerprint"]), []).append(
                        (r["checked_at"], r["verdict"]))
    return hist


def carry_over(verdict: str, http_status: str, checked_at: str, key: tuple[str, str, str],
               history: dict[tuple[str, str, str], list[tuple[str, str]]]) -> tuple[str, str, bool]:
    """Keep a recent 'verified' through a transient fetch failure, and only then.

    - The latest check couldn't fetch the page for a transient reason (timeout,
      connection error, 408/425/429/5xx). A 404/410 is 'source_gone' and never carries.
    - The fact is the one verified (same fingerprint).
    - Among earlier checks of that fact, the latest one that actually judged it
      (verified / not_found / partial / not_an_excerpt / source_gone) is 'verified':
      verified -> not_found -> fetch_failed stays unverified.
    - That verification is at most CARRY_DAYS old.
    Returns (verdict, checked_at, carried); checked_at is then the verification relied on."""
    if verdict != "fetch_failed" or str(http_status or "") not in TRANSIENT_HTTP or not checked_at:
        return verdict, checked_at, False
    decisive = [(t, v) for t, v in history.get(key, []) if v in DECISIVE and t and t <= checked_at]
    if not decisive:
        return verdict, checked_at, False
    last_t, last_v = max(decisive)
    if last_v != "verified":
        return verdict, checked_at, False
    try:
        age = datetime.fromisoformat(checked_at.replace("Z", "+00:00")) - datetime.fromisoformat(last_t.replace("Z", "+00:00"))
    except ValueError:
        return verdict, checked_at, False
    if timedelta(0) <= age <= timedelta(days=CARRY_DAYS):
        return "verified", last_t, True
    return verdict, checked_at, False


def _history_bounds(entries: list[tuple[str, str]], emitted_verdict: str) -> tuple[str, str]:
    """(first_failure_at, last_success_at) for one fact's check history.

    The 60-day readiness keep starts at the first failed check after the last
    successful check of this exact fact fingerprint; a later repeat failure
    never moves that date. If the current check is verified there is no active
    failure date.
    """
    points = sorted({(str(t), str(v)) for t, v in entries if t and v})
    last_success = max((t for t, v in points if v == "verified"), default="")
    if emitted_verdict == "verified":
        return "", last_success
    failures = [t for t, v in points if v != "verified" and (not last_success or t > last_success)]
    return (min(failures) if failures else ""), last_success


def _history_latest(entries: list[tuple[str, str]]) -> tuple[str, str]:
    points = sorted({(str(t), str(v)) for t, v in entries if t and v})
    return (points[-1] if points else ("", ""))


def _candidate_subject_id(fname: str, key: str) -> str:
    if key.startswith("row"):  # v2 rows are numbered
        return f"{fname.split('_')[-1][0]}-{int(key[3:]):02d}"
    return key


def _history_subject(stem: str, key: str) -> tuple[str, str]:
    """(subject_type, subject_id) for one re-check history row.

    Older package history files mix directory church ids (numeric) and
    candidate ids (``A-02``, ``WP0004-001``, or v2 ``row1``). The row itself
    identifies the kind, so combining files never attributes a fact to another
    subject.
    """
    if key.startswith("row"):
        return "candidate", _candidate_subject_id(f"{stem}.csv", key)
    if key.isdigit():
        return "church", key
    return "candidate", key


def load_all_history() -> dict[tuple[str, str, str, str], set[tuple[str, str]]]:
    """Combined check history across every return file in recheck/history."""
    out: dict[tuple[str, str, str, str], set[tuple[str, str]]] = {}
    base = RET / "recheck" / "history"
    if not base.is_dir():
        return out
    for path in sorted(base.glob("*.csv")):
        stem = path.stem
        try:
            with path.open(encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    key, group, fp = r.get("row_key", ""), r.get("group", ""), r.get("fact_fingerprint", "")
                    checked_at, verdict = r.get("checked_at", ""), r.get("verdict", "")
                    if not key or not group or not fp or not checked_at or not verdict:
                        continue
                    subject_type, subject_id = _history_subject(stem, key)
                    fact_group = "address" if group in ("candidate", "worship") else group
                    out.setdefault((subject_type, subject_id, fact_group, fp), set()).add(
                        (checked_at, verdict))
        except (OSError, KeyError, csv.Error):
            continue
    return out


def build_source_checks(church_files: dict[str, str], cand_files: dict[str, str],
                        fps: dict[tuple[str, str], str], used: dict | None = None,
                        carried_files: dict[tuple[str, str, str], str] | None = None) -> None:
    """Attach re-check verdicts to the facts they were made for.

    A verdict counts only if its fact fingerprint equals the fingerprint of the row
    being published (value + source URL + excerpt). Otherwise it is "stale": a
    correction made after the check must be re-checked, not inherit "verified".
    """
    rows, missing, stale, carried_n = [], set(), 0, 0
    combined_history = load_all_history()
    carried_files = carried_files or {}
    seen_carried = set()
    previous_checks = {}
    previous_path = SEEDS / "source_checks.csv"
    if previous_path.exists():
        try:
            with previous_path.open(encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    previous_checks[(r["subject_type"], r["subject_id"], r["fact_group"])] = r
        except (OSError, KeyError):
            previous_checks = {}
    for subject_type, files in (("church", church_files), ("candidate", cand_files)):
        by_file: dict[str, dict[str, set[str]]] = {}
        for sid, new_fname in files.items():
            for group in GROUPS:
                fname = carried_files.get((subject_type, sid, group), new_fname)
                by_file.setdefault(fname, {}).setdefault(sid, set()).add(group)
        for fname, wanted_groups in by_file.items():
            path = RET / "recheck" / f"{Path(fname).stem}.csv"
            if not path.exists():
                missing.add(fname)
                continue
            wanted = set(wanted_groups)
            history = load_history(Path(fname).stem)
            with path.open(encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    key = r["row_key"]
                    if subject_type == "candidate" and key.startswith("row"):  # v2 rows are numbered
                        key = f"{fname.split('_')[-1][0]}-{int(key[3:]):02d}"
                    if key not in wanted:
                        continue
                    group = "address" if r["group"] == "candidate" else r["group"]
                    if group not in wanted_groups.get(key, set()):
                        continue
                    if (subject_type, key, group) in (used or {}):
                        continue  # this fact now comes from an S/W answer, checked below
                    current_fp = fps.get((key, group))
                    if current_fp is None:  # that fact is no longer in the row
                        continue
                    raw_verdict, raw_checked_at = r["verdict"], r["checked_at"]
                    verdict, checked_at, carried = raw_verdict, raw_checked_at, False
                    entries = list(combined_history.get((subject_type, key, group, current_fp), ()))
                    if r.get("fact_fingerprint") != current_fp:
                        verdict, stale = "stale", stale + 1
                        entries = []
                    else:
                        entries.append((raw_checked_at, raw_verdict))
                        verdict, checked_at, carried = carry_over(
                            verdict, r.get("http_status", ""), checked_at, (r["row_key"], r["group"], current_fp), history)
                        carried_n += carried
                    first_failure_at, last_success_at = _history_bounds(entries, verdict)
                    rows.append({"subject_type": subject_type, "subject_id": key, "fact_group": group,
                                 "verdict": verdict, "http_status": r["http_status"],
                                 "match_mode": r["match_mode"], "checked_at": checked_at,
                                 "carried_over": "true" if carried else "false",
                                 "fact_fingerprint": current_fp,
                                 "first_failure_at": first_failure_at,
                                 "last_success_at": last_success_at})
                    if (subject_type, key, group) in carried_files:
                        seen_carried.add((subject_type, key, group))
    # If a carried group's old re-check file is unavailable (or its proof came
    # from an earlier overlay), keep the previous verified verdict and date.
    for key, old_file in sorted(carried_files.items()):
        if key in seen_carried or key in (used or {}):
            continue
        subject_type, sid, group = key
        previous = previous_checks.get(key)
        current_fp = fps.get((sid, group))
        if not previous or current_fp is None:
            continue
        # A verdict may be reused only for the exact fact it was made for. Old
        # source_checks rows without a fingerprint prove nothing and are dropped.
        if previous.get("fact_fingerprint") != current_fp:
            continue
        entries = list(combined_history.get((subject_type, sid, group, current_fp), ()))
        if entries:
            first_failure_at, last_success_at = _history_bounds(entries, previous.get("verdict", ""))
        else:
            first_failure_at = previous.get("first_failure_at", "")
            last_success_at = previous.get("last_success_at", "")
        rows.append({"subject_type": subject_type, "subject_id": sid, "fact_group": group,
                     "verdict": previous.get("verdict", ""), "http_status": previous.get("http_status", ""),
                     "match_mode": previous.get("match_mode", ""), "checked_at": previous.get("checked_at", ""),
                     "carried_over": previous.get("carried_over", "false"),
                     "fact_fingerprint": current_fp,
                     "first_failure_at": first_failure_at,
                     "last_success_at": last_success_at})
    # Facts owned by an S/W answer: verdict from that file's own check, bound to the answer.
    overlay_checks: dict[str, dict] = {}
    for (subject_type, sid, group), (fname, check_group, o) in sorted((used or {}).items()):
        stem = Path(fname).stem
        if stem not in overlay_checks:
            path = RET / "recheck" / f"{stem}.csv"
            overlay_checks[stem] = {}
            if path.exists():
                with path.open(encoding="utf-8") as f:
                    overlay_checks[stem] = {(r["row_key"], r["group"]): r for r in csv.DictReader(f)}
            else:
                missing.add(fname)
        r = overlay_checks[stem].get((sid, check_group))
        if r is None:
            continue
        fp = fact_fingerprint(o, check_group)
        raw_verdict, raw_checked_at = r["verdict"], r["checked_at"]
        verdict, checked_at, carried = raw_verdict, raw_checked_at, False
        entries = list(combined_history.get((subject_type, sid, group, fp), ()))
        if r.get("fact_fingerprint") != fp:
            verdict, stale = "stale", stale + 1
            entries = []
        else:
            entries.append((raw_checked_at, raw_verdict))
            verdict, checked_at, carried = carry_over(verdict, r.get("http_status", ""), checked_at,
                                                      (r["row_key"], r["group"], fp), load_history(stem))
            carried_n += carried
        first_failure_at, last_success_at = _history_bounds(entries, verdict)
        rows.append({"subject_type": subject_type, "subject_id": sid, "fact_group": group,
                     "verdict": verdict, "http_status": r["http_status"], "match_mode": r["match_mode"],
                     "checked_at": checked_at, "carried_over": "true" if carried else "false",
                     "fact_fingerprint": fp,
                     "first_failure_at": first_failure_at,
                     "last_success_at": last_success_at})
    history_rows = []
    for (subject_type, subject_id, fact_group, fp), entries in sorted(combined_history.items()):
        first_failure_at, last_success_at = _history_bounds(list(entries), _history_latest(list(entries))[1])
        latest_checked_at, latest_verdict = _history_latest(list(entries))
        history_rows.append({
            "subject_type": subject_type, "subject_id": subject_id, "fact_group": fact_group,
            "fact_fingerprint": fp, "latest_checked_at": latest_checked_at,
            "latest_verdict": latest_verdict, "first_failure_at": first_failure_at,
            "last_success_at": last_success_at,
        })
    write("check_history.csv", CHECK_HISTORY_COLS, history_rows)
    write("source_checks.csv", SOURCE_CHECK_COLS, rows)
    if carried_n:
        print(f"  {carried_n} verdicts carried over a transient fetch failure (verified within {CARRY_DAYS} days)")
    if stale:
        print(f"  WARNING: {stale} re-check verdicts are stale (fact changed or checked before "
              f"fingerprints existed); those facts stay hidden until recheck_sources.py runs again.")
    for fname in sorted(missing):
        print(f"  WARNING: no re-check for {fname}: its web facts stay hidden. Run:\n"
              f"    analytics/.venv/bin/python analytics/scripts/recheck_sources.py {RET / fname}")


def _norm_url(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower().replace("http://", "").replace("https://", "").replace("www.", ""))


# ---------------------------------------------------------------- audit grading
# Complete, normalized comparisons (review of PR #41, issue 3). Anything that can't
# be compared confidently is "needs_review", never "agree".

TIME_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?\s?m\.?|p\.?\s?m\.?)(?![a-z])", re.I)
BARE_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\b(?!\s*[ap]\.?\s?m)", re.I)


def parse_times(text: str) -> set[str] | None:
    """Times as 24h HH:MM. None if any time lacks AM/PM (can't compare)."""
    t = text.lower()
    found = set()
    for h, m, ap in TIME_RE.findall(t):
        hour = int(h) % 12 + (12 if ap.startswith("p") else 0)
        found.add(f"{hour:02d}:{int(m or 0):02d}")
    if BARE_TIME_RE.search(TIME_RE.sub(" ", t)):
        return None
    return found


def grade_service_times(auditor: str, muse: str) -> str:
    a, m = parse_times(auditor), parse_times(muse)
    if a is None or m is None or not a or not m:
        return "needs_review"
    return "agree" if a <= m else "disagree"  # every time the auditor found is in Muse's answer


STREET_SUFFIX = {"street": "st", "st": "st", "avenue": "ave", "ave": "ave", "av": "ave", "boulevard": "blvd",
                 "blvd": "blvd", "drive": "dr", "dr": "dr", "road": "rd", "rd": "rd", "lane": "ln", "ln": "ln",
                 "court": "ct", "ct": "ct", "way": "way", "place": "pl", "pl": "pl", "circle": "cir",
                 "cir": "cir", "highway": "hwy", "hwy": "hwy", "real": "real", "parkway": "pkwy", "pkwy": "pkwy",
                 "terrace": "ter", "ter": "ter"}
DIRECTION = {"north": "n", "n": "n", "south": "s", "s": "s", "east": "e", "e": "e", "west": "w", "w": "w"}


def parse_street(text: str) -> tuple[str, tuple[str, ...], str | None] | None:
    """(house number, normalized street tokens, ZIP or None). None if no house number."""
    t = text.lower().replace("\n", ", ").replace(".", "")  # "W. 42nd" -> "w 42nd"; lines end a part
    t = re.sub(r"[^a-z0-9\s,]", " ", t)
    m = re.search(r"\b(\d+)\s+([a-z0-9 ]+?)\s*(?:,|$)", t)
    if not m:
        return None
    tokens, street = m.group(2).split(), []
    for tok in tokens:
        tok = DIRECTION.get(tok, STREET_SUFFIX.get(tok, tok))
        street.append(tok)
        if tok in STREET_SUFFIX.values():
            break
    zips = re.findall(r"\b(9\d{4})(?:\s*\d{4})?\b", t)
    return m.group(1), tuple(street), (zips[-1] if zips else None)


def grade_street(auditor: str, muse: str) -> str:
    a, m = parse_street(auditor), parse_street(muse)
    if a is None or m is None:
        return "needs_review"
    if a[0] != m[0] or a[1] != m[1]:
        return "disagree"
    if a[2] and m[2] and a[2] != m[2]:
        return "disagree"
    return "agree"


def grade_phone(auditor: str, muse: str) -> str:
    a, m = re.sub(r"\D", "", auditor)[-10:], re.sub(r"\D", "", muse)[-10:]
    if len(a) < 10 or len(m) < 10:
        return "needs_review"
    return "agree" if a == m else "disagree"


# Owner verdicts the mechanical comparison cannot make on its own (76692: the old
# congregation closed and was replanted as Bridge City Church; both answers are true).
DEFINITION_DISAGREEMENTS = {("76692", "status"), ("76692", "service_times")}


def build_reviews() -> None:
    key_rows, ws_rows = read("audit_key.csv"), read("audit_worksheet.csv")
    out = []
    if key_rows and ws_rows:
        key = {(r["church_id"], r["field"]): r for r in key_rows}
        for r in ws_rows:
            ans = (r.get("your_answer") or "").strip()
            if not ans:
                continue
            mv = key[(r["church_id"], r["field"])]["muse_value"]
            f = r["field"]
            if (r["church_id"], f) in DEFINITION_DISAGREEMENTS:
                verdict = "definition_disagreement"
            elif f == "pin":
                verdict = "agree" if (ans == "at_building") == (mv == "matches") else "disagree"
            elif f == "phone":
                verdict = grade_phone(ans, mv)
            elif f == "street_address":
                verdict = grade_street(ans, mv)
            elif f == "official_url":
                verdict = "agree" if _norm_url(ans).rstrip("/") == _norm_url(mv).rstrip("/") or (ans.lower() == "none" and not mv) else "disagree"
            elif f == "service_times":
                verdict = grade_service_times(ans, mv)
            else:
                verdict = "agree" if ans.lower() == mv.lower() else "disagree"
            out.append({
                "review_id": f"{r['church_id']}-{f}", "church_id": r["church_id"], "stratum": r["stratum"],
                "field": f, "auditor_value": ans.replace("\n", " ").strip(), "muse_value": mv,
                "verdict": verdict, "evidence_url": r.get("evidence_url", ""), "reviewer": "yujun",
                "reviewed_on": "2026-10-19",
            })
    write("quality_reviews.csv", QUALITY_REVIEW_COLS, out)


GEOCODE_COLS = ["geo_id", "subject_type", "subject_id", "status", "latitude", "longitude", "match_type",
                "matched_address", "tiger_line_id", "side", "distance_from_current_pin_m", "geocoded_at",
                "geocoded_street", "geocoded_city", "geocoded_zip", "input_sha256"]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def geocode_binding(exports: Path) -> tuple[str, Path | None]:
    """(output sha256, the input file it is bound to, or None). The input is the one
    whose sha256 the receipt records, and only if the receipt names this exact output.
    A receipt for another output (an interrupted write) proves nothing about this one;
    the batch metadata authenticates its raw response, not the output. drive_sync keys
    its "already built" marker on this pair, so fixing only the receipt still rebuilds."""
    output, recon = exports / "geocode_output.csv", exports / "geocode_reconciliation.json"
    if not output.exists():
        return "", None
    out_sha, digest = _sha256(output), None
    if recon.exists():
        receipt = json.loads(recon.read_text(encoding="utf-8"))
        if receipt.get("output_sha256") == out_sha:
            digest = receipt.get("input_sha256")
    source = next((p for p in sorted(exports.glob("geocode_input*.csv")) if digest and _sha256(p) == digest), None)
    return out_sha, source


def build_geocodes() -> None:
    """Census pins, each bound to the address it was geocoded from (geocode_binding).
    No verified binding, no pins."""
    rows = []
    output = EXPORTS / "geocode_output.csv"
    _, source = geocode_binding(EXPORTS)
    digest = _sha256(source) if source else None
    if output.exists() and source is None:
        print("  WARNING: geocode_output.csv has no receipt naming it and its input; no pins used")
    if source is not None:
        with source.open(encoding="utf-8-sig") as f:
            asked = {r["geo_id"]: r for r in csv.DictReader(f)}
        with output.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                a = asked.get(r["geo_id"])
                if a is None:
                    continue
                subject_type, subject_id = r["geo_id"].split(":", 1)
                rows.append({**r, "subject_type": subject_type, "subject_id": subject_id,
                             "geocoded_street": a["street"], "geocoded_city": a["city"],
                             "geocoded_zip": a["zip"], "input_sha256": digest})
    write("geocodes.csv", GEOCODE_COLS, rows)


def build_dedup() -> None:
    with (ROOT / "dedup_report.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    write("dedup_candidates.csv", list(rows[0]), rows)


def expected_seed_columns() -> dict[str, list[str]]:
    """The CSV header each build_seeds-generated seed file must have."""
    expected = {
        "muse_manifest.csv": MANIFEST_COLS,
        "muse_results.csv": RESULT_COLS,
        "muse_candidates.csv": CAND_COLS,
        "source_checks.csv": SOURCE_CHECK_COLS,
        "check_history.csv": CHECK_HISTORY_COLS,
        "quality_reviews.csv": QUALITY_REVIEW_COLS,
        "geocodes.csv": GEOCODE_COLS,
    }
    report = ROOT / "dedup_report.csv"
    if report.is_file():
        try:
            with report.open(encoding="utf-8-sig", newline="") as f:
                header = next(csv.reader(f), [])
        except (OSError, UnicodeDecodeError):
            header = []
        if header:
            expected["dedup_candidates.csv"] = header
    return expected


def stale_seed_columns(seeds_dir: Path | None = None) -> list[str]:
    """Generated seed files missing or whose header differs from what this code writes."""
    directory = SEEDS if seeds_dir is None else Path(seeds_dir)
    stale = []
    for name, cols in expected_seed_columns().items():
        path = directory / name
        if not path.is_file():
            stale.append(name)
            continue
        try:
            with path.open(encoding="utf-8-sig", newline="") as f:
                header = next(csv.reader(f), [])
        except (OSError, UnicodeDecodeError):
            stale.append(name)
            continue
        if header != list(cols):
            stale.append(name)
    return stale


def main(argv: list[str] | None = None) -> int:
    global RET
    global ALLOW_MISSING_INPUTS
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--returns", type=Path, default=RET, help="directory holding the Muse returns")
    ap.add_argument("--allow-missing-inputs", "--allow-missing", dest="allow_missing_inputs",
                    action="store_true",
                    help="override the seed guard and build even when received returns or re-checks are missing")
    ap.add_argument("--check-inputs", action="store_true",
                    help="only run the seed guard; build and publish nothing")
    ap.add_argument("--check-seed-columns", action="store_true",
                    help="only verify generated seed headers match this code; build and publish nothing")
    args = ap.parse_args(argv)
    RET = args.returns.resolve()
    previous_allow = ALLOW_MISSING_INPUTS
    ALLOW_MISSING_INPUTS = bool(args.allow_missing_inputs)
    try:
        if args.check_seed_columns:
            stale = stale_seed_columns()
            if stale:
                print("generated seed columns do not match build_seeds.py: " + ", ".join(stale),
                      file=sys.stderr)
                return 1
            return 0
        if args.check_inputs:
            check_intake_inputs(ALLOW_MISSING_INPUTS)
            return 0
        SEEDS.mkdir(parents=True, exist_ok=True)
        build_and_publish()
    except IntakeGuardError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        ALLOW_MISSING_INPUTS = previous_allow
    return 0


def build_and_publish() -> None:
    """Build every seed, then publish them all; a failure publishes none."""
    global STAGED, STAGED_STORE
    STAGED = []
    STAGED_STORE = {}
    _RECEIVED_CACHE.clear()
    try:
        build_all()
        publish_staged()
    except BaseException:
        discard_staged()
        STAGED = None
        STAGED_STORE = {}
        raise
    if store_seeds_dir() is not None:
        print(f"published the store's {MANIFEST} with its seeds")
    STAGED = None
    STAGED_STORE = {}


def build_all() -> None:
    check_intake_inputs()
    batch_of = build_manifest()
    overlays, used = load_overlays(), {}
    carried_files: dict[tuple[str, str, str], str] = {}
    church_files, church_fps = build_results(batch_of, overlays, used, carried_files)
    cand_files, cand_fps = build_candidates(overlays, used, carried_files)
    build_source_checks(church_files, cand_files, {**church_fps, **cand_fps}, used, carried_files)
    if used:
        n_s = sum(1 for k in used if k[2] == "service")
        print(f"  overlays applied: {n_s} service answers (S), "
              f"{len(overlays[1]) - len(STALE_W)} verified worship answers (W), "
              f"{sum(1 for k in used if k[2] == 'address')} of them with a corrected street")
    if STALE_W:
        print(f"  WARNING: {len(STALE_W)} W answers are for an address the record no longer has; not used, "
              f"ask again: {', '.join(f'{t}:{i}' for t, i in sorted(STALE_W))}")
    build_reviews()
    build_dedup()
    build_geocodes()


if __name__ == "__main__":
    raise SystemExit(main())
