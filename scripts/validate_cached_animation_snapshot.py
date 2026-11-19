"""Offline cache replay into NEW isolated Stores. Never opens a production Store.

Input contains existing bytes, expected SHA/size and source identity only.
Run inside a network-disabled container for the real-cache acceptance check.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import threading
from unittest.mock import patch

from PIL import Image
from omnisignal.workbench import collector_pipeline as cp, plan_pipeline as pp, cloud_plan_runner as runner
from omnisignal.workbench.collection import project_id
from omnisignal.workbench.collector_spool import confirmed_rejection, MAX_IMAGE
from omnisignal.workbench.automatic_sources import SourceFailure
from omnisignal.workbench.project_manifest import reconcile
from omnisignal.workbench.store import Store
from omnisignal.knowledge.curation import image_candidates


def checked_bytes(item):
    path = Path(item['path'])
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_IMAGE:
        raise ValueError('invalid_snapshot_path')
    data = path.read_bytes()
    if not data or len(data) > MAX_IMAGE or len(data) != item['size'] or hashlib.sha256(data).hexdigest() != item['sha256']:
        raise ValueError('snapshot_integrity_error')
    return data


def create_worker(root, item, data):
    store = Store(root, recover_publications=False)
    plan = store.create_plan({'name':'isolated replay','source_id':'bpando','request_limit':50}, 'test')
    plan = store.control_plan(plan['id'], {'action':'resume','expected_revision':plan['revision']}, 'test')
    run_id = store.claim_plan(plan['id'], force=True)
    class CachedFetcher:
        calls = 0
        def get(self, url, *, image=False):
            assert image
            self.calls += 1
            return data
    fetcher = CachedFetcher()
    worker = pp.PlanExecutor(store, plan['id'], run_id, 'bpando', fetcher, min_free=0)
    article = {'title':'Isolated cached image','text':'Synthetic replay description; not source material.',
               'candidates':[{'url':item['image_url'],'alt':''}]}
    def process():
        return worker.process_article(article, b'<isolated-cache-replay/>', item['source_url'],
                                      project_id('bpando',item['source_url']))
    return worker, fetcher, process


def replay_one(item, root):
    data = checked_bytes(item)
    with Image.open(io.BytesIO(data)) as image:
        details = {'format':image.format,'width':image.width,'height':image.height,'frames':getattr(image,'n_frames',1)}
    outcome = 'static'
    try:
        cp._validate_static_image(data)
    except SourceFailure as error:
        assert str(error) == 'unsupported_image'
        outcome = 'animated'
    assert outcome == item['expected']
    worker, fetcher, process = create_worker(root, item, data)
    if outcome == 'animated':
        def old_classification(_):
            raise ValueError('historical undifferentiated rejection')
        with patch.object(cp,'_validate_static_image',old_classification), patch.object(pp,'_validate_static_image',old_classification):
            assert not process()['selected_candidates_resolved']
        with worker.spool.db() as db:
            row = dict(db.execute('SELECT * FROM jobs').fetchone())
        with worker.store.db() as db:
            before = list(db.execute('SELECT status,generation FROM collection_tasks'))
            events = list(db.execute('SELECT * FROM collection_task_events ORDER BY rowid'))
        assert row['state']=='blocked' and row['error']=='invalid_spool_or_image'
        with patch.object(fetcher,'get',side_effect=AssertionError('no redownload')):
            recovered = worker.recover()
            final = process()
        with worker.spool.db() as db:
            row = dict(db.execute('SELECT * FROM jobs').fetchone())
        assert row['error']=='unsupported_image' and confirmed_rejection(row)
        assert final['selected_candidates_resolved'] and not final['selected_candidates_acquired']
        assert not final['project_complete'] and recovered['imported']==0
        with worker.store.db() as db:
            assert list(db.execute('SELECT status,generation FROM collection_tasks')) == before
            assert list(db.execute('SELECT * FROM collection_task_events ORDER BY rowid')) == events
            assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0]==0
        result = {'reclassified_without_retry':True,'task_history_unchanged':True,'receipt_count':0,'false_complete':False}
    else:
        final = process()
        assert final['selected_candidates_acquired'] and final['imported']==1
        assert not final['project_complete']
        result = {'accepted_static':True,'receipt_count':1,'false_complete':False}
    assert fetcher.calls==1
    manifest = item.get('manifest')
    if manifest:
        # Real retained observation, one failure cannot prove its image set complete.
        proof = {'source_id':'bpando','project_id':manifest['project_id'],'candidate_key':hashlib.sha256(item['image_url'].encode()).hexdigest(),
                 'state':'rejected','reason':'unsupported_image'}
        if outcome == 'animated':
            coverage = reconcile(manifest,[proof])
            assert coverage['coverage_state']!='snapshot_complete'
            result['retained_manifest_state']=coverage['coverage_state']
            result['retained_manifest_candidates']=coverage['candidate_count']
    return {**details,**result,'sha256':item['sha256'],'classification':outcome,'isolated_fetches':fetcher.calls}


def order_replay(items, root):
    animation = next(x for x in items if x['expected']=='animated')
    static = next(x for x in items if x['expected']=='static')
    blobs = [checked_bytes(animation),checked_bytes(static)]
    urls = ['https://bpando.org/2026/11/13/isolated-animated/','https://bpando.org/2026/11/13/isolated-static/']
    image_urls=['https://bpando.org/isolated-animation.webp','https://bpando.org/isolated-static.jpg']
    pages={url:('<div class="article-content"><h1>Replay</h1><div class="wysiwyg--post"><p>'+('Synthetic source fixture. '*8)+'</p></div><img src="'+image_urls[i]+'"></div>').encode() for i,url in enumerate(urls)}
    class ReplayNetwork:
        def __init__(self):self.image_order=[]
        def get(self,url,*,image=False):
            if image:
                i=image_urls.index(url);self.image_order.append(i);return blobs[i]
            return pages[url]
    store=Store(root,recover_publications=False)
    plan=store.create_plan({'name':'isolated order','source_id':'bpando','request_limit':50},'test')
    plan=store.control_plan(plan['id'],{'action':'resume','expected_revision':plan['revision']},'test')
    run_id=store.claim_plan(plan['id'],force=True);network=ReplayNetwork()
    with patch.object(runner,'_discover',return_value=(b'<listing/>',urls)):
        result=runner.run_cloud_plan(store,plan,run_id,network,threading.Event(),
            executor_factory=lambda *args,**kw:pp.PlanExecutor(*args,min_free=0,**kw))
    assert network.image_order==[0,1] and result['imported']==1
    assert all(x['coverage_state']!='snapshot_complete' for x in result['project_coverages'])
    return {'synthetic_page_order_real_bytes':True,'image_order':network.image_order,'imported':1,'false_complete':False}


def video_boundary():
    page='<article><video poster="https://bpando.org/poster.jpg"><source src="https://bpando.org/clip.mp4"></video><iframe src="https://video.test/embed"></iframe><img src="https://bpando.org/not-image.mp4"><img src="https://bpando.org/static.jpg"></article>'
    parsed=image_candidates(page,'https://bpando.org/',allowed_hosts=['bpando.org'])
    assert [x['url'] for x in parsed['candidates']]==['https://bpando.org/static.jpg']
    fallback=image_candidates('<article><video><img src="https://bpando.org/fallback.jpg"></video></article>','https://bpando.org/',allowed_hosts=['bpando.org'])
    return {'direct_video_not_candidate':True,'fallback_video_image_excluded':not fallback['candidates'],'basis':'synthetic_html_not_real_page'}


def validate_snapshot(snapshot, workdir):
    workdir=Path(workdir)
    if workdir.exists():raise ValueError('new_isolated_directory_required')
    workdir.mkdir(parents=True)
    items=snapshot['items']
    assert any(i['expected']=='animated' for i in items) and any(i['expected']=='static' for i in items)
    results=[replay_one(item,workdir/str(i)) for i,item in enumerate(items)]
    return {'business_writes':False,'isolated_store_writes':True,'model_calls':0,'source_fetches':0,
            'items':results,'order':order_replay(items,workdir/'order'),'video':video_boundary(),
            'real_html_snapshot_available':False,'retained_manifest_checks':sum('retained_manifest_state' in r for r in results)}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--snapshot',required=True);parser.add_argument('--workdir',required=True);parser.add_argument('--output',required=True)
    args=parser.parse_args();result=validate_snapshot(json.loads(Path(args.snapshot).read_text()),args.workdir)
    with Path(args.output).open('x',encoding='utf-8') as stream:json.dump(result,stream,indent=2)
    print(json.dumps(result))

if __name__=='__main__':main()
