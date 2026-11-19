"""Proven animations are refusals; old uncertain blobs never become success."""
import hashlib
import io
import json

import pytest
from PIL import Image

from omnisignal.workbench import collector_pipeline, plan_pipeline
from omnisignal.workbench.collector_spool import confirmed_rejection
from test_plan_pipeline import env, start, executor, process, Fetcher, png
from test_cloud_plan_runner import setup_discovery, run, Network


def animated_webp():
    out = io.BytesIO()
    first = Image.new('RGB', (500, 500), 'red')
    second = Image.new('RGB', (500, 500), 'blue')
    first.save(out, format='WEBP', save_all=True, append_images=[second], duration=100, loop=0, lossless=True)
    data = out.getvalue()
    with Image.open(io.BytesIO(data)) as decoded:
        assert decoded.n_frames == 2
    return data


def spool_row(worker):
    with worker.spool.db() as db:
        return dict(db.execute('SELECT * FROM jobs ORDER BY created LIMIT 1').fetchone())


def old_blocked(env, monkeypatch):
    store, _ = env
    plan, run_id = start(store)
    fetcher = Fetcher(animated_webp())
    worker = executor(store, plan, run_id, fetcher)
    def old_validator(data):
        raise ValueError('old invalid_image classification')
    with monkeypatch.context() as m:
        m.setattr(collector_pipeline, '_validate_static_image', old_validator)
        m.setattr(plan_pipeline, '_validate_static_image', old_validator)
        result = process(worker, 1)
    assert not result['selected_candidates_resolved']
    row = spool_row(worker)
    assert row['state'] == 'blocked' and row['error'] == 'invalid_spool_or_image'
    return worker, fetcher, row


def test_new_animated_project_does_not_starve_following_static_project(env, monkeypatch):
    store, _ = env
    plan, run_id = start(store)
    setup_discovery(monkeypatch, counts=(1, 1))
    class ImageNetwork(Network):
        def get(self, url, *, image=False):
            if image:
                self.images.append(url)
                return animated_webp() if len(self.images) == 1 else png()
            return super().get(url, image=image)
    network = ImageNetwork()
    result = run(store, plan, run_id, network)
    assert len(network.images) == 2
    assert result['imported'] == 1
    worker = executor(store, plan, run_id, network)
    with worker.spool.db() as db:
        rejected = dict(db.execute("SELECT * FROM jobs WHERE state='rejected'").fetchone())
    assert rejected['error'] == 'unsupported_image' and confirmed_rejection(rejected)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE task_id=? AND action IN ('uploading','reconciling')", (rejected['task_id'],)).fetchone()[0] == 0
    assert not result['project_coverages'][0]['coverage_state'] == 'snapshot_complete'


def test_history_animation_reclassified_without_download_retry_or_task_mutation(env, monkeypatch):
    worker, fetcher, row = old_blocked(env, monkeypatch)
    with worker.store.db() as db:
        before = tuple(db.execute('SELECT status,generation FROM collection_tasks WHERE id=?', (row['task_id'],)).fetchone())
        events = [tuple(r) for r in db.execute('SELECT * FROM collection_task_events WHERE task_id=? ORDER BY rowid', (row['task_id'],))]
    monkeypatch.setattr(fetcher, 'get', lambda *a, **kw: pytest.fail('historical refusal cannot redownload'))
    outcome = worker.recover()
    after = spool_row(worker)
    assert after['error'] == 'unsupported_image' and confirmed_rejection(after)
    assert outcome['imported'] == 0 and len(fetcher.calls) == 1
    assert len(worker._journal(pending_only=True)) == 0
    assert not process(worker, 1)['selected_candidates_acquired']
    assert process(worker, 1)['selected_candidates_resolved']
    with worker.store.db() as db:
        assert tuple(db.execute('SELECT status,generation FROM collection_tasks WHERE id=?', (row['task_id'],)).fetchone()) == before
        assert [tuple(r) for r in db.execute('SELECT * FROM collection_task_events WHERE task_id=? ORDER BY rowid', (row['task_id'],))] == events
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 0


@pytest.mark.parametrize('fault', ['html', 'sha_corrupt', 'size_corrupt', 'missing_blob', 'static_image', 'prior_upload', 'unknown_upload'])
def test_old_ambiguous_faults_and_upload_history_stay_blocked(env, monkeypatch, fault):
    worker, fetcher, row = old_blocked(env, monkeypatch)
    path = worker.spool.file(row['task_id'])
    if fault in {'html', 'static_image'}:
        data = b'<html>verification challenge</html>' if fault == 'html' else png()
        path.write_bytes(data)
        worker.spool.update(row['task_id'], sha=hashlib.sha256(data).hexdigest(), size=len(data), error=row['error'])
    elif fault == 'sha_corrupt':
        data = bytearray(path.read_bytes());data[-1] ^= 1;path.write_bytes(bytes(data))
    elif fault == 'size_corrupt':
        path.write_bytes(path.read_bytes() + b'extra')
    elif fault == 'missing_blob':
        path.unlink()
    elif fault == 'prior_upload':
        with worker.store.db() as db:
            db.execute("INSERT INTO collection_task_events(task_id,generation,action,at,run_id,actor) VALUES(?,0,'uploading',?,?,'collector')", (row['task_id'], worker.store.clock(), worker.gateway.owner['run_id']))
    elif fault == 'unknown_upload':
        with worker.store.db() as db:
            db.execute("UPDATE collection_tasks SET status='uploading' WHERE id=?", (row['task_id'],))
    monkeypatch.setattr(fetcher, 'get', lambda *a, **kw: pytest.fail('never retry ambiguous history'))
    result = worker.recover()
    after = spool_row(worker)
    assert after['state'] == 'blocked' and after['error'] == 'invalid_spool_or_image'
    assert not confirmed_rejection(after)
    assert result['imported'] == 0 and len(fetcher.calls) == 1
    assert len(worker._journal(pending_only=True)) == 1
    with worker.store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 0
