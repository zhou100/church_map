"""Read-only publication eligibility. No apply path exists in this module.

Decisions are at church-row grain: one unsafe replacement blocks that whole row.
Owner-approved safe replacements (2026-12-17) do not hold the row: a city paired
with a newly filled address whose pin matches/is <= 500 m, a house-number
completion on the same street, an own-site phone or a verified website without a
root-to-subpage downgrade, and Census pin corrections <= 5 km in the same city
with an Exact match, high/medium confidence and no conflict/closure notes.
Every written value keeps its old/new row in publish_log.
Clear-held rows and D-1 writes other than a directory church's fill from no label
to a visible label are set aside row by row for approval by name; they do not
veto the rest of the run. Private field evidence is copied from the exact
publisher plan, never rebuilt.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
import re
import time
from zoneinfo import ZoneInfo

from scripts import scope_clear
from scripts.call_first_publish import (
    READINESS_CLEAR_REASON_FIELD,
    READINESS_DOWNGRADE_LIMIT,
    READINESS_DOWNGRADE_REASON,
    READINESS_FIELD,
    READINESS_REMOVE_LIMIT,
    READINESS_REMOVE_REASON,
    READINESS_UPGRADE_LIMIT,
    READINESS_UPGRADE_REASON,
    is_readiness_ordinary_downgrade_or_clear,
    is_readiness_positive_removal,
    is_readiness_only_row,
    is_readiness_transition,
    is_readiness_upgrade,
    positive_clear_reason,
)
from scripts.publish_verified import COLUMNS, _blank
from muse_handoff.validate_returns import STREET_SUFFIX, notes_have_conflict
from muse_handoff.dataless_io import allow_dataless_materialization

allow_dataless_materialization()

REASONS = frozenset({
    'replace', 'coordinate_move_gt_50m', 'invalid_change', 'possible_match',
    'low_match_confidence', 'shared_address', 'identity_evidence_missing',
    'auto_limit', 'd1_write',
    'stale_as_of_date', 'revert_since_publish', 'dbt_not_passed',
    'read_only', 'health_unavailable', 'scope_clear_held', 'pending_fill_limit',
    READINESS_DOWNGRADE_REASON, READINESS_REMOVE_REASON, READINESS_UPGRADE_REASON,
})
D1_FIELDS = frozenset({'scope_status', 'display_tradition'})
FACT_ROW_LIMIT = 200
PENDING_FILL_LIMIT = 2000


def is_pending_fill(kind, change):
    """An existing church with no label becomes pending. It stays visible, so it
    is exempt from D-1 set-aside and from the 200-row fact limit."""
    field, action, old, new = change
    return (kind == 'update' and field == 'scope_status' and action == 'fill'
            and _blank(old) and new == 'pending')


def is_allowed_d1_fill(entry, change):
    """A pending fill, or a directory church's fill to any visible label."""
    return is_pending_fill(entry['kind'], change) or scope_clear.is_directory_visible_fill(entry, change)


def normalized(value):
    return ' '.join(str(value or '').split()).casefold()


def distance_m(old, new):
    """Great-circle distance, with coordinates in (latitude, longitude)."""
    a, b = map(math.radians, old)
    c, d = map(math.radians, new)
    h = math.sin((c-a)/2)**2 + math.cos(a)*math.cos(c)*math.sin((d-b)/2)**2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(h)))


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return normalized(value) in {'true', 't', '1', 'yes'}


def _number(value):
    if _blank(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _notes_conflict(row: dict) -> bool:
    """P2 guard: notes record a conflict/closure, either as a flag or raw text."""
    if _truthy(row.get('notes_conflict')):
        return True
    return notes_have_conflict(str(row.get('notes') or ''))


_DIRECTION_WORDS = {
    'north': 'n', 'n': 'n', 'south': 's', 's': 's', 'east': 'e', 'e': 'e', 'west': 'w', 'w': 'w',
    'northeast': 'ne', 'ne': 'ne', 'northwest': 'nw', 'nw': 'nw',
    'southeast': 'se', 'se': 'se', 'southwest': 'sw', 'sw': 'sw',
}


def _street_parts(value, drop_house: bool = False):
    """(directions, street types, name words) for one street string.

    Direction words and street types are kept separately so a house-number
    completion can require that present words on both sides do not contradict
    each other, while a word missing on one side is allowed.
    """
    tokens = re.findall(r"[a-z0-9]+", str(value or '').casefold())
    if drop_house and tokens and re.fullmatch(r"\d+[a-z]?", tokens[0]):
        tokens = tokens[1:]
    directions, types, core = [], [], []
    for token in tokens:
        if token in _DIRECTION_WORDS:
            directions.append(_DIRECTION_WORDS[token])
        elif token in STREET_SUFFIX:
            types.append(STREET_SUFFIX[token])
        else:
            core.append(token)
    return tuple(directions), tuple(types), tuple(core)


def _house_number_completion(old, new) -> bool:
    """P1: address replace is only a house number added to the same street.

    Present directions and street types on both sides must agree; a missing
    direction or type on one side is allowed ("Main" -> "123 Main St").
    """
    if not re.match(r"^\s*\d+[a-z]?\s+\S", str(new or ''), re.I):
        return False
    if re.match(r"^\s*\d", str(old or '')):
        return False
    old_dirs, old_types, old_core = _street_parts(old)
    new_dirs, new_types, new_core = _street_parts(new, drop_house=True)
    if old_dirs and new_dirs and old_dirs != new_dirs:
        return False
    if old_types and new_types and old_types != new_types:
        return False
    return bool(old_core or old_types or old_dirs) and old_core == new_core


def _url_parts(url):
    text = str(url or '').strip()
    if not text:
        return None
    from urllib.parse import urlparse
    parsed = urlparse(text if '://' in text else 'https://' + text)
    host = (parsed.hostname or '').lower().removeprefix('www.')
    path = (parsed.path or '').strip('/')
    return host, path


def _website_replace_safe(old, new) -> bool:
    """P1 website hygiene: never downgrade a root URL to a staff/events/calendar sub-page."""
    old_parts, new_parts = _url_parts(old), _url_parts(new)
    if new_parts is None:
        return False
    new_host, new_path = new_parts
    if not new_host:
        return False
    if old_parts is not None:
        _, old_path = old_parts
        if not old_path and new_path:
            return False
    segments = [part for part in new_path.split('/') if part]
    if any(part in {'staff', 'events', 'calendar'} for part in segments):
        return False
    return True


def _website_verified(row: dict) -> bool:
    if 'website_verified' in row and row.get('website_verified') is not None:
        return _truthy(row.get('website_verified'))
    evidence = normalized(row.get('url_evidence'))
    return evidence not in {'', 'name_only'}


def _same_city(p: dict) -> bool:
    """P2: directory city and Muse city must both be known and agree."""
    row, current = p['row'], p.get('current') or {}
    directory_city = row.get('directory_city')
    muse_city = row.get('muse_city')
    if _blank(directory_city):
        directory_city = current.get('city')
    if _blank(muse_city):
        muse_city = row.get('city')
    if _blank(directory_city) or _blank(muse_city):
        return False  # missing evidence fails closed
    return normalized(directory_city) == normalized(muse_city)


def _pin_move_safe(p: dict, movement: float | None) -> bool:
    """P2: coordinate move <= 5 km, same city, Exact, high/medium, no conflict/closure."""
    if p.get('kind') != 'update' or movement is None:
        return False
    row = p['row']
    if movement > 5000 and not math.isclose(movement, 5000, abs_tol=1e-8):
        return False
    if normalized(row.get('match_confidence')) not in {'high', 'medium'}:
        return False
    match_type = normalized(row.get('match_type') or row.get('geocode_match_type'))
    if match_type != 'exact':
        return False
    if not _same_city(p) or _notes_conflict(row):
        return False
    return True


def _safe_replace_field(p: dict, field: str, old, new, changes, pin_safe: bool) -> bool:
    """P1: every replaced field must be one of the approved safe categories."""
    if p.get('kind') != 'update':
        return False
    row = p['row']
    if field in {'latitude', 'longitude'}:
        return pin_safe
    if normalized(row.get('match_confidence')) not in {'high', 'medium'}:
        return False
    if field == 'address':
        return _house_number_completion(old, new)
    if field == 'city':
        has_address_fill = any(f == 'address' and a == 'fill' for f, a, *_ in changes)
        if not has_address_fill:
            return False
        pin_check = normalized(row.get('pin_check'))
        if pin_check == 'matches':
            return True
        moves = _number(row.get('proposed_pin_moves_m'))
        return (_truthy(row.get('proposed_pin_usable')) and moves is not None and moves <= 500)
    if field == 'phone':
        return normalized(row.get('phone_source_type')) == 'own_site'
    if field == 'website':
        return _website_verified(row) and _website_replace_safe(old, new)
    return False


def evaluate(plan, run_results, as_of_date, publish_log, health, *, now=None):
    """Pure gate; caller supplies read-only observations from this exact run.

    publish_log is ordered by its monotonic id, not client clocks. A revert
    after the latest insert/update blocks; a subsequent publication resets it.
    Missing/invalid health is distinct from an explicit READ_ONLY response.

    Rows held by the Clear test (scope_clear) and rows with a D-1 write other than
    a pending fill or a directory church's fill from no label to a visible label
    are set aside row by row: they stay pending for a person, never enter a
    routine section, and neither veto the run nor decide publish_gate for the rest.
    """
    now = now or datetime.now(ZoneInfo('America/Los_Angeles'))
    global_reasons = set()
    if as_of_date != now.astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat():
        global_reasons.add('stale_as_of_date')
    results = run_results.get('results') if isinstance(run_results, dict) else None
    if not isinstance(results, list) or not results or any(
            not isinstance(r, dict) or r.get('status') not in {'success', 'pass'} for r in results):
        global_reasons.add('dbt_not_passed')
    if not isinstance(health, dict) or type(health.get('read_only')) is not bool:
        global_reasons.add('health_unavailable')
    elif health['read_only']:
        global_reasons.add('read_only')
    last_publish = max((r['id'] for r in publish_log if r['action'] in {'insert', 'update'}), default=-1)
    if any(r['action'] == 'revert' and r['id'] > last_publish for r in publish_log):
        global_reasons.add('revert_since_publish')

    addresses = defaultdict(list)
    for i, p in enumerate(plan):
        if p['kind'] == 'insert':
            row = p['row']
            key = tuple(normalized(row.get(k)) for k in ('address', 'city', 'state', 'zip_code'))
            if key[0]:
                addresses[key].append((i, normalized(row.get('name'))))
    collisions = {i for group in addresses.values() if len({name for _, name in group}) > 1 for i, _ in group}
    decisions = []
    for i, p in enumerate(plan):
        reasons = set()
        changes = p['changes']
        if p['kind'] not in {'insert', 'update'} or not changes:
            reasons.add('invalid_change')
        row = p['row']
        if any(field == 'address' for field, *_ in changes) and _blank(row.get('city')):
            reasons.add('invalid_change')  # hold: never publish a street without its city
        if p['kind'] == 'insert':
            keys = ('possible_match_church_id', 'possible_match_candidate_id', 'match_confidence')
            if any(k not in row for k in keys):
                reasons.add('identity_evidence_missing')
            if any(not _blank(row.get(k)) for k in keys[:2]):
                reasons.add('possible_match')
            if normalized(row.get('match_confidence')) == 'low':
                reasons.add('low_match_confidence')
            if i in collisions:
                reasons.add('shared_address')
        changed_coords = {f: (old, new) for f, _, old, new in changes
                          if f in {'latitude', 'longitude'}}
        prior = p.get('current', {})
        coords = {f: changed_coords.get(f, (prior.get(f), prior.get(f)))
                  for f in ('latitude', 'longitude')}
        movement = None
        if changed_coords and all(not _blank(v) for pair in coords.values() for v in pair):
            movement = distance_m((float(coords['latitude'][0]), float(coords['longitude'][0])),
                                  (float(coords['latitude'][1]), float(coords['longitude'][1])))
            if movement > 50 and not math.isclose(movement, 50, abs_tol=1e-8):
                if not _pin_move_safe(p, movement):
                    reasons.add('coordinate_move_gt_50m')
        pin_safe = _pin_move_safe(p, movement) if changed_coords else False
        for field, action, old, new in changes:
            if field == READINESS_FIELD:
                if not is_readiness_transition((field, action, old, new), kind=p['kind'], row=row):
                    reasons.add('invalid_change')
                continue
            if field not in COLUMNS or action not in {'fill', 'replace'} or _blank(new):
                reasons.add('invalid_change')
            if action == 'replace' or not _blank(old):
                if not _safe_replace_field(p, field, old, new, changes, pin_safe):
                    reasons.add('replace')
        # Owner decision 2026-11-06: phone evidence must not veto publication.
        # Upstream display/withholding rules are unchanged. A Clear-held row is set
        # aside whole. A pending fill and a directory church's fill to a visible
        # label are routine; other D-1 writes are set aside row by row for a person
        # and need full-review approval. They do not veto the run.
        if p.get('held_reason') == scope_clear.HELD_REASON:
            reasons.add(scope_clear.HELD_REASON)
        elif any(c[0] in D1_FIELDS and not is_allowed_d1_fill(p, c) for c in changes):
            reasons.add('d1_write')
        clear_row = dict(row or {})
        if READINESS_CLEAR_REASON_FIELD not in clear_row:
            reason = positive_clear_reason(clear_row)
            if reason:
                clear_row[READINESS_CLEAR_REASON_FIELD] = reason
        decisions.append({'kind': p['kind'], 'subject': p['subject'], 'church_id': p['church_id'],
                          'changes': changes, 'prior_coordinates': {k: prior.get(k) for k in ('latitude', 'longitude')},
                          'evidence': {k: row.get(k) for k in (
                              'possible_match_church_id', 'possible_match_candidate_id',
                              'match_confidence', 'personal_phone_withheld',
                              'name', 'address', 'city', 'state', 'zip_code')} | {
                              READINESS_CLEAR_REASON_FIELD: clear_row.get(READINESS_CLEAR_REASON_FIELD)},
                          'reasons': sorted(reasons),
                          '_readiness_upgrade': p['kind'] != 'insert' and any(
                              is_readiness_upgrade(c, kind=p['kind']) for c in changes),
                          '_readiness_positive': any(is_readiness_positive_removal(c, clear_row) for c in changes),
                          '_readiness_ordinary': any(
                              is_readiness_ordinary_downgrade_or_clear(c, clear_row) for c in changes)})
    # The fact limit counts a row unless a pending fill or readiness-status write is all it writes.
    if sum(not r['reasons'] and not all(is_pending_fill(r['kind'], c) for c in r['changes'])
           and not is_readiness_only_row(r)
           for r in decisions) > FACT_ROW_LIMIT:
        global_reasons.add('auto_limit')
    if sum(any(is_pending_fill(r['kind'], c) for c in r['changes']) for r in decisions) > PENDING_FILL_LIMIT:
        global_reasons.add('pending_fill_limit')
    # Three separate 200-row readiness limits for existing churches: ordinary
    # downgrades/clears, positive removals (closed/out-of-scope/duplicate), and
    # upgrades. A new-church insert with its first label is a section A insert
    # counted apart, not an upgrade. Over a limit only that batch is held and
    # listed; the others keep their path.
    if sum(r.get('_readiness_ordinary', False) for r in decisions) > READINESS_DOWNGRADE_LIMIT:
        for r in decisions:
            if r.get('_readiness_ordinary'):
                r['reasons'] = sorted(set(r['reasons']) | {READINESS_DOWNGRADE_REASON})
    if sum(r.get('_readiness_positive', False) for r in decisions) > READINESS_REMOVE_LIMIT:
        for r in decisions:
            if r.get('_readiness_positive'):
                r['reasons'] = sorted(set(r['reasons']) | {READINESS_REMOVE_REASON})
    if sum(r.get('_readiness_upgrade', False) for r in decisions) > READINESS_UPGRADE_LIMIT:
        for r in decisions:
            if r.get('_readiness_upgrade'):
                r['reasons'] = sorted(set(r['reasons']) | {READINESS_UPGRADE_REASON})
    for r in decisions:
        r['reasons'] = sorted(set(r['reasons']) | global_reasons)
        r['decision'] = 'pending' if r['reasons'] else 'auto'
    counts = Counter(reason for r in decisions for reason in r['reasons'])
    auto = sum(r['decision'] == 'auto' for r in decisions)
    held = counts[scope_clear.HELD_REASON] + counts['d1_write']
    summary = {'publish_auto_rows': auto, 'publish_pending_rows': len(decisions)-auto,
               'publish_gate': 'pending' if global_reasons or auto + held != len(decisions) else 'auto_eligible',
               **{'publish_reason_' + reason: counts[reason] for reason in sorted(REASONS)}}
    d1_held = [{'subject': r['subject'], 'church_id': r['church_id'],
                'fields': [c[0] for c in r['changes'] if c[0] in D1_FIELDS
                           and not is_allowed_d1_fill(r, c)],
                'reason': 'd1_write'}
               for r in decisions if 'd1_write' in r['reasons']]
    for r in decisions:
        r.pop('_readiness_upgrade', None)
        r.pop('_readiness_positive', None)
        r.pop('_readiness_ordinary', None)
    return {'rows': decisions, 'summary': summary, 'run_reasons': sorted(global_reasons),
            'd1_held': d1_held}


def plain(value):
    """JSON-safe value whose str() matches the diff CSV's (publish_verified._text)."""
    import datetime as dt
    from decimal import Decimal
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def digest_of(path):
    from scripts.muse_state_store import digest
    return digest(path.read_bytes())


def write_plan(path, run_id, diff_sha256, plan):
    from scripts.muse_shadow import write_json
    write_json(path, {'run_id': run_id, 'diff_sha256': diff_sha256, 'plan': [
        {'kind': p['kind'], 'subject': p['subject'], 'church_id': p['church_id'],
         'changes': [[f, a, plain(o), plain(n)] for f, a, o, n in p['changes']],
         'row': {k: plain(v) for k, v in p['row'].items()}} for p in plan]})


HEALTH_TIMEOUT_SECONDS = 15
HEALTH_DEADLINE_SECONDS = 120
HEALTH_RETRY_PAUSE_SECONDS = 2
HEALTH_RETRY_STATUSES = frozenset({502, 503, 504})


def fetch_health(base_url):
    """GET /api/health until a valid answer or the total retry deadline.

    Production sleeps when idle, so a cold start can take about 30 seconds.
    Retry only connection errors, timeouts and 502/503/504; any other response
    or invalid body returns None at once, and read_only=true is returned as is.
    Never forward credentials or follow redirects.
    """
    if not base_url or not str(base_url).strip():
        return None
    import requests
    url = str(base_url).strip().rstrip('/') + '/api/health'
    started = time.monotonic()
    while True:
        remaining = HEALTH_DEADLINE_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            return None
        retry = False
        try:
            response = requests.get(
                url,
                timeout=min(HEALTH_TIMEOUT_SECONDS, remaining),
                allow_redirects=False,
            )
            if response.status_code in HEALTH_RETRY_STATUSES:
                retry = True
            elif response.status_code != 200:
                return None
            else:
                value = response.json()
                return value if isinstance(value, dict) and type(value.get('read_only')) is bool else None
        except (requests.ConnectionError, requests.Timeout):
            retry = True
        except (requests.RequestException, ValueError, AttributeError):
            return None
        if not retry:
            return None
        remaining = HEALTH_DEADLINE_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            return None
        time.sleep(min(HEALTH_RETRY_PAUSE_SECONDS, remaining))


def dry_run(directory, receipt_path, results_path, returns_dir=None):
    """One read-only production snapshot supplies both plan and revert history."""
    import json
    import os
    import uuid
    import psycopg
    from psycopg.rows import dict_row
    from scripts import publish_verified as publisher
    from scripts.muse_shadow import write_json

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    receipt = json.loads(receipt_path.read_text())
    results = json.loads(results_path.read_text())
    # Fetch health before opening the read-only snapshots: a cold production API
    # can take up to the retry deadline, and waiting after them would skew
    # observed_at/freshness behind the network wait.
    health = fetch_health(os.environ.get('BACKEND_URL', ''))
    with psycopg.connect(os.environ['ANALYTICS_DATABASE_URL'], prepare_threshold=None) as ana:
        ana.execute('SET TRANSACTION READ ONLY')
        churches, new = publisher.load_marts(ana)
        readiness_available = publisher.readiness_source_available(ana)
        clear_reasons = (publisher.load_readiness_clear_reasons(ana)
                         if publisher.call_first_enabled_from_env() else None)
        # Evidence-only association: do not change marts' business predicates.
        with ana.cursor(row_factory=dict_row) as cur:
            candidates = {r['candidate_id']: r for r in cur.execute(
                'SELECT candidate_id, possible_match_church_id, possible_match_candidate_id, '
                'match_confidence, personal_phone_withheld FROM analytics.stg_muse_candidates').fetchall()}
            existing = {r['church_id']: r for r in cur.execute(
                'SELECT church_id, personal_phone_withheld FROM analytics.stg_muse_results').fetchall()}
        for row in churches:
            row.update({k: v for k, v in existing.get(row['church_id'], {}).items() if k != 'church_id'})
        for row in new:
            row.update({k: v for k, v in candidates.get(row['external_id'], {}).items() if k != 'candidate_id'})
        hidden_ids = sorted({c['church_id'] for c in churches if scope_clear.is_hidden(c.get('scope_status'))})
        evidence = {}
        if hidden_ids:
            with ana.cursor(row_factory=dict_row) as cur:
                evidence_rows = cur.execute(
                    'SELECT church_id, entity_type, muse_status, status_source_type, status_source_url, '
                    'address_source_type, address_source_url, duplicate_of_church_id, '
                    'current_name, street_address, phone, official_url, source_file '
                    'FROM analytics.stg_muse_results WHERE church_id = ANY(%s)', (hidden_ids,)).fetchall()
            if returns_dir is None:
                from pathlib import Path
                returns_dir = Path(__file__).resolve().parents[1] / 'muse_handoff' / 'returns'
            evidence = scope_clear.evidence_from_rows(evidence_rows, returns_dir)
    with psycopg.connect(os.environ['PUBLISH_DATABASE_URL'], prepare_threshold=None) as prod:
        prod.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        prod.execute("SET LOCAL search_path = pg_catalog, public")
        prod.execute("SET LOCAL statement_timeout = '60s'")
        publisher.check_schema(prod)
        plan = publisher.build_plan(prod, churches, new, clear_reasons=clear_reasons,
                                    readiness_source_available=readiness_available)
        with prod.cursor(row_factory=dict_row) as cur:
            logs = cur.execute('SELECT id, action FROM public.publish_log ORDER BY id').fetchall()
        scope_result = scope_clear.apply_scope_clear([], {}, {})
        if hidden_ids:
            target_ids = set()
            for item in evidence.values():
                raw_target = item.get('duplicate_of_church_id')
                try:
                    target_ids.add(int(str(raw_target).strip()))
                except (TypeError, ValueError):
                    pass
            ids = sorted(set(hidden_ids) | target_ids)
            with prod.cursor(row_factory=dict_row) as cur:
                production_rows = {int(r['church_id']): r for r in cur.execute(
                    'SELECT church_id, name, address, city, state, zip_code, phone, website, scope_status '
                    'FROM churches WHERE church_id = ANY(%s)', (ids,)).fetchall()}
            scope_result = scope_clear.apply_scope_clear(plan, evidence, production_rows)
            plan = scope_result['plan']
    run_id = 'pub-' + uuid.uuid4().hex
    diff = publisher.write_diff(plan, run_id, directory)
    # The exact reviewed plan, mart rows and sources included, so an owner-approved
    # subset can be applied later without rebuilding the marts (scripts/publish_approved.py).
    write_plan(directory / 'plan.json', run_id, digest_of(diff), plan)
    observed_at = datetime.now(timezone.utc)
    decision = evaluate(plan, results, receipt.get('as_of_date'), logs, health, now=observed_at)
    # Exact bytes bind the CSV and adjudication; the enclosing archive hashes all files.
    from scripts.muse_state_store import digest
    write_json(directory / 'rows.json', {'run_id': run_id, 'diff_sha256': digest(diff.read_bytes()),
               'rows': decision['rows'],
               'd1_held': decision.get('d1_held', []),
               'scope_clear': {
                   'counts': scope_result['counts'],
                   'held': scope_result['held'],
                   'pending': scope_result['pending'],
                   'kept': scope_result['kept'],
               }})
    write_json(directory / 'run.json', {'run_id': run_id, 'as_of_date': receipt.get('as_of_date'),
               'diff_sha256': digest(diff.read_bytes()), 'receipt_sha256': digest(receipt_path.read_bytes()),
               'dbt_results_sha256': digest(results_path.read_bytes()),
               'observed_at': observed_at.isoformat(),
               'publish_log': logs, 'health': health, 'run_reasons': decision['run_reasons'],
               'summary': decision['summary'],
               'd1_held': len(decision.get('d1_held', [])),
               'scope_clear': scope_result['counts']})
    return decision['summary']


def main(argv=None):
    import argparse
    import json
    from pathlib import Path
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--private-dir', required=True, type=Path)
    ap.add_argument('--receipt', required=True, type=Path)
    ap.add_argument('--run-results', required=True, type=Path)
    ap.add_argument('--returns-dir', type=Path, default=None)
    args = ap.parse_args(argv)
    summary = dry_run(args.private_dir, args.receipt, args.run_results, returns_dir=args.returns_dir)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
