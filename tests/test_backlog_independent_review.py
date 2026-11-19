"""Independent read-only metric contract checks over isolated Store data."""
import hashlib
import json

from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.backlog import snapshot
from omnisignal.workbench.review import apply_automated_review
from omnisignal.workbench.store import Store, encode
from test_workbench_auto_editorial import setup, CONFIG, asset, complete


def test_storage_inconsistent_projection_is_not_current_quality_work(tmp_path):
    store=Store(tmp_path,recover_publications=False);AnalysisService(store)
    document={'id':'asset','revision':1,'status':'pending','sha256':'a'*64,'analysis_job_id':'job','analysis_status':'analyzed'}
    cache=hashlib.sha256(encode(['asset',2,'a'*64,'legacy']).encode()).hexdigest()
    with store.db() as db:
        db.execute("INSERT INTO assets(id,status,revision,document,created_at) VALUES('asset','pending',2,?,'2026-11-13')",(encode(document),))
        db.execute("INSERT INTO analysis_jobs(id,asset_id,revision,cache_key,provider,actor,status,created_at) VALUES('job','asset',2,?,'legacy','test','completed','2026-11-13')",(cache,))
    report=snapshot(store)
    assert report['metrics']['quality_waiting']['count']==0


def test_publication_metric_rechecks_permissions_and_signature_is_not_receipt(setup):
    store,analysis,auto,provider,_=setup
    blocked,job=complete(store,analysis,auto,asset(store))
    apply_automated_review(store,blocked['id'],blocked['revision'],job['id'])
    assert snapshot(store,editorial_config=CONFIG)['metrics']['publication_waiting']['count']==0
    permitted,job=complete(store,analysis,auto,asset(store,1,publish=True))
    apply_automated_review(store,permitted['id'],permitted['revision'],job['id'])
    with store.db() as db:before=list(db.iterdump())
    calls=provider.calls
    report=snapshot(store,editorial_config=CONFIG)
    assert report['metrics']['publication_waiting']['count']==1
    assert report['metrics']['receiver_waiting']['count'] is None
    with store.db() as db:assert list(db.iterdump())==before
    assert provider.calls==calls
    assert auto.tick()['published']==1
    report=snapshot(store,editorial_config=CONFIG)
    assert report['metrics']['publication_waiting']['count']==0
    assert report['metrics']['receiver_waiting']['count'] is None


def test_inconsistent_index_status_is_not_a_publishable_asset(setup):
    store,analysis,auto,_,_=setup
    item,job=complete(store,analysis,auto,asset(store,publish=True))
    reviewed=apply_automated_review(store,item['id'],item['revision'],job['id'])
    with store.db() as db:
        doc=json.loads(db.execute('SELECT document FROM assets WHERE id=?',(item['id'],)).fetchone()[0])
        doc['status']='pending'
        db.execute('UPDATE assets SET document=? WHERE id=?',(encode(doc),item['id']))
    assert snapshot(store,editorial_config=CONFIG)['metrics']['publication_waiting']['count']==0
