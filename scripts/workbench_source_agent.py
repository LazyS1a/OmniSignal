"""Server-controlled, leased Huaban/Zcool/Behance image executor.

Reads the existing private login file; no password CLI option. All controls,
quota and progress live on Omni. This process never invokes a model or publishes.
"""
from __future__ import annotations

import argparse
import base64
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
import math
from contextlib import contextmanager
import os
import re
from pathlib import Path
import sys
import time
import traceback
from urllib.parse import urlsplit

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, SOURCES, evidence
from omnisignal.workbench.browser_admission import BrowserAdmissionError
from omnisignal.workbench.project_identity import parsed_manifest


class AgentFailure(ValueError):
    """Sanitized API/transport reason, not a raw response body."""


def browser_diagnostic(error):
    """Return only fixed phase and integer OS codes, never exception text."""
    raw=getattr(error,'diagnostic',None)
    if not isinstance(raw,dict) or raw.get('stage')!='browser_spawn':return None
    values={key:raw.get(key) for key in ('errno','winerror')}
    if any(value is not None and type(value) is not int for value in values.values()):return None
    return {'stage':'browser_spawn',**values}


class WorkbenchClient:
    def __init__(self, base, credential_file, *, transport=None):
        p=urlsplit(base)
        if (p.scheme not in ('http','https') or not p.hostname or p.username or p.password
                or p.query or p.fragment or p.path not in ('','/')
                or p.scheme=='http' and p.hostname not in ('127.0.0.1','localhost','::1')):
            raise AgentFailure('invalid_workbench_origin')
        self.base=base.rstrip('/')
        self.credential_file=Path(credential_file)
        # Control-plane credentials and receipts must not inherit Windows'
        # system proxy used by source browsing. Source readers own their routes.
        self.client=httpx.Client(base_url=self.base,headers={'Origin':self.base},
             follow_redirects=False,trust_env=False,timeout=httpx.Timeout(45,connect=20),transport=transport)

    def login(self):
        values={}
        try:
            if self.credential_file.stat().st_size>8192:
                raise ValueError()
            for line in self.credential_file.read_text(encoding='utf-8-sig').splitlines():
                if '=' in line:
                    key,value=line.split('=',1); values[key.strip()]=value.strip()
            body={'username':values['OMNI_USER'],'password':values['OMNI_PASSWORD']}
        except (OSError, ValueError, KeyError):
            raise AgentFailure('credentials_unavailable') from None
        try:
            r=self.client.post('/workbench/api/session',json=body)
        except httpx.HTTPError:
            raise AgentFailure('workbench_unreachable') from None
        finally:
            values.clear(); body.clear()
        if r.status_code!=200:
            raise AgentFailure('login_rejected')
        try:
            self.client.headers['x-csrf-token']=r.json()['csrf_token']
        except (ValueError,KeyError,TypeError):
            raise AgentFailure('login_protocol_error') from None

    def post(self, source, action, body):
        if source not in SOURCES or (action not in ('claim','heartbeat','assets','report')
                                     and (source,action) != ('behance','source-snapshot')):
            raise AgentFailure('invalid_agent_endpoint')
        # Only explicit transient server rejection of lease maintenance is
        # retried. Claims/imports and transport-uncertain responses are not
        # replayed here; the server remains the authority on cursor and quota.
        for attempt in range(3):
            try:
                r=self.client.post('/workbench/api/local-agent/'+source+'/'+action,json=body)
            except httpx.HTTPError:
                raise AgentFailure('workbench_unreachable') from None
            if r.status_code==503 and action in ('heartbeat','report') and attempt<2:
                time.sleep(2*(attempt+1))
                continue
            break
        if r.status_code not in (200,201):
            raise AgentFailure('lease_or_budget_rejected' if r.status_code in (409,429) else 'workbench_http_'+str(r.status_code))
        try:
            value=r.json()
            if not isinstance(value,dict):raise ValueError()
            return value
        except ValueError:
            raise AgentFailure('workbench_protocol_error') from None

    def close(self):
        try:
            self.client.delete('/workbench/api/session')
        except httpx.HTTPError:
            pass
        finally:
            self.client.cookies.clear(); self.client.close()


def image_progress_identity(source, project_url, image_url):
    """Only observed Zcool expiring k/t parameters are excluded from identity.

    Download/provenance always use the untouched URL. Processing parameters,
    unknown parameters and their exact order remain significant.
    """
    identity_url=image_url
    parsed=urlsplit(image_url)
    parts=parsed.query.split('&')
    fields=[part.split('=',1) for part in parts]
    keys=[part[0] for part in fields]
    if (source=='zcool' and parsed.scheme=='https' and parsed.netloc=='img.zcool.cn'
            and re.fullmatch(r'/community/[A-Za-z0-9_.-]+',parsed.path)
            and keys.count('k')==1 and keys.count('t')==1):
        signature=dict(part for part in fields if len(part)==2 and part[0] in ('k','t'))
        if (re.fullmatch(r'[0-9a-fA-F]{32}',signature.get('k',''))
                and re.fullmatch(r'[0-9a-fA-F]{8}',signature.get('t',''))):
            retained='&'.join(part for part in parts if part.split('=',1)[0] not in ('k','t'))
            identity_url=parsed._replace(query=retained).geturl()
    return hashlib.sha256((source+'\n'+project_url+'\n'+identity_url).encode()).hexdigest()


def cursor_state(value):
    if value in (None,{}):
        return {'version':1,'seen':[]}
    if not isinstance(value,dict) or value.get('version')!=1:
        raise AgentFailure('cursor_invalid')
    allowed={'version','seen','anchor','shard','pending_url','pending_index','pending_images_hash','failures','pending_confirmed','cadence_v1','discovery_page','discovery_pages','discovery_seen','discovery_day'}
    if set(value)-allowed or len(json.dumps(value).encode())>15000:
        raise AgentFailure('cursor_invalid')
    if not isinstance(value.get('seen'),list) or len(value['seen'])>512 or any(not isinstance(x,str) or len(x)>100 for x in value['seen']):
        raise AgentFailure('cursor_invalid')
    if type(value.get('pending_index',0)) is not int or not 0<=value.get('pending_index',0)<=100:
        raise AgentFailure('cursor_invalid')
    for key in ('anchor','shard','pending_url','pending_images_hash'):
        if value.get(key) is not None and (not isinstance(value[key],str) or len(value[key])>4096):
            raise AgentFailure('cursor_invalid')
    confirmed=value.get('pending_confirmed',[])
    if (not isinstance(confirmed,list) or len(confirmed)>100 or
            any(not isinstance(x,str) or len(x)!=64 or any(c not in '0123456789abcdef' for c in x) for x in confirmed)):
        raise AgentFailure('cursor_invalid')
    cadence=value.get('cadence_v1',{})
    if (not isinstance(cadence,dict) or set(cadence)-{'backlog','discovery_exhausted'} or
            any(type(x) is not bool for x in cadence.values())):
        raise AgentFailure('cursor_invalid')
    pages=value.get('discovery_pages',[])
    if (not isinstance(pages,list) or len(pages)>8 or
            any(not isinstance(x,str) or len(x)>1024 for x in pages) or
            value.get('discovery_page') is not None and
            (not isinstance(value['discovery_page'],str) or len(value['discovery_page'])>1024)):
        raise AgentFailure('cursor_invalid')
    discovery_seen=value.get('discovery_seen',[])
    if (not isinstance(discovery_seen,list) or len(discovery_seen)>64 or
            any(not isinstance(x,str) or not re.fullmatch(r'[0-9a-f]{24}',x) for x in discovery_seen)):
        raise AgentFailure('cursor_invalid')
    discovery_day=value.get('discovery_day')
    if discovery_day is not None and (not isinstance(discovery_day,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',discovery_day)):
        raise AgentFailure('cursor_invalid')
    failures=value.get('failures',{})
    if not isinstance(failures,dict) or len(failures)>32 or any(not isinstance(k,str) or len(k)!=64 or type(v) is not int or not 0<=v<=3 for k,v in failures.items()):
        raise AgentFailure('cursor_invalid')
    return deepcopy(value)


def compact_cursor(cursor):
    # Preserve the active project; bounded history must not make report fail.
    while len(json.dumps(cursor).encode())>14500 and cursor.get('seen'):
        cursor['seen'].pop(0)
    # Discovery is bounded best-effort exploration. Drop rediscoverable queued
    # pages/history before sacrificing the current page or confirmed receipts.
    while len(json.dumps(cursor).encode())>14500 and cursor.get('discovery_seen'):
        cursor['discovery_seen'].pop(0)
    while len(json.dumps(cursor).encode())>14500 and cursor.get('discovery_pages') and not cursor.get('shard'):
        cursor['discovery_pages'].pop()
    while len(json.dumps(cursor).encode())>14500 and cursor.get('failures'):
        cursor['failures'].pop(next(iter(cursor['failures'])))
    return cursor_state(cursor)


def run_source(client, source, *, reader_factory=PublicReader, mode='legacy', spool_path=None, max_images=20, retry_preupload=None, skip_image_denial=None, skip_denied_project=None):
    if mode == 'v22':
        return run_source_v22(client, source, reader_factory=reader_factory,
                              spool_path=spool_path, max_images=max_images, retry_preupload=retry_preupload,
                              skip_image_denial=skip_image_denial, skip_denied_project=skip_denied_project)
    if mode != 'legacy':
        raise AgentFailure('invalid_executor_mode')
    claim=client.post(source,'claim',{})
    if not claim.get('should_run'):
        return {'source':source,'status':'skipped','reason':claim.get('reason')}
    lease={k:claim.get(k) for k in ('run_id','lease_token')}
    if any(not isinstance(v,str) or not v for v in lease.values()):
        raise AgentFailure('invalid_lease')
    maximum=claim.get('max_images')
    if type(maximum) is not int or not 1<=maximum<=20:
        raise AgentFailure('invalid_run_limit')
    cursor=cursor_state(claim.get('cursor'))
    report={'status':'ok','feed_pins':0,'fresh_pins':0,'collected':0,'ingested':0,'ingest_failed':0}
    started=time.monotonic()
    metrics={k:0.0 for k in ('discovery_seconds','detail_seconds','download_validation_seconds',
                           'encode_seconds','upload_seconds')}
    @contextmanager
    def timed(name):
        start=time.monotonic()
        try:yield
        finally:metrics[name]+=max(0.0,time.monotonic()-start)
    backlog=False
    exhausted=False
    def heartbeat():
        state=client.post(source,'heartbeat',lease)
        if state.get('remaining')==0:
            raise AgentFailure('quota_exhausted')
        if state.get('should_continue') is not True:
            raise AgentFailure('lease_stopped')
    reader=None
    try:
        reader=reader_factory(source,before_request=heartbeat)
        with timed('discovery_seconds'):
            entries=reader.projects(cursor)
        report['feed_pins']=len(entries)
        known=set(cursor['seen'])
        for entry_number,entry in enumerate(entries):
            # A previously collected Huaban preview must not suppress its real
            # detail image after upgrading the reader. Other sources keep keys.
            key_input=('huaban-detail-v1:' if source=='huaban' else '')+entry['source_url']
            key=hashlib.sha256(key_input.encode()).hexdigest()[:24]
            if key in known and entry['source_url']!=cursor.get('pending_url'):
                cursor['anchor']=entry['source_url'];continue
            report['fresh_pins']+=1
            with timed('detail_seconds'):
                project=reader.project(entry)
            candidates=project['images']
            fingerprint=hashlib.sha256(json.dumps([i['url'] for i in candidates]).encode()).hexdigest()
            # Recovery identity excludes only empirically verified expiring Zcool
            # parameters; exact download URLs and processing remain untouched.
            identities=[image_progress_identity(source,project['source_url'],i['url']) for i in candidates]
            same_project=cursor.get('pending_url')==project['source_url']
            confirmed=set(cursor.get('pending_confirmed',[])) if same_project else set()
            if same_project and 'pending_confirmed' not in cursor and cursor.get('pending_images_hash')==fingerprint:
                # Legacy positional progress is trustworthy only for the exact list.
                # Failed/skipped legacy entries must not become confirmed receipts.
                for i in range(min(cursor.get('pending_index',0),len(candidates))):
                    if hashlib.sha256(candidates[i]['url'].encode()).hexdigest() not in cursor.get('failures',{}):
                        confirmed.add(identities[i])
            cursor.update(pending_url=project['source_url'],pending_index=0,pending_images_hash=fingerprint,
                          pending_confirmed=sorted(confirmed))
            for index,candidate in enumerate(candidates):
                if identities[index] in confirmed:
                    cursor['pending_index']=index+1
                    continue
                if report['collected']>=maximum:
                    backlog=True
                    break
                if len(confirmed)>=100:
                    raise AgentFailure('project_progress_capacity_exceeded')
                heartbeat()
                failure_key=hashlib.sha256(candidate['url'].encode()).hexdigest()
                failures=cursor.setdefault('failures',{})
                if failures.get(failure_key,0)>=3:
                    report['status']='partial';report['error']='image_retry_exhausted'
                    cursor['pending_index']=index+1
                    continue
                try:
                    with timed('download_validation_seconds'):
                        data=reader.image(candidate)
                except SourceFailure as exc:
                    report['ingest_failed']+=1
                    report['error']=str(exc)
                    # A confirmed size limit cannot succeed by downloading the
                    # same image next hour. Record the skip and continue the
                    # bounded batch; network/access failures still stop it.
                    if str(exc)=='response_too_large':
                        failures[failure_key]=3
                        cursor['failures']=dict(list(failures.items())[-32:])
                        cursor['pending_index']=index+1
                        report['status']='partial'
                        continue
                    # Access/rule failures block the source, never become a skipped image.
                    if str(exc) in ('invalid_image','unsupported_image','response_too_large'):
                        failures[failure_key]=min(3,failures.get(failure_key,0)+1)
                        cursor['failures']=dict(list(failures.items())[-32:])
                    raise
                report['collected']+=1
                with timed('encode_seconds'):
                    encoded=base64.b64encode(data).decode('ascii')
                payload={**lease,'title':project['title'],'brand':'','description':project['description'],
                         'source_id':source,'source_url':project['source_url'],'project_id':project['project_id'],
                         'source_image_url':candidate['url'],'image_base64':encoded,
                         'collection_evidence':evidence(project,candidate,data),
                         'project_manifest':parsed_manifest(source,len(candidates))}
                try:
                    with timed('upload_seconds'):
                        result=client.post(source,'assets',payload)
                except AgentFailure:
                    report['ingest_failed']+=1
                    raise
                # Only a confirmed server receipt advances the image cursor.
                if not isinstance(result.get('id'),str) or type(result.get('created')) is not bool:
                    raise AgentFailure('import_protocol_error')
                duration=(result.get('collection_metrics') or {}).get('server_ingest_ms') if isinstance(result.get('collection_metrics'),dict) else None
                if type(duration) in (int,float) and math.isfinite(duration) and duration>=0:
                    metrics['server_ingest_seconds']=metrics.get('server_ingest_seconds',0.0)+duration/1000
                confirmed.add(identities[index])
                cursor['pending_confirmed']=sorted(confirmed)
                report['ingested']+=int(result['created'])
                failures.pop(failure_key,None)
                cursor['pending_index']=index+1
            if cursor['pending_index']<len(project['images']):
                break
            known.add(key);cursor['seen']=(cursor['seen']+[key])[-512:]
            cursor['anchor']=project['source_url']
            cursor.pop('pending_url',None);cursor.pop('pending_index',None);cursor.pop('pending_images_hash',None);cursor.pop('pending_confirmed',None)
            if report['collected']>=maximum:
                backlog=entry_number+1<len(entries)
                break
        else:
            exhausted=report['collected']==0
    except BrowserAdmissionError as exc:
        report.update(status='skipped',error=str(exc))
    except SourceFailure as exc:
        code=str(exc)
        report['status']='blocked' if code.startswith('robots_') or code in ('access_denied','challenge','identity_conflict') else ('partial' if report['ingested'] else 'failed')
        report['error']=code
    except AgentFailure as exc:
        report['status']='quota_exhausted' if str(exc)=='quota_exhausted' else ('partial' if report['ingested'] else 'failed')
        report['error']=str(exc)
    except Exception:
        report.update(status='failed',error='executor_failed')
    finally:
        if reader is not None:reader.close()
    cursor['cadence_v1']={'backlog':backlog and not report.get('error'),
                          'discovery_exhausted':exhausted and not report.get('error')}
    metrics['total_seconds']=max(0.0,time.monotonic()-started)
    for key,value in getattr(reader,'timings',{}).items():
        if key in ('render_seconds','download_seconds','validation_seconds') and type(value) in (int,float) and math.isfinite(value) and value>=0:
            metrics[key]=value
    for key,value in getattr(reader,'timing_counts',{}).items():
        if key in ('request_count','render_count','download_count') and type(value) is int and value>=0:
            metrics[key]=value
    if type(getattr(reader,'request_count',None)) is int:
        metrics['request_count']=reader.request_count
    report['metrics']={k:round(v,6) if type(v) is float else v for k,v in metrics.items()}
    report.update(duration_seconds=round(time.monotonic()-started,1),finished_at=datetime.now(timezone.utc).isoformat(),cursor=compact_cursor(cursor))
    # A failed report is surfaced. No success log is written for an unconfirmed run.
    outcome=client.post(source,'report',{**lease,**report})
    return {'source':source,'run_id':lease['run_id'],'metrics':report['metrics'],'status':report['status'],'error':report.get('error'),
            'collected':report['collected'],'client_confirmed_imports':report['ingested'],
            'report_confirmed':True,'server_run':{k:(outcome.get('last_run') or {}).get(k) for k in ('status','ingested','duplicates')}}


def record_behance_snapshot(client, project, lease, capture):
    """Record the observed page once receipts exist; only safe summaries enter runner logs."""
    from omnisignal.workbench.project_snapshots import MAX_CAPTURE_BYTES, MAX_CAPTURE_REQUEST_BYTES
    payload = {**lease, 'source_url': project['source_url'], **capture}
    if (len(capture['html'].encode()) > MAX_CAPTURE_BYTES or
            len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()) > MAX_CAPTURE_REQUEST_BYTES):
        return {'project_id': project['project_id'], 'reason': 'capture_size_limit'}
    ack = client.post('behance', 'source-snapshot', payload)
    if (not isinstance(ack.get('id'), str) or not re.fullmatch(r'ps_[0-9a-f]{64}', ack['id']) or
            ack.get('coverage_state') not in ('partial', 'snapshot_complete', 'truncated') or
            type(ack.get('acquired_count')) is not int or ack['acquired_count'] < 0):
        raise AgentFailure('snapshot_receipt_invalid')
    return {'project_id': project['project_id'], 'id': ack['id'],
            'coverage_state': ack['coverage_state'], 'acquired_count': ack['acquired_count']}


def run_source_v22(client, source, *, reader_factory=PublicReader, spool_path=None, max_images=5, retry_preupload=None, skip_image_denial=None, skip_denied_project=None):
    """One explicitly bounded source lease; persistent tasks own image progress.

    One reader owns discovery, robots, throttling and request accounting. It is
    only used by the main thread OR the single download thread, never both.
    Uploads may overlap downloads. No scheduler, model calls or protocol change.
    """
    from omnisignal.workbench.collector_pipeline import CollectorPipeline, HTTPGateway, GatewayError
    from omnisignal.workbench.collector_spool import Spool, confirmed_rejection
    from omnisignal.workbench.collection_tasks import ReceiptMismatch
    from omnisignal.workbench.project_quarantine import ProjectQuarantine, valid_proof
    if (type(max_images) is not int or max_images not in (5,20) or spool_path is None
            or not Path(spool_path).is_absolute()):
        raise AgentFailure('explicit_canary_spool_and_limit_required')
    if retry_preupload is not None and (not isinstance(retry_preupload,str) or not re.fullmatch('[a-f0-9]{32}',retry_preupload)):
        raise AgentFailure('invalid_preupload_retry_task')
    skip_task=skip_denied_project if skip_denied_project is not None else skip_image_denial
    skip_scope='project' if skip_denied_project is not None else 'image'
    if skip_task is not None and (source!='zcool' or retry_preupload is not None
            or skip_image_denial is not None and skip_denied_project is not None
            or not isinstance(skip_task,str) or not re.fullmatch('[a-f0-9]{32}',skip_task)):
        raise AgentFailure('invalid_preupload_skip_task')
    spool=Spool(spool_path)
    if skip_task is not None:
        with spool.db() as db:
            row=db.execute("SELECT candidate FROM jobs WHERE task_id=? AND source=? AND state='blocked' AND error='access_denied'",
                           (skip_task,source)).fetchone()
        if row is None:
            raise AgentFailure('skip_image_denial_not_found')
        candidate=json.loads(row['candidate'])
        image_url=candidate['image_candidate']['url']
        parsed=urlsplit(image_url)
        if (candidate['meta']['source_image_url'] != image_url or parsed.netloc != 'img.zcool.cn'
                or parsed.scheme != 'https' or not parsed.path.startswith('/community/')):
            raise AgentFailure('skip_image_denial_not_scoped')
    quarantine=ProjectQuarantine(spool) if source=='zcool' else None
    revisions=getattr(client,'control_revisions',None)
    if not isinstance(revisions,dict):
        revisions={};client.control_revisions=revisions
    prior_revision=revisions.get(source)
    claim=client.post(source,'claim',{'executor_id':'collector-v22','control_protocol':1,
        **({'control_revision':prior_revision} if type(prior_revision) is int else {})})
    revisions[source]=claim.get('control_revision')
    if not claim.get('should_run'):
        return {'source':source,'mode':'v22','status':'skipped','reason':claim.get('reason')}
    lease={k:claim.get(k) for k in ('run_id','lease_token')}
    if any(not isinstance(v,str) or not v for v in lease.values()):raise AgentFailure('invalid_lease')
    if type(claim.get('max_images')) is not int or not 1<=claim['max_images']<=20:raise AgentFailure('invalid_run_limit')
    maximum=min(max_images,claim['max_images'])
    remaining=claim.get('remaining')
    if type(remaining) is int and remaining>=0 and not claim.get('recovery_only'):maximum=min(maximum,remaining)
    cursor=cursor_state(claim.get('cursor'))
    report={'status':'ok','feed_pins':0,'fresh_pins':0,'collected':0,'ingested':0,'ingest_failed':0}
    metrics={k:0.0 for k in ('discovery_seconds','detail_seconds','download_validation_seconds','upload_seconds')}
    started=time.monotonic();windows={'download':[],'upload':[]};receipts={};reader=None
    admitted=0;backlog=False;diagnostic=None;browser_waiting=None;rejected={}
    holds={}
    snapshots=[]
    deferred=set()
    control_revision=claim.get('control_revision')
    def heartbeat():
        nonlocal control_revision
        state=client.post(source,'heartbeat',{**lease, **({'control_revision':control_revision} if type(control_revision) is int else {})})
        control_revision=state.get('control_revision')
        revisions[source]=control_revision
        if state.get('allow_new_work') is not True:raise AgentFailure('pipeline_paused')
        if state.get('remaining')==0:raise AgentFailure('quota_exhausted')
        if state.get('should_continue') is not True:raise AgentFailure('lease_stopped')
    @contextmanager
    def timed(key):
        begin=time.monotonic()
        try:yield
        finally:metrics[key]+=max(0,time.monotonic()-begin)
    class MeasuredGateway(HTTPGateway):
        def upload(self,*args,**kwargs):
            begin=time.monotonic()
            try:
                with timed('upload_seconds'):return super().upload(*args,**kwargs)
            finally:windows['upload'].append([begin-started,time.monotonic()-started])
    gateway=MeasuredGateway(client.client,lambda requested:lease if requested==source else {})
    def chunks(candidate):
        nonlocal browser_waiting,diagnostic
        begin=time.monotonic()
        try:
            with timed('download_validation_seconds'):
                # Recovery must check current page access rules, even when its
                # detail was observed by a previous process.
                reader.check(candidate['meta']['source_url'])
                data=reader.image(deepcopy(candidate['image_candidate']))
                report['collected']+=1
            yield data
        except AgentFailure:
            raise GatewayError('control_unavailable_or_paused') from None
        except BrowserAdmissionError as exc:
            browser_waiting=str(exc)
            pipeline.pause()  # stop admitting more work into the occupied lane
            # GatewayError keeps the spool pending and does not fail the task.
            # The existing task expiry/fenced claim performs later recovery.
            raise GatewayError('browser_waiting') from None
        except SourceFailure as exc:
            diagnostic=browser_diagnostic(exc) or diagnostic
            if str(exc) in ('access_denied','source_rate_limited','challenge','robots_denied'):
                pipeline.pause()
            raise
        finally:windows['download'].append([begin-started,time.monotonic()-started])
    pipeline=CollectorPipeline(spool,gateway,chunks,downloads=1,uploads=1,per_source=1,
                               allow_registration=not claim.get('recovery_only'))
    def rows():
        with spool.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM jobs WHERE source=? ORDER BY created',(source,))]
    def unresolved():
        return [row for row in rows() if row['task_id'] not in holds and row['task_id'] not in deferred
                and row['state']!='done' and not confirmed_rejection(row)]
    def defer_untouched_project_tasks():
        projects={h['project'] for h in holds.values() if h.get('disposition')=='operator_skip_project'}
        for row in rows():
            if row['state']!='pending' or row['sha'] is not None:
                continue
            project=json.loads(row['candidate'])['meta']['source_url']
            if project not in projects:
                continue
            task_id=row['task_id']
            outcome=gateway.outcome(source,task_id)
            if (outcome.get('task_id')==task_id and outcome.get('status')=='ready'
                    and type(outcome.get('generation')) is int and outcome['generation']==0
                    and outcome.get('ever_upload_started') is False and 'receipt' in outcome
                    and outcome['receipt'] is None):
                deferred.add(task_id)
            else:
                # A possibly started task keeps intake paused for reconciliation.
                raise AgentFailure('pipeline_recovery_pending')
    def rejected_identities(project_url):
        identities=set()
        for row in rows():
            held=holds.get(row['task_id'])
            if held and held['scope']=='image' and held['project']==project_url:
                identities.add(held['identity'])
            if not confirmed_rejection(row):continue
            candidate=json.loads(row['candidate'])
            if candidate['meta']['source_url']==project_url:
                identities.add(candidate['image_identity'])
        return identities
    def confirm(records):
        for row in records:
            if row['state']=='registering':
                continue  # No server task ID until the durable registration intent is bound.
            holds.pop(row['task_id'],None)
            outcome=gateway.outcome(source,row['task_id'])
            try:
                receipt=spool.confirm_import(row,outcome)
            except ReceiptMismatch as exc:
                raise AgentFailure(str(exc)) from exc
            if receipt is None:
                scope=skip_scope if row['task_id']==skip_task else None
                hold=spool.preupload_hold(source,row,outcome,skip_denial_scope=scope)
                if hold:
                    candidate=json.loads(row['candidate'])
                    holds[row['task_id']]={**hold,'project':candidate['meta']['source_url'],
                                           'identity':candidate['image_identity']}
                    continue
                if spool.reject(row['task_id'],outcome) and row['state']!='rejected':
                    rejected[row['task_id']]=row['error']
                continue
            receipts[row['task_id']]={'asset_id':receipt['asset_id'],'image_sha':receipt['image_sha'],
                                      'created':bool(receipt['created'])}
            candidate=json.loads(row['candidate'])
            if candidate['meta']['source_url']==cursor.get('pending_url'):
                confirmed=set(cursor.get('pending_confirmed',[]));confirmed.add(candidate['image_identity'])
                if len(confirmed)>100:raise AgentFailure('project_progress_capacity_exceeded')
                cursor['pending_confirmed']=sorted(confirmed)
    try:
        reader=reader_factory(source,before_request=heartbeat)
        capture_enabled = source == 'behance' and claim.get('supports_project_snapshot') is True
        if capture_enabled and isinstance(reader, PublicReader):
            reader.capture_project_snapshot = True
        if retry_preupload is not None:
            selected=next((r for r in rows() if r['task_id']==retry_preupload and r['state'] in ('blocked','pending','rejected')),None)
            if selected is None:raise AgentFailure('retry_spool_task_not_found')
            before=gateway.outcome(source,retry_preupload)
            recovered=gateway.task(source,'retry_preupload',{'task_id':retry_preupload,'expected_generation':before['generation']})
            if recovered.get('status')!='ready':raise AgentFailure('retry_not_ready')
            # Only this explicit request, after server history/generation checks,
            # revokes the local isolation proof. Ordinary runs never reopen it.
            with spool.db() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("UPDATE jobs SET state='pending',error=NULL,rejection=NULL,preupload_hold=NULL WHERE task_id=?",
                           (retry_preupload,))
        # Isolate only server-proven pre-upload refusals. Old servers
        # lacking upload-history evidence remain blocked; no task is retried.
        confirm([row for row in rows() if row['state']=='blocked'])
        if skip_task is not None and holds.get(skip_task,{}).get('disposition')!='operator_skip_'+skip_scope:
            raise AgentFailure('skip_image_denial_not_verified')
        defer_untouched_project_tasks()
        source_hold=next((h for h in holds.values() if h['scope']=='source'),None)
        if source_hold:
            # Reconcile receipts while source access is on hold, without new site requests.
            pipeline.pause()
        prior=unresolved()
        # Reconcile before any new page discovery; never hide an unresolved
        # upload behind a later failing website request.
        if prior:
            if not cursor.get('pending_url'):
                cursor.update(pending_url=json.loads(prior[0]['candidate'])['meta']['source_url'],pending_index=0,pending_confirmed=[])
            pipeline.run_once(sources={source},max_tasks=maximum,deferred_tasks=deferred)
            admitted+=min(len(prior),maximum)
        confirm([r for r in rows() if (r['state']!='done' and not confirmed_rejection(r)) or json.loads(r['candidate'])['meta']['source_url']==cursor.get('pending_url')])
        source_hold=next((h for h in holds.values() if h['scope']=='source'),None)
        if source_hold:raise AgentFailure('preupload_hold_'+source_hold['reason'])
        if unresolved():raise AgentFailure('pipeline_recovery_pending')
        if admitted<maximum and not claim.get('recovery_only'):
            if quarantine is not None:
                waiting=quarantine.waiting_failure()
                if waiting:raise SourceFailure(waiting)
            with timed('discovery_seconds'):entries=reader.projects(cursor)
            rechecks=set()
            if quarantine is not None:
                due=quarantine.due();rechecks={item['source_url'] for item in due}
                combined=due+entries
                entries=list({entry['source_url']:entry for entry in combined}.values())[:4]
            report['feed_pins']=len(entries)
            known=set(cursor['seen'])
            conflicts=[];control_url=None
            for number,entry in enumerate(entries):
                if any(h['scope']=='project' and h['project']==entry['source_url'] for h in holds.values()):
                    cursor['anchor']=entry['source_url']
                    if cursor.get('pending_url')==entry['source_url']:
                        for k in ('pending_url','pending_index','pending_images_hash','pending_confirmed'):cursor.pop(k,None)
                    continue
                key=hashlib.sha256((('huaban-detail-v1:' if source=='huaban' else '')+entry['source_url']).encode()).hexdigest()[:24]
                if key in known and entry['source_url']!=cursor.get('pending_url'):
                    if source=='zcool' and entry['source_url'] not in rechecks:
                        cursor['anchor']=entry['source_url']
                    continue
                if quarantine is not None and entry['source_url'] not in rechecks and quarantine.blocked(entry['source_url']):
                    # Discovery position may pass a persistently blocked item;
                    # successful seen/receipts never include that item.
                    cursor['anchor']=entry['source_url']
                    continue
                report['fresh_pins']+=1
                try:
                    with timed('detail_seconds'):project=reader.project(entry)
                except SourceFailure as exc:
                    proof=getattr(exc,'project_proof',None)
                    if quarantine is None or str(exc)!='identity_conflict' or not valid_proof(proof,entry['source_url']):
                        if quarantine is not None:quarantine.invalidate(entry['source_url'],str(exc))
                        raise
                    conflicts.append((entry['source_url'],proof,exc))
                    if control_url is not None:
                        quarantine.block(entry['source_url'],proof,control_url)
                        if entry['source_url'] not in rechecks:cursor['anchor']=entry['source_url']
                    continue
                if quarantine is not None:
                    # reader.project still performs the original strict native
                    # identity and canonical/OG validation before this point.
                    control_url=project['source_url']
                    quarantine.resolved(control_url)
                    for failed_url,proof,_ in conflicts:
                        quarantine.block(failed_url,proof,control_url)
                        if cursor.get('pending_url')==failed_url:
                            for k in ('pending_url','pending_index','pending_images_hash','pending_confirmed'):cursor.pop(k,None)
                candidates=project['images']
                ids=[image_progress_identity(source,project['source_url'],i['url']) for i in candidates]
                fingerprint=hashlib.sha256(json.dumps([i['url'] for i in candidates]).encode()).hexdigest()
                same=cursor.get('pending_url')==project['source_url']
                confirmed=set(cursor.get('pending_confirmed',[])) if same else set()
                terminal=rejected_identities(project['source_url'])
                if same and 'pending_confirmed' not in cursor and cursor.get('pending_images_hash')==fingerprint:
                    for i in range(min(cursor.get('pending_index',0),len(candidates))):
                        if hashlib.sha256(candidates[i]['url'].encode()).hexdigest() not in cursor.get('failures',{}):confirmed.add(ids[i])
                cursor.update(pending_url=project['source_url'],pending_index=0,
                              pending_images_hash=fingerprint,pending_confirmed=sorted(confirmed))
                registered=[]
                for i,candidate in enumerate(candidates):
                    if ids[i] in confirmed or ids[i] in terminal:continue
                    if admitted>=maximum:backlog=True;break
                    proof=evidence(project,candidate,b'');proof.pop('image_sha256')
                    meta={'title':project['title'],'brand':'','description':project['description'],
                          'source_id':source,'source_url':project['source_url'],'project_id':project['project_id'],
                          'source_image_url':candidate['url'],'collection_evidence':proof,
                          'project_manifest':parsed_manifest(source,len(candidates))}
                    task_id=pipeline.enqueue(source,meta=meta,image_identity=ids[i],image_candidate=candidate)
                    registered.append(task_id);admitted+=1
                if registered:
                    pipeline.run_once(sources={source},max_tasks=len(registered),deferred_tasks=deferred)
                    confirm([r for r in rows() if r['task_id'] in registered])
                    source_hold=next((h for h in holds.values() if h['scope']=='source'),None)
                    if source_hold:raise AgentFailure('preupload_hold_'+source_hold['reason'])
                    if any(h['scope']=='project' and h['project']==project['source_url'] for h in holds.values()):
                        backlog=True
                        break
                confirmed=set(cursor['pending_confirmed'])
                terminal=rejected_identities(project['source_url'])
                # Processed prefix includes proven refusal, but pending_confirmed
                # remains receipts only. No new server cursor field is needed.
                index=0
                while index<len(ids) and ids[index] in confirmed|terminal:index+=1
                cursor['pending_index']=index
                capture = project.pop('source_capture', None)
                if capture_enabled and capture and confirmed.intersection(ids):
                    snapshots.append(record_behance_snapshot(client, project, lease, capture))
                if index<len(ids):
                    backlog=True
                    if unresolved():raise AgentFailure('pipeline_recovery_pending')
                    break
                if not any(h['project']==project['source_url'] for h in holds.values()):
                    known.add(key);cursor['seen']=(cursor['seen']+[key])[-512:]
                if project['source_url'] not in rechecks:cursor['anchor']=project['source_url']
                for k in ('pending_url','pending_index','pending_images_hash','pending_confirmed'):cursor.pop(k,None)
                if admitted>=maximum:backlog=number+1<len(entries);break
            if conflicts and control_url is None:raise conflicts[0][2]
    except BrowserAdmissionError as exc:
        report.update(status='skipped',error=str(exc))
    except (SourceFailure,AgentFailure) as exc:
        diagnostic=browser_diagnostic(exc) or diagnostic
        code=browser_waiting or str(exc)
        report.update(status='skipped' if browser_waiting else ('blocked' if code.startswith(('robots_','preupload_hold_')) or code in ('access_denied','source_rate_limited','challenge','identity_conflict','pipeline_recovery_pending','receipt_mismatch') else 'failed'),error=code)
    except Exception as exc:
        diagnostic={'type':type(exc).__name__,'frames':[
            {'file':Path(frame.filename).name,'line':frame.lineno,'function':frame.name}
            for frame in traceback.extract_tb(exc.__traceback__)[-8:]]}
        report.update(status='failed',error='pipeline_executor_failed')
    finally:
        if reader is not None:reader.close()
    report['ingested']=sum(r['created'] for r in receipts.values())
    report['skipped']=len(rejected)
    cursor['cadence_v1']={'backlog':backlog and not report.get('error'),'discovery_exhausted':not admitted and not report.get('error')}
    metrics['total_seconds']=time.monotonic()-started
    for key,value in getattr(reader,'timings',{}).items():
        if key in ('render_seconds','download_seconds','validation_seconds'):metrics[key]=value
    if type(getattr(reader,'request_count',None)) is int:metrics['request_count']=reader.request_count
    if claim.get('supports_preupload_holds') is True:metrics['preupload_holds']=len(holds)
    report.update(metrics={k:round(v,6) if type(v) is float else v for k,v in metrics.items()},
                  duration_seconds=round(time.monotonic()-started,3),cursor=compact_cursor(cursor))
    try:
        outcome=client.post(source,'report',{**lease,**report, **({'control_revision':control_revision} if type(control_revision) is int else {})})
    except AgentFailure as exc:
        exc.result={'source':source,'mode':'v22','run_id':lease['run_id'],'status':report['status'],
                    'error':report.get('error'),'diagnostic':diagnostic,'registered_or_recovered':admitted,
                    'receipts':receipts,'spool_states':spool.counts(),'metrics':report['metrics'],
                    'terminal_rejected':rejected,
                    'project_blocks':quarantine.records() if quarantine is not None else [],
                    'stage_windows':windows,'report_confirmed':False,'report_error':str(exc)}
        raise
    return {'source':source,'mode':'v22','run_id':lease['run_id'],'status':report['status'],'error':report.get('error'),
            'diagnostic':diagnostic, 'source_snapshots':snapshots,
            'registered_or_recovered':admitted,'receipts':receipts,'spool_states':spool.counts(),
            'terminal_rejected':rejected, 'preupload_holds':{k:v['reason'] for k,v in holds.items()},
            'project_blocks':quarantine.records() if quarantine is not None else [],
            'metrics':report['metrics'],'stage_windows':windows,'report_confirmed':True,
            'server_run':{k:(outcome.get('last_run') or {}).get(k) for k in ('status','ingested','duplicates')}}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base',default=os.getenv('OMNI_BASE','http://127.0.0.1:18503'))
    p.add_argument('--credentials',type=Path,default=Path.home()/'.omnisignal'/'huaban-collector.env')
    p.add_argument('--sources',nargs='+',choices=SOURCES,default=list(SOURCES))
    p.add_argument('--once',action='store_true')
    p.add_argument('--poll-seconds',type=int,default=60)
    p.add_argument('--mode',choices=('legacy','v22'),default='legacy')
    p.add_argument('--continuous-v22',action='store_true',help='Explicit supervised V2.2 loop after source canary acceptance')
    p.add_argument('--spool',type=Path)
    p.add_argument('--max-images',type=int,choices=(5,20),default=5)
    p.add_argument('--retry-preupload',help='Explicit task ID; only a server-proven pre-upload failure is eligible')
    p.add_argument('--skip-image-denial',help='Isolate one server-proven historical Zcool CDN image refusal')
    p.add_argument('--skip-denied-project',help='Isolate one operator-verified Zcool project with CDN refusals')
    args=p.parse_args(argv)
    if args.continuous_v22 and (args.mode!='v22' or args.once or args.retry_preupload):
        p.error('continuous-v22 requires v22 without once or explicit retry')
    if args.mode=='v22' and (not (args.once or args.continuous_v22) or len(args.sources)!=1 or args.spool is None or not args.spool.is_absolute()):
        p.error('v22 requires explicit once/continuous-v22, exactly one source, and absolute --spool')
    if args.retry_preupload and args.mode!='v22':p.error('retry-preupload requires v22')
    if (args.skip_image_denial is not None or args.skip_denied_project is not None) and (
            args.mode!='v22' or not args.once or args.retry_preupload):
        p.error('skipping a denial requires one V2.2 run without explicit retry')
    if not 15<=args.poll_seconds<=3600:
        p.error('poll-seconds must be 15..3600')
    control_revisions={}
    while True:
        client=None;failed=False
        try:
            client=WorkbenchClient(args.base,args.credentials)
            client.control_revisions=control_revisions
            client.login()
            for source in args.sources:
                try:
                    result=run_source(client,source,mode=args.mode,spool_path=args.spool,max_images=args.max_images,
                                      retry_preupload=args.retry_preupload,skip_image_denial=args.skip_image_denial,
                                      skip_denied_project=args.skip_denied_project)
                    failed=failed or result.get('status') in ('failed','blocked','partial')
                except AgentFailure as exc:
                    failed=True;result=getattr(exc,'result',{'source':source,'status':'failed','error':str(exc),'report_confirmed':False})
                print(json.dumps(result,ensure_ascii=False),flush=True)
        except AgentFailure as exc:
            failed=True;print(json.dumps({'status':'failed','error':str(exc)}),flush=True)
        finally:
            if client:client.close()
        if args.once:return 2 if failed else 0
        time.sleep(args.poll_seconds)


if __name__=='__main__':
    raise SystemExit(main())
