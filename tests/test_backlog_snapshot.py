import hashlib
import json

from omnisignal.workbench.store import Store, encode
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.backlog import snapshot


def test_unknown_uploads_are_not_ordinary_upload_queue(tmp_path):
    store = Store(tmp_path)
    store.clock = lambda: 1000
    with store.db() as db:
        for n, (status, expires) in enumerate([('ready', None), ('claimed', 1100), ('staged', 1100),
                ('uploading', 1100), ('uploading', 900), ('reconciling', 1100), ('failed', None)]):
            db.execute('''INSERT INTO collection_tasks(id,identity_key,owner_kind,source_id,project_id,image_identity,
                identity_version,content_version,run_id,actor,status,expires,created_at,updated_at)
                VALUES(?,?,'plan_run','bpando','project','image','v1','v1','run','collector',?,?,0,0)''',
                (str(n), str(n), status, expires))
    result = snapshot(store)
    assert result['metrics']['download_waiting']['count'] == 2
    assert result['metrics']['upload_waiting']['count'] == 1
    assert result['metrics']['upload_unknown']['count'] == 2
    assert result['metrics']['analysis_waiting']['count'] is None
    assert result['metrics']['receiver_waiting']['count'] is None
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_tasks').fetchone()[0] == 7
        assert db.execute("SELECT status FROM collection_tasks WHERE id='4'").fetchone()[0] == 'uploading'


def test_task_states_not_conflated_with_paid_unknown_or_human_review(tmp_path):
    store = Store(tmp_path)
    AnalysisService(store)
    with store.db() as db:
        for state in ['queued', 'running', 'waiting_remote', 'interrupted', 'failed']:
            db.execute('''INSERT INTO analysis_jobs(id,asset_id,revision,cache_key,provider,actor,status,created_at)
                VALUES(?, 'asset',1,'secret-cache','fake','actor',?,'2026-11-13T00:00:00Z')''', (state, state))
    result = snapshot(store)
    assert result['metrics']['analysis_waiting']['count'] == 1
    assert result['metrics']['analysis_running']['count'] == 1
    assert result['analysis_remote_unknown'] == 1
    assert result['metrics']['quality_waiting']['count'] == 0
    assert 'secret-cache' not in json.dumps(result)
    assert result['health'] == 'single_snapshot_not_sustained_health'


def test_current_revision_binding_required_for_quality_queue(tmp_path):
    store = Store(tmp_path)
    AnalysisService(store)
    with store.db() as db:
        for n, revision in enumerate([1, 2]):
            asset = {'id': str(n), 'revision': revision, 'status': 'pending', 'sha256': 'a'*64,
                     'analysis_job_id': str(n), 'analysis_status': 'analyzed'}
            db.execute("INSERT INTO assets(id,status,revision,document,created_at) VALUES(?,'pending',?,?,?)",
                       (str(n), revision, encode(asset), '2026-11-13'))
            key = hashlib.sha256(encode([str(n), 1, 'a'*64, 'fake']).encode()).hexdigest()
            db.execute('''INSERT INTO analysis_jobs(id,asset_id,revision,cache_key,provider,actor,status,created_at)
                VALUES(?,?,1,?,'fake','actor','completed','2026-11-13T00:00:00Z')''', (str(n),str(n),key))
    result = snapshot(store)
    assert result['metrics']['quality_waiting']['count'] == 1
    assert result['metrics']['publication_waiting']['count'] is None
