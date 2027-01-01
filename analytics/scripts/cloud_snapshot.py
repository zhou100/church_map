"""Bounded sanitized PostgreSQL snapshots. CLI defaults to read-only inspection.

Inspection only: never writes either database. Reports are private; stdout is
restricted to counts/status, including failure paths.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile

import psycopg
from psycopg.conninfo import conninfo_to_dict

FIELDS = ('church_id', 'name', 'address', 'city', 'state', 'zip_code',
          'latitude', 'longitude', 'website', 'phone', 'source', 'external_id',
          'denomination', 'has_google_address', 'readiness_status', 'verified_at', 'label_verified_at')
VIEW = 'churchmap_snapshot.churches'
SCOPE = 'all_congregations_v1'
VERSION = 'snapshot_gate_v1'
# GET https://churchmap.yujun.net/api/stats observed 2026-11-04 22:05 UTC:
# churches.total=134377 (generated_at=22:04:18Z; 300s aggregate cache).
# 250k provides ~1.86x headroom, not an independently approved first baseline.
MAX_ROWS = 250_000
# Local 133939-row snapshot measured 2026-11-04: 17655399 canonical bytes
# (26.3% of 64 MiB); keep an independent byte bound for unusually large rows.
MAX_BYTES = 64 * 1024 * 1024


class GateError(ValueError):
    pass


PUBLIC_GATE_CODES = frozenset({
    'arguments',
    'count_drop',
    'dbt_failed',
    'dbt_incomplete',
    'disposable_target_required',
    'empty_snapshot',
    'initial_baseline_required',
    'initial_count_mismatch',
    'invalid_accepted_metadata',
    'invalid_accepted_timestamp',
    'invalid_call_first_enabled',
    'invalid_previous_metadata',
    'invalid_revision',
    'invalid_run_identity',
    'invalid_seed_hashes',
    'invalid_snapshot_row',
    'invalid_state_object',
    'invalid_visit_ready_coverage',
    'not_accepted',
    'oversized_receipt',
    'private_store_required',
    'report_exists',
    'seed_changed',
    'seed_invalid',
    'seed_missing',
    'snapshot_limit',
    'source_url_invalid',
    'source_not_readonly',
    'source_scope_changed',
    'source_shape_changed',
    'stale_snapshot',
    'target_not_empty',
    'unexpected_role',
    'wrong_target',
})


def public_error_code(error):
    code = str(error) if isinstance(error, GateError) else ''
    return code if code in PUBLIC_GATE_CODES else 'job_failed'


_SAFE_TYPES = {'builtins', 'socket', 'ssl', 'json.decoder'}


def public_error_detail(error):
    """Public-safe class of a failure: exception type and SQLSTATE, never text.

    The message, DSN and traceback can carry credentials or private rows; the
    class name of a psycopg/builtin exception and a five-character SQLSTATE
    cannot. Anything else is reported as its error code alone.
    """
    detail = {'error_code': public_error_code(error)}
    cls = type(error)
    module = cls.__module__ or ''
    if (module.split('.')[0] == 'psycopg' or module in _SAFE_TYPES) and cls.__name__.isidentifier():
        detail['exception_type'] = cls.__name__
    sqlstate = getattr(error, 'sqlstate', None)
    if isinstance(sqlstate, str) and re.fullmatch(r'[0-9A-Z]{5}', sqlstate):
        detail['sqlstate'] = sqlstate
    return detail


def check_conninfo(info):
    # Surrounding whitespace is stripped before parsing (source_url, connect).
    # Whitespace or control characters still inside a field (a %0A in the URI,
    # a quoted trailing space) are refused rather than guessed at. A password may
    # legitimately contain a space, so it is only checked for control characters.
    for key, value in info.items():
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value) or (
                key != 'password' and any(ch.isspace() for ch in value)):
            raise GateError('source_url_invalid')
    return info


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False).encode()


def source_url():
    """The reader URL from the environment, without surrounding whitespace.

    A secret pasted with a trailing newline is common (run 48669157445); the
    newline is not part of the URL, so it is stripped here rather than making
    every job fail. Whitespace left inside the URL is still refused by connect.
    """
    return os.environ['PROD_READONLY_DATABASE_URL'].strip()


def connect(url):
    url = url.strip()
    info = check_conninfo(conninfo_to_dict(url))
    # Local synthetic tests only; all remote connections enforce TLS regardless
    # of sslmode embedded in the URL. No credentials appear in identity/report.
    local = info.get('host') in {'127.0.0.1', '::1', 'localhost'}
    return psycopg.connect(url, sslmode='disable' if local else 'require',
                           connect_timeout=10, prepare_threshold=None)


def database_identity(con):
    return hashlib.sha256(encoded({'host': con.info.host, 'port': con.info.port,
                                  'database': con.info.dbname})).hexdigest()


def require_role(con, expected):
    row = con.execute('SELECT current_user, rolsuper, rolbypassrls FROM pg_roles '
                      'WHERE rolname=current_user').fetchone()
    if row != (expected, False, False):
        raise GateError('unexpected_role')


@dataclass(frozen=True)
class Snapshot:
    rows: tuple
    identity: str
    taken_at: datetime
    sha256: str
    bytes: int
    scope: str = SCOPE
    database: str = ''
    # False while the production view still has the pre-migration 15-column
    # shape (no verified_at/label_verified_at). The snapshot is accepted, but
    # the build must not propose or publish any readiness change from it.
    readiness_dates_available: bool = True


def capture(url):
    rows, size, hasher, seen = [], 0, hashlib.sha256(), set()
    with connect(url) as con:
        con.read_only = True
        con.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        con.execute("SET LOCAL statement_timeout='30s'")
        require_role(con, 'churchmap_snapshot_reader')
        if con.execute('SHOW transaction_read_only').fetchone()[0] != 'on':
            raise GateError('source_not_readonly')
        taken_at = con.execute('SELECT transaction_timestamp()').fetchone()[0]
        database_id = database_identity(con)
        identity = hashlib.sha256(encoded({'database': database_id,
                                          'view': VIEW, 'scope': SCOPE})).hexdigest()
        # Inspect the view's complete shape so an accidental raw column addition
        # is rejected even though the SELECT below never requests it.
        names = con.execute('SELECT attname FROM pg_attribute WHERE attrelid=%s::regclass '
                            'AND attnum>0 AND NOT attisdropped ORDER BY attnum', (VIEW,)).fetchall()
        present = tuple(n[0] for n in names)
        if present == FIELDS:
            dates_available = True
            query_fields = FIELDS
        elif present == FIELDS[:len(FIELDS) - 2]:
            # Transition window between merging and the Render migration: the
            # old view has the 15 published columns but neither date column.
            dates_available = False
            query_fields = present
        else:
            raise GateError('source_shape_changed')
        google_address_index = query_fields.index('has_google_address')
        readiness_index = query_fields.index('readiness_status')
        verified_index = FIELDS.index('verified_at')
        label_verified_index = FIELDS.index('label_verified_at')
        with con.cursor(name='sanitized_snapshot') as cur:
            cur.execute('SELECT ' + ','.join(query_fields) + ' FROM ' + VIEW + ' ORDER BY church_id')
            while batch := cur.fetchmany(1000):
                for row in batch:
                    if (type(row[0]) is not int or row[0] in seen
                            or type(row[google_address_index]) is not bool
                            or row[readiness_index] not in (None, 'visit_ready', 'call_first')
                            or (dates_available and (
                                (row[verified_index] is not None and type(row[verified_index]) is not str)
                                or (row[label_verified_index] is not None and type(row[label_verified_index]) is not str)))):
                        raise GateError('invalid_snapshot_row')
                    if not dates_available:
                        row = tuple(row) + (None, None)
                    data = encoded(row) + b'\n'
                    size += len(data)
                    if len(rows) >= MAX_ROWS or size > MAX_BYTES:
                        raise GateError('snapshot_limit')
                    seen.add(row[0]); rows.append(tuple(row)); hasher.update(data)
    if not rows:
        raise GateError('empty_snapshot')
    return Snapshot(tuple(rows), identity, taken_at, hasher.hexdigest(), size,
                    database=database_id, readiness_dates_available=dates_available)


def validate_count(snapshot, previous, baseline=None):
    count = len(snapshot.rows)
    if not count:
        raise GateError('empty_snapshot')
    if previous:
        identity, scope, old_count, taken_at = previous
        if identity != snapshot.identity or scope != snapshot.scope:
            raise GateError('source_scope_changed')
        if type(old_count) is not int or old_count <= 0 or taken_at is None:
            raise GateError('invalid_previous_metadata')
        if snapshot.taken_at <= taken_at:
            raise GateError('stale_snapshot')
        if count * 100 < old_count * 80:
            raise GateError('count_drop')
    else:
        if not baseline or baseline.get('identity') != snapshot.identity or baseline.get('scope') != snapshot.scope:
            raise GateError('initial_baseline_required')
        if type(baseline.get('expected_rows')) is not int or baseline['expected_rows'] != count:
            raise GateError('initial_count_mismatch')


def metadata(snapshot):
    return {'identity': snapshot.identity, 'scope': snapshot.scope,
            'database_identity': snapshot.database, 'gate_version': VERSION,
            'expected_rows': len(snapshot.rows), 'sha256': snapshot.sha256,
            'taken_at': snapshot.taken_at.isoformat(), 'bytes': snapshot.bytes}


def write_report(path, result):
    # Publish only complete JSON, never overwrite existing evidence. A failed
    # capture creates no file; failed filesystem operations clean up staging.
    fd, staging = tempfile.mkstemp(prefix='.snapshot-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as report:
            json.dump(result, report)
        os.link(staging, path)
    finally:
        os.unlink(staging)


def load_json(path):
    return json.loads(path.read_text()) if path else None


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise GateError('arguments')


def main(argv=None):
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, 'w') as sink, redirect_stdout(sink), redirect_stderr(sink):
            p = SafeParser(description=__doc__)
            p.add_argument('--report', type=Path, required=True)
            args = p.parse_args(argv)
            if args.report.exists() or args.report.is_symlink():
                raise GateError('report_exists')
            snapshot = capture(source_url())
            write_report(args.report, {**metadata(snapshot), 'accepted': False})
        print(json.dumps({'step': 'cloud_snapshot', 'status': 'ok',
                          'rows': len(snapshot.rows)}))
        return 0
    except Exception as error:
        print(json.dumps({'step': 'cloud_snapshot', 'status': 'failed',
                          **public_error_detail(error)}))
        return 1
    finally:
        logging.disable(previous_logging)


if __name__ == '__main__':
    sys.exit(main())
