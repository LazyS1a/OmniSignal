"""Race, recovery, provenance and shared-budget acceptance without network."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import io
import json

from PIL import Image
import pytest

from omnisignal.workbench import local_agent as agent
from omnisignal.workbench.acquisition import progress
from omnisignal.workbench.source_adapters import project_identity
from omnisignal.workbench.store import Store, Conflict


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '500')
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS', raising=False)
    clock = [datetime(2026, 11, 9, 3, tzinfo=timezone.utc).timestamp()]
    return Store(tmp_path / 'store', clock=lambda: clock[0]), clock


def enabled(store, source='huaban'):
    state = agent.read(store, source)
    agent.control(store, source, {'enabled': True, 'expected_revision': state['revision']}, 'operator')
    return agent.claim(store, source, {}, 'operator')


def token(claim):
    return {key: claim[key] for key in ('run_id', 'lease_token')}


def image(n):
    stream = io.BytesIO()
    Image.new('RGB', (64, 64), (n, 22, 33)).save(stream, 'PNG')
    return stream.getvalue()


def payload(claim, source='huaban', n=1):
    urls = {'huaban':f'https://huaban.com/pins/{n}/', 'zcool':f'https://www.zcool.com.cn/work/ABC{n}.html',
            'behance':f'https://www.behance.net/gallery/{n}/Test'}
    cdns = {'huaban':'gd-hbimg.huaban.com', 'zcool':'img.zcool.cn', 'behance':'mir-s3-cdn-cf.behance.net'}
    identity = project_identity(source, urls[source])
    image_url = f'https://{cdns[source]}/test{n}.png'
    return {**token(claim), 'title':'Synthetic test', 'source_id':source, 'source_url':urls[source],
            'project_id':identity['project_id'], 'source_image_url':image_url,
            'collection_evidence':{'basis':'project-detail', 'native_id':identity['native_id'],
                'source_id':source,'project_id':identity['project_id'],'page_url':identity['source_url'],
                'image_sha256':hashlib.sha256(image(n)).hexdigest(),
                'image_url_sha256':hashlib.sha256(image_url.encode()).hexdigest()}}


def test_parallel_claim_and_restart_have_only_one_owner(setup):
    store, clock = setup
    first = enabled(store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _:agent.claim(Store(store.root, clock=store.clock), 'huaban', {}, 'operator'), range(8)))
    assert all(not r['should_run'] for r in results)
    assert all(r['active_run']['run_id'] == first['run_id'] for r in results)
    state = agent.read(store, 'huaban')
    serialized = json.dumps(state)
    assert 'lease_token' not in serialized and 'token_hash' not in serialized and first['lease_token'] not in serialized
    with store.db() as db:
        assert first['lease_token'] not in db.execute('SELECT value FROM meta WHERE key=?', ('local-agent.v1:huaban',)).fetchone()[0]


def test_parallel_first_claim_is_atomic(setup):
    store, _ = setup
    state = agent.read(store, 'huaban')
    agent.control(store, 'huaban', {'enabled':True,'expected_revision':state['revision']}, 'operator')
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _:agent.claim(store, 'huaban', {}, 'operator'), range(8)))
    assert sum(r['should_run'] for r in results) == 1


def test_expiry_reclaims_and_old_token_cannot_heartbeat_import_or_report(setup):
    store, clock = setup
    old = enabled(store)
    clock[0] += agent.LEASE_SECONDS + 1
    new = agent.claim(store, 'huaban', {}, 'operator')
    assert new['should_run'] and old['run_id'] != new['run_id']
    assert new['last_run']['status'] == 'interrupted'
    for callback in (
        lambda:agent.heartbeat(store, 'huaban', token(old), 'operator'),
        lambda:agent.import_asset(store, 'huaban', payload(old), image(1), 'operator'),
        lambda:agent.report(store, 'huaban', {**token(old),'status':'ok'}, 'operator')):
        with pytest.raises(Conflict, match='stale_collection_lease'):
            callback()
    assert store.list_assets('all')['total'] == 0


def test_pause_prevents_import_even_after_reenable_but_allows_final_report(setup):
    store, _ = setup
    claim = enabled(store)
    state = agent.read(store, 'huaban')
    agent.control(store, 'huaban', {'enabled':False,'expected_revision':state['revision']}, 'operator')
    state = agent.read(store, 'huaban')
    agent.control(store, 'huaban', {'enabled':True,'expected_revision':state['revision']}, 'operator')
    with pytest.raises(Conflict, match='collection_paused'):
        agent.import_asset(store, 'huaban', payload(claim), image(1), 'operator')
    agent.report(store, 'huaban', {**token(claim),'status':'skipped'}, 'operator')


def test_heartbeat_renews_only_valid_owner(setup):
    store, clock = setup
    claim = enabled(store)
    clock[0] += 200
    with pytest.raises(Conflict):
        agent.heartbeat(store,'huaban',token(claim),'another_operator')
    state = agent.heartbeat(store, 'huaban', token(claim), 'operator')
    assert state['lease_expires_at'] > claim['lease_expires_at']
    clock[0] += 200
    assert agent.heartbeat(store, 'huaban', token(claim), 'operator')['should_continue']


def test_quota_is_atomic_across_server_and_external_imports(setup, monkeypatch):
    store, _ = setup
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '1')
    claim = enabled(store)
    def external():
        return agent.import_asset(store,'huaban',payload(claim),image(1),'operator')
    def cloud():
        return store.import_asset({'title':'cloud','source_id':'bpando','source_url':'https://bpando.org/test'},image(2),'collector')
    def attempt(f):
        try:return f()['created']
        except Conflict as error:
            assert str(error) == 'collection_quota_exhausted'
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, (external,cloud)))
    assert sum(results) == 1
    assert progress(store)['new_unique_images'] == 1
    assert len(list(store.images.glob('*'))) == 2


def test_legacy_generic_import_counts_and_cannot_bypass_quota(setup, monkeypatch):
    store, _ = setup
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','1')
    meta = {'title':'legacy','source_id':'huaban','source_url':'https://huaban.com/pins/1/'}
    store.import_asset(meta,image(1),'old_operator')
    assert progress(store)['by_source'] == {'huaban':1}
    with pytest.raises(Conflict,match='collection_quota_exhausted'):
        store.import_asset({**meta,'source_url':'https://huaban.com/pins/2/'},image(2),'old_operator')
    # Truly manual imports retain their existing budget-independent semantics.
    store.import_asset({'title':'manual','source_url':'https://example.org/design'},image(3),'operator')
    assert progress(store)['new_unique_images'] == 1


def test_idempotent_import_counts_only_once_and_cross_source_dedups(setup, monkeypatch):
    store, _ = setup
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES','1')
    h = enabled(store)
    z = enabled(store,'zcool')
    original = agent.import_asset(store,'huaban',payload(h),image(1),'operator')
    replay = agent.import_asset(store,'huaban',payload(h),image(1),'operator')
    duplicate = agent.import_asset(store,'zcool',payload(z,'zcool'),image(1),'operator')
    assert original['created'] and not replay['created'] and not duplicate['created']
    assert original['id'] == duplicate['id']
    h_state = agent.report(store,'huaban',{**token(h),'status':'ok','ingested':9999},'operator')
    z_state = agent.report(store,'zcool',{**token(z),'status':'ok','ingested':9999},'operator')
    assert h_state['last_run']['ingested'] == 1 and h_state['last_run']['import_requests'] == 1
    assert z_state['last_run']['ingested'] == 0 and z_state['last_run']['duplicates'] == 1
    assert progress(store)['new_unique_images'] == 1


@pytest.mark.parametrize('mutate', [
    lambda x:x.update(source_id='behance'),
    lambda x:x.update(source_url='https://huaban.com/pins/999/'),
    lambda x:x.update(source_image_url='https://evil.example/a.png'),
    lambda x:x['collection_evidence'].update(image_sha256='0'*64),
    lambda x:x['collection_evidence'].update(native_id='999'),
    lambda x:x.update(permissions={'analysis':'allowed'}),
])
def test_provenance_spoof_rejected(setup,mutate):
    store, _ = setup
    claim = enabled(store)
    data = payload(claim);mutate(data)
    with pytest.raises(Conflict):agent.import_asset(store,'huaban',data,image(1),'operator')
    assert store.list_assets('all')['total'] == 0


def test_cursor_persists_only_with_authenticated_completion(setup):
    store, clock = setup
    claim = enabled(store)
    cursor={'version':1,'anchor':'123'}
    result=agent.report(store,'huaban',{**token(claim),'status':'ok','cursor':cursor,'ingest_failed':2},'operator')
    assert result['last_run']['status']=='failed'
    clock[0] += 601
    assert agent.claim(Store(store.root,clock=store.clock),'huaban',{},'operator')['cursor']==cursor


def test_cross_source_lease_rejected_and_legacy_poll_never_mutates(setup):
    store, _ = setup
    h=enabled(store);enabled(store,'zcool')
    with pytest.raises(Conflict):agent.import_asset(store,'zcool',payload(h,'zcool'),image(1),'operator')
    before=agent.read(store,'huaban')
    assert agent.poll(store,'huaban')['reason']=='upgrade_required'
    assert agent.read(store,'huaban')==before


def test_per_run_limit_prevents_orphan_files_and_pause_races(setup,monkeypatch):
    store, _ = setup
    monkeypatch.setattr(agent,'MAX_RUN_IMAGES',1)
    claim=enabled(store)
    agent.import_asset(store,'huaban',payload(claim),image(1),'operator')
    assert not agent.heartbeat(store,'huaban',token(claim),'operator')['should_continue']
    with pytest.raises(Conflict,match='collection_run_limit'):
        agent.import_asset(store,'huaban',payload(claim,n=2),image(2),'operator')
    assert store.list_assets('all')['total']==1
    assert len(list(store.images.glob('*')))==2
