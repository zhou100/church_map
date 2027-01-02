"""Pure gates + real SQL behavior on an explicitly identified loopback test DB."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from analytics.scripts import cloud_snapshot as s
from analytics.scripts import cloud_dbt as d
from analytics.scripts import snapshot_state as state
from botocore.exceptions import ClientError
import hashlib
from io import BytesIO
import uuid


def snap(n=10):
    return s.Snapshot(tuple((i, 'fixture', *([None] * 11), False, None, None, None) for i in range(n)),
                      'source-fixture', datetime.now(timezone.utc), 'a' * 64, n * 100)


def test_capture_accepts_old_view_without_the_two_date_columns(monkeypatch):
    """N1 transition: 15-column view is accepted with dates unavailable."""
    old_fields = s.FIELDS[:-2]
    row = tuple([1, 'synthetic', '1 Main St', 'City', 'CA', '90001', 37.0, -122.0,
                 None, None, 'osm', 'ext-1', None, False, 'visit_ready'])
    class Result:
        def __init__(self, rows=None, row=None):
            self._rows, self._row = rows or [], row
        def fetchall(self):
            return self._rows
        def fetchone(self):
            return self._row
    class Cursor:
        def __init__(self):
            self.done = False
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def execute(self, sql, params=None):
            return self
        def fetchmany(self, n):
            if self.done:
                return []
            self.done = True
            return [row]
    class Con:
        info = type('Info', (), {'host': '127.0.0.1', 'port': 5432, 'dbname': 'fixture'})()
        read_only = False
        isolation_level = None
        def __init__(self):
            self.cur = Cursor()
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def cursor(self, name=None):
            return self.cur
        def execute(self, sql, params=None):
            if 'transaction_read_only' in sql:
                return Result(row=('on',))
            if 'SELECT current_user' in sql:
                return Result(row=('churchmap_snapshot_reader', False, False))
            if 'transaction_timestamp' in sql:
                return Result(row=(datetime.now(timezone.utc),))
            if 'pg_attribute' in sql:
                return Result(rows=[(n,) for n in old_fields])
            return Result(row=(None,))
    monkeypatch.setattr(s, 'connect', lambda url: Con())
    captured = s.capture('fixture')
    assert captured.readiness_dates_available is False
    assert len(captured.rows) == 1
    assert captured.rows[0][-3:] == ('visit_ready', None, None)
    assert len(captured.rows[0]) == len(s.FIELDS)


def baseline(x):
    return {'identity': x.identity, 'scope': x.scope, 'expected_rows': len(x.rows)}


def previous(x, count=10):
    return (x.identity, x.scope, count, x.taken_at - timedelta(seconds=1))


def test_count_boundary_and_growth():
    x = snap(8)
    s.validate_count(x, previous(x))  # exactly 20% drop accepted
    s.validate_count(snap(15), previous(x))
    with pytest.raises(s.GateError, match='count_drop'):
        s.validate_count(snap(7), previous(x))


@pytest.mark.parametrize('change,error', [({'identity': 'other'}, 'source_scope'),
                                         ({'scope': 'CA'}, 'source_scope'),
                                         ({'taken_at': datetime(2000,1,1,tzinfo=timezone.utc)}, 'stale')])
def test_identity_scope_and_delayed_result(change, error):
    x = snap()
    with pytest.raises(s.GateError, match=error):
        s.validate_count(replace(x, **change), previous(x))


def test_first_load_needs_independent_exact_baseline():
    x = snap()
    for b in (None, {}, {**baseline(x), 'expected_rows': 9}):
        with pytest.raises(s.GateError):
            s.validate_count(x, None, b)
    s.validate_count(x, None, baseline(x))
    with pytest.raises(s.GateError, match='empty'):
        s.validate_count(snap(0), None, baseline(snap(0)))


def test_job_target_and_secret_isolation(monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'production-secret')
    monkeypatch.setenv('R2_SECRET_ACCESS_KEY', 'private')
    monkeypatch.setenv('PGHOSTADDR', '203.0.113.1')
    env = d.job_env('postgresql://job:fixture@127.0.0.1:5432/churchmap_run_abcdef12')
    assert env['ANALYTICS_JOB_PGUSER'] == 'job'
    assert not {'DATABASE_URL','R2_SECRET_ACCESS_KEY','PGHOSTADDR'} & env.keys()
    for url in ['postgresql://postgres:fixture@db.example/postgres',
                'postgresql://job@localhost/churchmap_analytics',
                'postgresql://job@localhost/churchmap_run_abcdef12?hostaddr=203.0.113.1']:
        with pytest.raises(s.GateError):
            d.job_connection(url)
    profile = Path('analytics/dbt/profiles.yml').read_text().split('    job:',1)[1]
    assert 'threads: 1' in profile and 'sslmode: disable' in profile


def test_failure_output_never_echoes_client_or_credential(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv('PROD_READONLY_DATABASE_URL', 'private')
    def fail(url):
        print('PRIVATE PHONE AND NOTES')
        raise RuntimeError('PRIVATE PASSWORD AND URL')
    monkeypatch.setattr(s, 'capture', fail)
    assert s.main(['--report', str(tmp_path/'private.json')]) == 1
    out = capsys.readouterr()
    assert out.err == '' and json.loads(out.out) == {'step':'cloud_snapshot','status':'failed','error_code':'job_failed','exception_type':'RuntimeError'}
    assert 'PRIVATE' not in out.out
    assert not (tmp_path/'private.json').exists()
    monkeypatch.setattr(s, 'capture', lambda _: snap())
    assert s.main(['--report', str(tmp_path/'private.json')]) == 0


def test_inspection_does_not_connect_target(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv('PROD_READONLY_DATABASE_URL', 'private')
    monkeypatch.setattr(s, 'capture', lambda _: snap())
    monkeypatch.setattr(s, 'connect', lambda _: pytest.fail('target connection in inspect'))
    report = tmp_path/'report.json'
    assert s.main(['--report', str(report)]) == 0
    assert json.loads(report.read_text())['accepted'] is False
    assert report.stat().st_mode & 0o777 == 0o600
    assert 'fixture' not in capsys.readouterr().out
    assert s.main(['--report', str(report)]) == 1  # never overwrite


@pytest.fixture(scope='module')
def db():
    url = os.environ.get('DATABASE_URL')
    if not url:
        pytest.skip('isolated Postgres DATABASE_URL required')
    info = conninfo_to_dict(url)
    if info.get('host') not in {'127.0.0.1','localhost','::1'} or not info.get('dbname','').endswith('_test') and info.get('dbname') != 'churchmap_test':
        pytest.fail('refusing non-loopback/non-test database')
    admin = psycopg.connect(url, autocommit=True)
    assert admin.execute('SELECT current_database()').fetchone()[0] == info['dbname']
    roles = ('churchmap_snapshot_reader',)
    for role in roles:
        assert not admin.execute('SELECT 1 FROM pg_roles WHERE rolname=%s',(role,)).fetchone(), 'test role collision'
        admin.execute(psycopg.sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'fixture-only' NOSUPERUSER NOBYPASSRLS").format(psycopg.sql.Identifier(role)))
    admin.execute('CREATE SCHEMA churchmap_snapshot')
    admin.execute('CREATE TABLE churchmap_snapshot.fixture (' + ','.join(
        ["church_id bigint", *[f'{n} text' for n in s.FIELDS[1:6]],
         'latitude double precision','longitude double precision',
         *[f'{n} text' for n in s.FIELDS[8:-4]],'has_google_address boolean',
         *[f'{n} text' for n in s.FIELDS[-3:]]]) + ')')
    admin.execute('CREATE VIEW churchmap_snapshot.churches AS SELECT * FROM churchmap_snapshot.fixture')
    admin.execute('GRANT USAGE ON SCHEMA churchmap_snapshot TO churchmap_snapshot_reader')
    admin.execute('GRANT SELECT ON churchmap_snapshot.churches TO churchmap_snapshot_reader')
    urls = {r: make_conninfo(url, user=r, password='fixture-only') for r in roles}
    yield admin, urls
    # Only synthetic schemas/roles this module created, in a verified test DB.
    admin.execute('DROP SCHEMA churchmap_snapshot CASCADE')
    for role in roles:
        admin.execute(psycopg.sql.SQL('DROP ROLE {}').format(psycopg.sql.Identifier(role)))
    admin.close()


@pytest.fixture
def fresh(db):
    admin, urls = db
    admin.execute('TRUNCATE churchmap_snapshot.fixture')
    admin.execute("INSERT INTO churchmap_snapshot.fixture(church_id,name,has_google_address) SELECT n,'synthetic',false FROM generate_series(1,10) n")
    return admin, urls


@pytest.fixture
def disposable(db):
    admin, _ = db
    name = 'churchmap_run_' + uuid.uuid4().hex
    admin.execute(psycopg.sql.SQL('CREATE DATABASE {}').format(psycopg.sql.Identifier(name)))
    url = make_conninfo(os.environ['DATABASE_URL'], dbname=name)
    yield url
    admin.execute(psycopg.sql.SQL('DROP DATABASE {} WITH (FORCE)').format(psycopg.sql.Identifier(name)))


def test_real_capture_and_disposable_install(fresh, disposable):
    admin, urls = fresh
    x = s.capture(urls['churchmap_snapshot_reader'])
    google_address_index = s.FIELDS.index('has_google_address')
    assert len(x.rows) == 10 and all(r[google_address_index] is False for r in x.rows)
    assert s.FIELDS[-3:] == ('readiness_status', 'verified_at', 'label_verified_at')
    assert all(r[-3:] == (None, None, None) for r in x.rows)
    d.install(disposable, x)
    with s.connect(disposable) as con:
        assert con.execute('SELECT count(*) FROM raw.churches').fetchone() == (10,)
        assert con.execute('SELECT snapshot_source, readiness_source_available FROM raw.snapshot_meta').fetchone() == (s.VIEW, True)
        con.execute('CREATE VIEW raw.consumer AS SELECT count(*) n FROM raw.churches')
    with pytest.raises(s.GateError, match='target_not_empty'):
        d.install(disposable, x)
    with s.connect(disposable) as con:
        assert con.execute('SELECT n FROM raw.consumer').fetchone() == (10,)


def test_real_copy_failure_rolls_back_all_new_objects(fresh, disposable):
    _, urls = fresh
    x = s.capture(urls['churchmap_snapshot_reader'])
    with pytest.raises(psycopg.errors.UniqueViolation):
        d.install(disposable, replace(x, rows=x.rows+(x.rows[0],)))
    with s.connect(disposable) as con:
        assert con.execute("SELECT count(*) FROM pg_namespace WHERE nspname='raw'").fetchone() == (0,)


def test_real_empty_and_shape_refused(fresh):
    admin, urls = fresh
    admin.execute('TRUNCATE churchmap_snapshot.fixture')
    with pytest.raises(s.GateError, match='empty'):
        s.capture(urls['churchmap_snapshot_reader'])
    admin.execute("CREATE OR REPLACE VIEW churchmap_snapshot.churches AS SELECT *, 'private'::text AS google_address FROM churchmap_snapshot.fixture")
    try:
        with pytest.raises(s.GateError, match='shape'):
            s.capture(urls['churchmap_snapshot_reader'])
    finally:
        admin.execute('DROP VIEW churchmap_snapshot.churches; CREATE VIEW churchmap_snapshot.churches AS SELECT * FROM churchmap_snapshot.fixture; GRANT SELECT ON churchmap_snapshot.churches TO churchmap_snapshot_reader')


def test_snapshot_repeatable_read_under_concurrent_source_change(fresh, monkeypatch):
    admin, urls = fresh
    admin.execute('TRUNCATE churchmap_snapshot.fixture')
    admin.execute("INSERT INTO churchmap_snapshot.fixture(church_id,name,has_google_address) SELECT n,'before',false FROM generate_series(1,1001) n")
    original = s.connect
    changed = []
    class Cursor:
        def __init__(self, cur): self.cur = cur
        def __enter__(self): self.cur.__enter__(); return self
        def __exit__(self, *args): return self.cur.__exit__(*args)
        def execute(self, *args): return self.cur.execute(*args)
        def fetchmany(self, n):
            batch = self.cur.fetchmany(n)
            if batch and not changed:
                admin.execute("UPDATE churchmap_snapshot.fixture SET name='after' WHERE church_id=1001")
                changed.append(True)
            return batch
    class Connection:
        def __init__(self,c): object.__setattr__(self,'c',c)
        def __getattr__(self,k): return getattr(self.c,k)
        def __setattr__(self,k,v): setattr(self.c,k,v)
        def __enter__(self): self.c.__enter__(); return self
        def __exit__(self,*args): return self.c.__exit__(*args)
        def cursor(self,**kw): return Cursor(self.c.cursor(**kw))
    monkeypatch.setattr(s,'connect',lambda url: Connection(original(url)))
    x=s.capture(urls['churchmap_snapshot_reader'])
    assert len(x.rows)==1001 and x.rows[-1][1]=='before'
    assert admin.execute('SELECT name FROM churchmap_snapshot.fixture WHERE church_id=1001').fetchone()==('after',)


class FakeS3:
    """ETag/CAS semantics, with independent clients sharing one object store."""
    def __init__(self): self.objects = {}
    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
        data = self.objects[Key]
        return {'Body': BytesIO(data), 'ETag': hashlib.sha256(data).hexdigest()}
    def put_object(self, Bucket, Key, Body, **kwargs):
        old = self.objects.get(Key)
        if (kwargs.get('IfNoneMatch') == '*' and old is not None or
                'IfMatch' in kwargs and (old is None or hashlib.sha256(old).hexdigest() != kwargs['IfMatch'])):
            raise ClientError({'Error': {'Code': 'PreconditionFailed'}}, 'PutObject')
        self.objects[Key] = Body


def accepted(store, x, etag=None):
    return store.accept(x, etag, uuid.uuid4().hex, 'a'*40, '2026-11-04', {'fixture.csv':'b'*64})


def test_r2_first_baseline_and_concurrent_cas():
    client = FakeS3(); store = state.AcceptanceStore(client, 'private')
    assert store.read() == (None, None)
    x = snap()
    accepted(store, x)
    before, etag = store.read()
    with pytest.raises(ClientError): accepted(store, x)  # racing first writers
    newer = replace(x, taken_at=x.taken_at+timedelta(seconds=1))
    accepted(store, newer, etag)
    with pytest.raises(ClientError): accepted(store, x, etag)  # stale ETag
    assert store.read()[0]['taken_at'] == newer.taken_at.isoformat()
    with pytest.raises(s.GateError, match='stale'):
        s.validate_count(x, state.previous_record(store.read()[0]))


@pytest.mark.parametrize('code', ['AccessDenied', 'InternalError', 'NoSuchBucket'])
def test_r2_error_is_not_missing_baseline(code):
    class Broken:
        def get_object(self, **kwargs): raise ClientError({'Error':{'Code':code}}, 'GetObject')
    with pytest.raises(ClientError): state.AcceptanceStore(Broken(),'private').read()


def test_r2_invalid_metadata_and_oversize():
    client=FakeS3();store=state.AcceptanceStore(client,'private')
    accepted(store,snap())
    good=client.objects[state.KEY]
    for change in [{'gate_version':'unknown'}, {'expected_rows':0}, {'dbt_status':'failed'},
                   {'taken_at':'2026-11-04T00:00:00'}]:
        client.objects[state.KEY]=s.encoded({**json.loads(good), **change})
        with pytest.raises(s.GateError):store.read()
    client.objects[state.KEY]=b' '* (state.LIMIT+1)
    with pytest.raises(s.GateError):store.read()


@pytest.mark.parametrize('failure', ['install', 'build', 'conflict', None])
def test_job_only_accepts_after_build(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(d,'seed_hashes',lambda:{'fixture.csv':'b'*64})
    client=FakeS3();store=state.AcceptanceStore(client,'private')
    x=snap();accepted(store,replace(x,taken_at=x.taken_at-timedelta(seconds=1)))
    before=client.objects[state.KEY]
    monkeypatch.setattr(s,'capture',lambda _:x)
    order=[]
    def install(*args):
        order.append('install')
        if failure=='install':raise ValueError('private copy error')
    def build(*args):
        order.append('build')
        if failure=='build':raise ValueError('private dbt error')
        if failure=='conflict':
            _,etag=store.read()
            accepted(store,replace(x,taken_at=x.taken_at+timedelta(seconds=1)),etag)
    monkeypatch.setattr(d,'install',install);monkeypatch.setattr(d,'run_build',build)
    call=lambda:d.run_job('postgresql://job@localhost/churchmap_run_abcdef12','private',store,tmp_path,None,'a'*40)
    if failure:
        with pytest.raises(Exception):call()
        assert not (tmp_path/'accepted.json').exists()
        if failure != 'conflict':assert client.objects[state.KEY]==before
    else:
        assert call()==10 and order==['install','build']
        assert json.loads((tmp_path/'accepted.json').read_text())==store.read()[0]


@pytest.mark.parametrize('count', [0,7])
def test_bad_snapshot_never_installs_or_accepts(monkeypatch,tmp_path,count):
    monkeypatch.setattr(d,'seed_hashes',lambda:{'fixture.csv':'b'*64})
    store=state.AcceptanceStore(FakeS3(),'private');x=snap();accepted(store,x)
    before=store.read()[0]
    monkeypatch.setattr(s,'capture',lambda _:replace(snap(count),taken_at=x.taken_at+timedelta(seconds=1)))
    monkeypatch.setattr(d,'install',lambda *a:pytest.fail('must reject before mutation'))
    with pytest.raises(s.GateError):
        d.run_job('postgresql://job@localhost/churchmap_run_abcdef12','private',store,tmp_path,None,'a'*40)
    assert store.read()[0]==before


@pytest.mark.parametrize('returncode,status', [(0,'pass'),(1,'error'),(0,'skipped')])
def test_dbt_options_and_private_logs(monkeypatch,tmp_path,returncode,status):
    from types import SimpleNamespace
    def run(cmd,**kwargs):
        assert cmd[1:4]==['-m','dbt.cli.main','build']
        assert cmd[cmd.index('--target')+1]=='job'
        assert json.loads(cmd[cmd.index('--vars')+1])=={'as_of_date':'2026-11-04',
                                                        'visit_ready_coverage':'national',
                                                        'enable_call_first':False}
        assert kwargs['timeout']==900
        assert 'R2_SECRET_ACCESS_KEY' not in kwargs['env']
        kwargs['stdout'].write('PRIVATE DBT DETAILS')
        target=Path(cmd[cmd.index('--target-path')+1]);target.mkdir()
        (target/'run_results.json').write_text(json.dumps({'results':[{'status':status}]}))
        return SimpleNamespace(returncode=returncode)
    monkeypatch.setattr(d.subprocess,'run',run)
    call=lambda:d.run_build('postgresql://job@localhost/churchmap_run_abcdef12',tmp_path,'2026-11-04')
    if returncode or status=='skipped':
        with pytest.raises(s.GateError):call()
    else:call()
    assert (tmp_path/'build.log').stat().st_mode & 0o777==0o600


def test_coverage_switch_is_named_and_reaches_dbt(monkeypatch,tmp_path):
    from types import SimpleNamespace
    monkeypatch.setenv('VISIT_READY_COVERAGE','global')
    with pytest.raises(s.GateError,match='invalid_visit_ready_coverage'):
        d.run_build('postgresql://job@localhost/churchmap_run_abcdef12',tmp_path,'2026-11-04')
    monkeypatch.setenv('VISIT_READY_COVERAGE','california_only')
    seen={}
    def run(cmd,**kwargs):
        seen.update(json.loads(cmd[cmd.index('--vars')+1]))
        target=Path(cmd[cmd.index('--target-path')+1]);target.mkdir()
        (target/'run_results.json').write_text(json.dumps({'results':[{'status':'success'}]}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(d.subprocess,'run',run)
    d.run_build('postgresql://job@localhost/churchmap_run_abcdef12',tmp_path,'2026-11-04')
    assert seen=={'as_of_date':'2026-11-04','visit_ready_coverage':'california_only','enable_call_first':False}


def test_call_first_switch_is_off_by_default_and_reaches_dbt(monkeypatch,tmp_path):
    from types import SimpleNamespace
    monkeypatch.setenv('CALL_FIRST_ENABLED','maybe')
    with pytest.raises(s.GateError,match='invalid_call_first_enabled'):
        d.run_build('postgresql://job@localhost/churchmap_run_abcdef12',tmp_path,'2026-11-04')
    monkeypatch.setenv('CALL_FIRST_ENABLED','true')
    seen={}
    def run(cmd,**kwargs):
        seen.update(json.loads(cmd[cmd.index('--vars')+1]))
        target=Path(cmd[cmd.index('--target-path')+1]);target.mkdir()
        (target/'run_results.json').write_text(json.dumps({'results':[{'status':'success'}]}))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(d.subprocess,'run',run)
    d.run_build('postgresql://job@localhost/churchmap_run_abcdef12',tmp_path,'2026-11-04')
    assert seen=={'as_of_date':'2026-11-04','visit_ready_coverage':'national','enable_call_first':True}


@pytest.mark.parametrize('failure', [False,True])
def test_job_cli_public_output(monkeypatch,tmp_path,capsys,failure):
    class R2:
        bucket='private'
        def _ensure(self):return FakeS3()
    monkeypatch.setattr(d,'R2Client',R2)
    for key in ['ANALYTICS_DATABASE_URL','PROD_READONLY_DATABASE_URL']:monkeypatch.setenv(key,'private')
    monkeypatch.setenv('R2_PRIVATE_CONFIRMED','true')
    def run(*args):
        print('PRIVATE NOTES')
        if failure:raise RuntimeError('PRIVATE PASSWORD')
        return 10
    monkeypatch.setattr(d,'run_job',run)
    directory=tmp_path/'job'
    assert d.main(['--run','--private-dir',str(directory),'--revision','a'*40])==int(failure)
    out=capsys.readouterr()
    assert out.err=='' and 'PRIVATE' not in out.out
    assert json.loads(out.out)['status']==('failed' if failure else 'ok')
    assert directory.stat().st_mode & 0o777==0o700


@pytest.mark.parametrize('limit,value', [('MAX_ROWS',9),('MAX_BYTES',1)])
def test_capture_resource_bounds(fresh,monkeypatch,limit,value):
    _,urls=fresh
    monkeypatch.setattr(s,limit,value)
    with pytest.raises(s.GateError,match='snapshot_limit'):
        s.capture(urls['churchmap_snapshot_reader'])


def test_r2_sdk_supports_both_conditional_writes():
    import boto3
    from botocore.stub import Stubber, ANY
    client=boto3.client('s3',region_name='auto',endpoint_url='https://r2.invalid',
                        aws_access_key_id='fixture',aws_secret_access_key='fixture')
    store=state.AcceptanceStore(client,'private')
    with Stubber(client) as stub:
        for etag in (None,'previous-etag'):
            run=uuid.uuid4().hex
            stub.add_response('put_object',{}, {'Bucket':'private',
                'Key':f'{state.PREFIX}/runs/{run}.json','Body':ANY,
                'ContentType':'application/octet-stream','IfNoneMatch':'*'})
            stub.add_response('put_object',{}, {'Bucket':'private','Key':state.KEY,
                'Body':ANY,'ContentType':'application/json',
                **({'IfMatch':etag} if etag else {'IfNoneMatch':'*'})})
            store.accept(snap(),etag,run,'a'*40,'2026-11-04', {'fixture.csv':'b'*64})
        stub.assert_no_pending_responses()


def test_null_remote_state_cannot_reinitialize():
    client=FakeS3();client.objects[state.KEY]=b'null'
    with pytest.raises(s.GateError):state.AcceptanceStore(client,'private').read()


@pytest.fixture
def seeds(tmp_path,monkeypatch):
    directory=tmp_path/'seeds';directory.mkdir()
    for name in d.PRIVATE_SEEDS | {'tracked.csv'}:
        (directory/name).write_bytes(b'column\nprivate row\n')
    monkeypatch.setattr(d,'PROJECT',tmp_path)
    return directory


def test_seed_inventory_hashes_every_csv(seeds):
    expected=hashlib.sha256(b'column\nprivate row\n').hexdigest()
    assert d.seed_hashes()=={p.name:expected for p in seeds.glob('*.csv')}
    (seeds/'tracked.csv').write_bytes(b'changed\n')
    assert d.seed_hashes()['tracked.csv']!=expected


@pytest.mark.parametrize('name', sorted(d.PRIVATE_SEEDS))
def test_missing_private_seed_fails_before_source_or_dbt(seeds,monkeypatch,name,capsys,tmp_path):
    (seeds/name).unlink()
    monkeypatch.setattr(s,'capture',lambda _:pytest.fail('source must not run'))
    monkeypatch.setattr(d,'run_build',lambda *args:pytest.fail('dbt must not run'))
    class R2:
        bucket='private'
        def _ensure(self):return FakeS3()
    monkeypatch.setattr(d,'R2Client',R2)
    monkeypatch.setenv('R2_PRIVATE_CONFIRMED','true')
    monkeypatch.setenv('ANALYTICS_DATABASE_URL','postgresql://job@localhost/churchmap_run_abcdef12')
    monkeypatch.setenv('PROD_READONLY_DATABASE_URL','PRIVATE URL')
    assert d.main(['--run','--private-dir',str(tmp_path/'logs'),'--revision','a'*40])==1
    out=capsys.readouterr()
    assert json.loads(out.out)=={'step':'cloud_dbt','status':'failed','stage':'seeds',
                                 'error_code':'seed_missing'}
    assert out.err=='' and name not in out.out


def test_seed_change_during_build_blocks_acceptance(seeds,monkeypatch,tmp_path):
    store=state.AcceptanceStore(FakeS3(),'private');x=snap()
    monkeypatch.setattr(s,'capture',lambda _:x)
    monkeypatch.setattr(d,'install',lambda *args:None)
    monkeypatch.setattr(d,'run_build',lambda *args:(seeds/'tracked.csv').write_text('changed'))
    with pytest.raises(s.GateError,match='seed_changed'):
        d.run_job('postgresql://job@localhost/churchmap_run_abcdef12','private',store,tmp_path,baseline(x),'a'*40)
    assert store.read()==(None,None)


def test_receipts_bind_exact_seed_hashes():
    store=state.AcceptanceStore(FakeS3(),'private')
    hashes={'tracked.csv':'a'*64, 'private.csv':'b'*64}
    run=uuid.uuid4().hex
    store.accept(snap(),None,run,'a'*40,'2026-11-04',hashes)
    immutable=json.loads(store.client.objects[f'{state.PREFIX}/runs/{run}.json'])
    assert immutable==store.read()[0]
    assert immutable['seed_sha256']==hashes


@pytest.mark.parametrize('rows,passes', [(135_000,True),(250_001,False)])
def test_realistic_capture_scale_and_upper_bound(fresh,rows,passes):
    admin,urls=fresh
    admin.execute('TRUNCATE churchmap_snapshot.fixture')
    admin.execute("INSERT INTO churchmap_snapshot.fixture(church_id,name,has_google_address) SELECT n,'synthetic',false FROM generate_series(1,%s) n",(rows,))
    if passes:
        captured=s.capture(urls['churchmap_snapshot_reader'])
        assert len(captured.rows)==135_000 and captured.bytes<s.MAX_BYTES
    else:
        with pytest.raises(s.GateError,match='snapshot_limit'):
            s.capture(urls['churchmap_snapshot_reader'])


@pytest.mark.parametrize('code', sorted(s.PUBLIC_GATE_CODES))
def test_only_allowlisted_gate_codes_are_public(code):
    assert s.public_error_code(s.GateError(code))==code
    assert s.public_error_code(RuntimeError(code))=='job_failed'


def test_all_gate_error_literals_are_registered():
    import ast
    for name in ('cloud_snapshot.py','cloud_dbt.py','snapshot_state.py'):
        tree=ast.parse(Path('analytics/scripts',name).read_text())
        for call in ast.walk(tree):
            if isinstance(call,ast.Call) and (getattr(call.func,'id',None)=='GateError' or getattr(call.func,'attr',None)=='GateError'):
                assert len(call.args)==1 and isinstance(call.args[0],ast.Constant)
                assert call.args[0].value in s.PUBLIC_GATE_CODES


@pytest.mark.parametrize('kind', ['gate','unknown_gate','login','cas'])
def test_private_failure_diagnostics_and_public_redaction(monkeypatch,tmp_path,capsys,kind):
    class R2:
        bucket='private'
        def _ensure(self):return FakeS3()
    monkeypatch.setattr(d,'R2Client',R2)
    monkeypatch.setenv('R2_PRIVATE_CONFIRMED','true')
    for key in ('ANALYTICS_DATABASE_URL','PROD_READONLY_DATABASE_URL'):monkeypatch.setenv(key,'private')
    errors={'gate':s.GateError('count_drop'), 'unknown_gate':s.GateError('PRIVATE PHONE PASSWORD'),
            'login':psycopg.OperationalError('PRIVATE LOGIN PASSWORD'),
            'cas':ClientError({'Error':{'Code':'PreconditionFailed','Message':'PRIVATE R2 DETAIL'}},'PutObject')}
    def fail(*args):raise errors[kind]
    monkeypatch.setattr(d,'run_job',fail)
    directory=tmp_path/'private'
    assert d.main(['--run','--private-dir',str(directory),'--revision','a'*40])==1
    out=capsys.readouterr();public=json.loads(out.out)
    assert out.err=='' and 'PRIVATE' not in out.out
    assert public['error_code']==('count_drop' if kind=='gate' else 'job_failed')
    assert public['stage']=='job'
    path=directory/'failure.json'
    assert path.stat().st_mode & 0o777==0o600
    diagnostic=json.loads(path.read_text())
    assert diagnostic['exception_type']==type(errors[kind]).__name__
    assert diagnostic['stage']=='job'
    assert str(errors[kind]) in diagnostic['traceback']


def test_dispatch_baseline_never_overrides_accepted_state(seeds,monkeypatch,tmp_path):
    """A workflow_dispatch baseline_rows is only for the first run (#124).

    Once accepted.json exists, a baseline that exactly matches a dropped count
    must not get past the count_drop gate or replace the accepted pointer.
    """
    store=state.AcceptanceStore(FakeS3(),'private');x=snap(10)
    accepted(store,x)
    before=store.client.objects[state.KEY]
    dropped=replace(snap(7),identity=x.identity,taken_at=x.taken_at+timedelta(seconds=1))
    monkeypatch.setattr(s,'capture',lambda _:dropped)
    monkeypatch.setattr(d,'install',lambda *args:pytest.fail('install must not run'))
    monkeypatch.setattr(d,'run_build',lambda *args:pytest.fail('dbt must not run'))
    with pytest.raises(s.GateError,match='count_drop'):
        d.run_job('postgresql://job@localhost/churchmap_run_abcdef12','private',store,
                  tmp_path,baseline(dropped),'a'*40)
    assert store.client.objects[state.KEY]==before
    # A baseline for a different source identity cannot reset the scope check either.
    other=replace(dropped,identity='other-source')
    monkeypatch.setattr(s,'capture',lambda _:other)
    with pytest.raises(s.GateError,match='source_scope_changed'):
        d.run_job('postgresql://job@localhost/churchmap_run_abcdef12','private',store,
                  tmp_path,baseline(other),'a'*40)
    assert store.client.objects[state.KEY]==before


# --- reader DSN hygiene and public-safe failure detail (run 48669157445) ------

@pytest.mark.parametrize('url', [
    'postgresql://reader.ref:pw@pooler.example.com:5432/postgres%0A',
    'postgresql://reader.ref:pw@pooler.example.com:5432/post%20gres\n',
    'postgresql://reader.ref:pw@pooler.example.com:5432/postgres%09',
    'host=pooler.example.com dbname=\'postgres \' user=reader',
])
def test_whitespace_or_control_characters_inside_the_reader_url_fail_before_connecting(url, monkeypatch):
    monkeypatch.setattr(s.psycopg, 'connect', lambda *a, **k: pytest.fail('must not connect'))
    with pytest.raises(s.GateError, match='source_url_invalid'):
        s.connect(url)


@pytest.mark.parametrize('raw', [
    'postgresql://reader.ref:pw@pooler.example.com:5432/postgres\n',
    'postgresql://reader.ref:pw@pooler.example.com:5432/postgres\r\n',
    '  postgresql://reader.ref:pw@pooler.example.com:5432/postgres \t',
])
def test_surrounding_whitespace_is_stripped_before_parsing(raw, monkeypatch):
    seen = {}
    monkeypatch.setattr(s.psycopg, 'connect', lambda url, **k: seen.update(url=url, **k) or 'con')
    assert s.connect(raw) == 'con'
    assert seen['url'] == 'postgresql://reader.ref:pw@pooler.example.com:5432/postgres'
    assert seen['sslmode'] == 'require'
    monkeypatch.setenv('PROD_READONLY_DATABASE_URL', raw)
    assert s.source_url() == seen['url']


def test_both_jobs_read_the_stripped_reader_url(monkeypatch, tmp_path):
    monkeypatch.setenv('PROD_READONLY_DATABASE_URL',
                       'postgresql://reader.ref:pw@pooler.example.com:5432/postgres\n')
    seen = []

    def fake_capture(url):
        seen.append(url)
        raise s.GateError('empty_snapshot')
    monkeypatch.setattr(s, 'capture', fake_capture)
    assert s.main(['--report', str(tmp_path / 'r.json')]) == 1

    def fake_run_job(url, source, *rest):
        seen.append(source)
        raise s.GateError('empty_snapshot')
    monkeypatch.setattr(d, 'run_job', fake_run_job)
    monkeypatch.setattr(d, 'R2Client', lambda: type('R', (), {'_ensure': lambda self: None, 'bucket': 'b'})())
    monkeypatch.setenv('R2_PRIVATE_CONFIRMED', 'true')
    monkeypatch.setenv('ANALYTICS_DATABASE_URL', 'postgresql://u@127.0.0.1/churchmap_run_aaaaaaaa')
    assert d.main(['--run', '--private-dir', str(tmp_path / 'p'), '--revision', 'a' * 40]) == 1
    assert seen == ['postgresql://reader.ref:pw@pooler.example.com:5432/postgres'] * 2


def test_clean_reader_url_still_connects_with_tls(monkeypatch):
    seen = {}
    monkeypatch.setattr(s.psycopg, 'connect', lambda url, **k: seen.update(k) or 'con')
    assert s.connect('postgresql://reader.ref:pw@pooler.example.com:5432/postgres') == 'con'
    assert seen['sslmode'] == 'require' and seen['prepare_threshold'] is None


def test_public_error_detail_never_includes_the_message():
    error = psycopg.OperationalError('connection to postgresql://u:secret@h/db failed: 650-555-0100')
    detail = s.public_error_detail(error)
    assert detail == {'error_code': 'job_failed', 'exception_type': 'OperationalError'}
    assert 'secret' not in json.dumps(detail)

    class Coded(psycopg.errors.InvalidCatalogName):
        pass
    coded = psycopg.errors.InvalidCatalogName('database "postgres\n" does not exist')
    assert s.public_error_detail(coded) == {'error_code': 'job_failed',
                                            'exception_type': 'InvalidCatalogName',
                                            'sqlstate': '3D000'}
    assert s.public_error_detail(s.GateError('source_url_invalid')) == {
        'error_code': 'source_url_invalid'}

    class Private(Exception):
        sqlstate = 'x; secret'
    assert s.public_error_detail(Private('secret')) == {'error_code': 'job_failed'}


def test_public_stage_is_fixed_and_dbt_failure_reports_the_stage(monkeypatch, tmp_path):
    assert d.public_stage('dbt_build') == 'dbt_build'
    assert d.public_stage('PRIVATE ROW') == 'unknown'
    assert d.public_stage(None) == 'unknown'
    monkeypatch.setattr(d, 'seed_hashes', lambda: {'fixture.csv': 'b' * 64})
    store = state.AcceptanceStore(FakeS3(), 'private')
    x = snap()
    accepted(store, x)
    monkeypatch.setattr(s, 'capture',
                        lambda _: replace(x, taken_at=x.taken_at + timedelta(seconds=1)))
    monkeypatch.setattr(d, 'install', lambda *args: None)
    def incomplete(*args):
        raise s.GateError('dbt_incomplete')
    monkeypatch.setattr(d, 'run_build', incomplete)
    with pytest.raises(s.GateError, match='dbt_incomplete') as found:
        d.run_job('postgresql://job@localhost/churchmap_run_abcdef12', 'private',
                  store, tmp_path, None, 'a' * 40)
    assert found.value.job_stage == 'dbt_build'


def test_failure_stage_never_echoes_unknown_text(monkeypatch, tmp_path, capsys):
    class R2:
        bucket = 'private'
        def _ensure(self): return FakeS3()
    monkeypatch.setattr(d, 'R2Client', R2)
    monkeypatch.setenv('R2_PRIVATE_CONFIRMED', 'true')
    for key in ('ANALYTICS_DATABASE_URL', 'PROD_READONLY_DATABASE_URL'):
        monkeypatch.setenv(key, 'private')
    def fail(*args):
        error = RuntimeError('PRIVATE DETAIL')
        error.job_stage = 'PRIVATE STAGE'
        raise error
    monkeypatch.setattr(d, 'run_job', fail)
    assert d.main(['--run', '--private-dir', str(tmp_path / 'private'),
                   '--revision', 'a' * 40]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {'step': 'cloud_dbt', 'status': 'failed',
                                   'stage': 'unknown', 'error_code': 'job_failed',
                                   'exception_type': 'RuntimeError'}
    assert 'PRIVATE' not in out.out and out.err == ''


def test_cli_reports_url_problem_by_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('PROD_READONLY_DATABASE_URL',
                       'postgresql://reader.ref:topsecret@pooler.example.com:5432/postgres%0A\n')
    assert s.main(['--report', str(tmp_path / 'r.json')]) == 1
    out = capsys.readouterr().out
    assert json.loads(out) == {'step': 'cloud_snapshot', 'status': 'failed',
                               'error_code': 'source_url_invalid'}
    assert 'topsecret' not in out and not (tmp_path / 'r.json').exists()


def test_password_with_a_space_is_allowed_but_not_a_control_character(monkeypatch):
    monkeypatch.setattr(s.psycopg, 'connect', lambda url, **k: 'con')
    assert s.connect('postgresql://reader.ref:pa%20ss@pooler.example.com:5432/postgres') == 'con'
    with pytest.raises(s.GateError, match='source_url_invalid'):
        s.connect('postgresql://reader.ref:pa%0Ass@pooler.example.com:5432/postgres')
