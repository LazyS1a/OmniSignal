"""Repair only a proven permission-era document revision drift; no model calls.

Requires an immutable, consistent pre-change backup and a reviewed plan digest.
Historical job state/content remain intact; proven revision bindings prevent retries.
"""
import argparse,hashlib,json,sqlite3
from pathlib import Path
from datetime import datetime,timezone

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def require(ok,code):
    if not ok:raise ValueError(code)

def inspect(db,baseline,root,ids):
    items=[]
    for asset_id in ids:
        row=db.execute('SELECT * FROM assets WHERE id=?',(asset_id,)).fetchone()
        old=baseline.execute('SELECT * FROM assets WHERE id=?',(asset_id,)).fetchone()
        require(row is not None and old is not None,'missing_baseline')
        a=json.loads(row['document']);b=json.loads(old['document'])
        require(a['id']==b['id']==row['id']==old['id'],'identity_changed')
        require(row['revision']==old['revision']+1 and old['revision']==b['revision']==a['revision'],'not_exact_revision_drift')
        require(row['status']==old['status']==a['status']==b['status']=='pending','status_changed')
        require(not a.get('reviewed_analysis') and not a.get('reviewed_taxonomy') and a.get('publication_status') not in ('published','withdrawn'),'review_exists')
        require(not db.execute('SELECT 1 FROM publication_target_deliveries WHERE asset_id=?',(asset_id,)).fetchone(),'delivery_exists')
        allowed={'permissions','permission_note','analysis_job_id','analysis_status'}
        require(all(a.get(k)==b.get(k) for k in (set(a)|set(b))-allowed),'editorial_changed')
        prior=[dict(x) for x in baseline.execute('SELECT * FROM audit WHERE entity=? ORDER BY id',(asset_id,))]
        current=[dict(x) for x in db.execute('SELECT * FROM audit WHERE entity=? ORDER BY id',(asset_id,))]
        require(bool(prior) and current[:len(prior)]==prior,'audit_prefix_changed')
        tail=current[len(prior):]
        require(all(x['action'] in ('analysis_permission_granted','analysis_enqueue','analysis_failed') for x in tail),'unexpected_audit')
        grants=[json.loads(x['details']) for x in tail if x['action']=='analysis_permission_granted']
        require(len(grants)==1 and grants[0]['before']==b['permissions'] and grants[0]['after']==a['permissions'],'permission_evidence_missing')
        require(a['permissions'].get('analysis')=='allowed' and a['permissions'].get('display')==b['permissions'].get('display') and a['permissions'].get('export')==b['permissions'].get('export'),'other_permission_changed')
        job=db.execute('SELECT * FROM analysis_jobs WHERE id=?',(a.get('analysis_job_id'),)).fetchone()
        require(job is not None and job['asset_id']==asset_id and job['revision']==a['revision'] and job['status']=='failed','not_failed_bound_job')
        require(all(job[k] is None for k in ('asset_revision','input_binding','projection_evidence')),'already_bound_job')
        key=json.dumps([asset_id,job['revision'],a['sha256'],job['provider']],ensure_ascii=False,separators=(',',':'))
        require(hashlib.sha256(key.encode()).hexdigest()==job['cache_key'],'job_identity_changed')
        require(a.get('analysis_status') in ('not_analyzed','analyzing') and not a.get('analysis_suggestion'),'analysis_state_changed')
        require(db.execute('SELECT count(*) FROM analysis_jobs WHERE asset_id=?',(asset_id,)).fetchone()[0]==1,'other_jobs_exist')
        enqueues=[json.loads(x['details']) for x in tail if x['action']=='analysis_enqueue']
        require(len(enqueues)==1 and enqueues[0].get('job_id')==job['id'] and enqueues[0].get('revision')==job['revision'],'enqueue_evidence_missing')
        from omnisignal.workbench.image_storage import image_path
        image=image_path(root/'images',a['image_file'])
        require(image.is_file() and not image.is_symlink() and image.stat().st_size<=10*1024*1024,'image_unavailable')
        require(hashlib.sha256(image.read_bytes()).hexdigest()==a['sha256']==b['sha256'],'image_changed')
        items.append({'asset_id':asset_id,'from_revision':a['revision'],'to_revision':row['revision'],
                      'from_analysis_status':a.get('analysis_status'),'to_analysis_status':'not_analyzed',
                      'document_sha256':hashlib.sha256(row['document'].encode()).hexdigest(),
                      'job_sha256':digest(dict(job)),'audit_sha256':digest(current)})
    return items

def repair(root,baseline_path,ids,*,apply=False,expected=None,backup=None):
    root=Path(root).resolve();baseline_path=Path(baseline_path).resolve();path=root/'workbench.sqlite3'
    require(bool(ids) and len(ids)==len(set(ids)) and len(ids)<=50,'invalid_selection')
    require(path!=baseline_path and baseline_path.is_file() and not baseline_path.is_symlink(),'invalid_baseline')
    before=sqlite3.connect(baseline_path.as_uri()+'?mode=ro&immutable=1',uri=True);before.row_factory=sqlite3.Row
    db=sqlite3.connect(path.as_uri()+('?mode=rw' if apply else '?mode=ro'),uri=True,timeout=20);db.row_factory=sqlite3.Row
    try:
        if apply:
            require(backup is not None and expected is not None,'reviewed_plan_required')
            target=Path(backup).resolve();require(not target.exists() and target!=path,'new_backup_required')
            with sqlite3.connect(target) as out:
                db.backup(out);require(out.execute('PRAGMA quick_check').fetchone()[0]=='ok','invalid_backup')
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        items=inspect(db,before,root,ids)
        plan={'baseline_sha256':hashlib.sha256(baseline_path.read_bytes()).hexdigest(),'items':items}
        fingerprint=digest(plan)
        if apply:
            require(fingerprint==expected,'plan_changed')
            for item in items:
                row=db.execute('SELECT document FROM assets WHERE id=?',(item['asset_id'],)).fetchone();a=json.loads(row[0]);a['revision']=item['to_revision'];a['analysis_status']='not_analyzed'
                db.execute('UPDATE assets SET document=? WHERE id=?',(json.dumps(a,ensure_ascii=False,separators=(',',':')),item['asset_id']))
                proof={'source_revision':item['from_revision'],'asset_revision':item['to_revision'],'evidence_sha256':digest(item),'plan_sha256':fingerprint,'baseline_sha256':plan['baseline_sha256']}
                projections={'analysis_status','analysis_job_id','analysis_suggestion','analysis_suggestion_revision'}
                binding=digest({k:v for k,v in a.items() if k not in projections})
                # Bind the existing failed job to the repaired projection so the
                # daily planner still requires explicit retry; no job is enqueued.
                db.execute('UPDATE analysis_jobs SET asset_revision=?,input_binding=?,projection_evidence=? WHERE id=?',(item['to_revision'],binding,json.dumps(proof),a['analysis_job_id']))
                db.execute('INSERT INTO audit(entity,actor,action,at,details) VALUES(?,?,?,?,?)',(item['asset_id'],'maintenance:legacy-revision','legacy_document_revision_repaired',datetime.now(timezone.utc).isoformat(),json.dumps({**item,'plan_sha256':fingerprint,'provider_calls':0})))
            db.commit()
        else:db.rollback()
        return {**plan,'plan_sha256':fingerprint,'applied':apply,'provider_calls':0,'count':len(items)}
    finally:db.close();before.close()

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',required=True);p.add_argument('--baseline',required=True);p.add_argument('--ids',required=True);p.add_argument('--apply',action='store_true');p.add_argument('--expected');p.add_argument('--backup')
    a=p.parse_args()
    try:print(json.dumps(repair(a.root,a.baseline,json.loads(Path(a.ids).read_text()),apply=a.apply,expected=a.expected,backup=a.backup)))
    except ValueError as e:print(json.dumps({'applied':False,'error':str(e)}));raise SystemExit(2)
