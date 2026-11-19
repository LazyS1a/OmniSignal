"""Read-only project production view; unknown supply/acceptance stays unknown."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json

from .store import require
from . import case_qualification, project_cases
from .project_identity import SOURCES


def summary(store, day=None, *, policy=None):
    local=timezone(timedelta(hours=8))
    day=day or datetime.fromtimestamp(store.clock(),local).date().isoformat()
    try:
        start=datetime.strptime(day,'%Y-%m-%d').replace(tzinfo=local)
        require(start.date().isoformat()==day,'invalid_project_report_day')
    except (ValueError,TypeError):
        raise ValueError('invalid_project_report_day') from None
    end=start+timedelta(days=1)
    lo,hi=start.isoformat(),end.isoformat()
    with store.db() as db:
        db.execute('BEGIN')
        assets=[dict(r) for r in db.execute('SELECT id,document,created_at FROM assets')]
        inventory={r['id']:json.loads(r['document']) for r in assets}
        newids={r['id'] for r in db.execute('SELECT id FROM assets WHERE julianday(created_at)>=julianday(?) AND julianday(created_at)<julianday(?)',(lo,hi))}
        # Match acquisition.progress_in_transaction exactly: first retained
        # occurrence across ALL sources, then apply the requested day and
        # collector provenance. Filtering the day/source before ROW_NUMBER
        # incorrectly calls yesterday's content new after another import.
        first_content=db.execute('''WITH first_content AS (
            SELECT id,document,created_at,ROW_NUMBER() OVER (
                PARTITION BY json_extract(document,'$.sha256')
                ORDER BY julianday(created_at),id) AS content_order FROM assets
            WHERE json_extract(document,'$.sha256') IS NOT NULL)
            SELECT a.id,json_extract(a.document,'$.sha256') AS sha,
                json_extract(a.document,'$.source_id') AS source FROM first_content a
            WHERE a.content_order=1
            AND julianday(a.created_at)>=julianday(?) AND julianday(a.created_at)<julianday(?)
            AND (EXISTS(SELECT 1 FROM audit x WHERE x.entity=a.id AND x.actor='collector' AND x.action='import')
                 OR json_extract(a.document,'$.source_id') IN ('huaban','zcool','behance'))
            ''',(lo,hi)).fetchall()
        source_new=Counter(row['source'] for row in first_content)
        source_rows=[]
        for source in sorted(SOURCES):
            items=[a for aid,a in inventory.items() if aid in newids and a.get('source_id')==source]
            project_rows=db.execute('SELECT id,descriptor FROM project_source_projects WHERE source_id=?',(source,)).fetchall()
            ids=[r['id'] for r in db.execute('SELECT c.id FROM project_cases c JOIN project_source_projects s ON s.id=c.source_project_id WHERE s.source_id=?',(source,))]
            cases=[project_cases.get_case(db,cid) for cid in ids]
            manifests=Counter((c['source_snapshot']['manifest'] if c.get('source_snapshot') else c['source_project']['manifest'])['coverage_state'] for c in cases)
            statuses=Counter(case_qualification.state(db,cid,store=store,policy=policy)['status'] for cid in ids)
            linked=sum(bool(db.execute('''SELECT 1 FROM project_occurrences o JOIN project_observations v ON v.id=o.observation_id
                JOIN project_source_projects p ON p.id=v.source_project_id WHERE p.source_id=? AND o.asset_id=? LIMIT 1''',(source,a['id'])).fetchone()) for a in items)
            # Old cloud duplicate calls are not persisted; never present local receipts as seven-source total.
            receipts=db.execute('''SELECT created,count(*) n FROM local_collection_imports WHERE source_id=?
                AND julianday(at)>=julianday(?) AND julianday(at)<julianday(?) GROUP BY created''',(source,lo,hi)).fetchall()
            receipt_counts={int(r['created']):r['n'] for r in receipts}
            first=db.execute('''SELECT count(*) FROM case_qualification_events e JOIN project_cases c ON c.id=e.case_id
                JOIN project_source_projects s ON s.id=c.source_project_id WHERE s.source_id=? AND e.event_type='first_qualified'
                AND julianday(e.occurred_at)>=julianday(?) AND julianday(e.occurred_at)<julianday(?)''',(source,lo,hi)).fetchone()[0]
            source_rows.append({'source_id':source,'new_unique_images':source_new[source],
                'new_asset_records':len(items),
                'retained_entry_groups_touched':len({a.get('project_id') for a in items if a.get('project_id')}),
                'source_project_records':len(project_rows),'confirmed_source_projects':sum(json.loads(p['descriptor'])['identity_status']=='verified' and json.loads(p['descriptor'])['item_kind']=='project' for p in project_rows),
                'linked_new_images':linked,'relationship_save_rate':linked/len(items) if items else None,
                'duplicate_import_receipts':receipt_counts.get(0,0) if source in ('zcool','huaban','behance') else None,
                'discovered_projects':None,'discovered_images':None,'manifest_states':dict(manifests),
                'qualification_states':dict(statuses),'first_qualified_events':first,'backlog_age_seconds':None})
        unlinked=db.execute('SELECT count(*) FROM assets a WHERE NOT EXISTS(SELECT 1 FROM project_case_members m WHERE m.asset_id=a.id)').fetchone()[0]
        return {'day':day,'timezone':'Asia/Shanghai','window':{'start':lo,'end_exclusive':hi},'metric_version':'case-foundation-1',
                'new_unique_images':sum(source_new[source] for source in SOURCES),
                'new_unique_images_basis':'new_to_library_distinct_content',
                'new_asset_records':sum(r['new_asset_records'] for r in source_rows),
                'relationship_save_rate_basis':'retained_asset_records_created_in_window',
                'source_entry_groups_touched':sum(r['retained_entry_groups_touched'] for r in source_rows),
                'independent_design_projects':None,'effective_cases':None,
                'first_qualified_events':sum(r['first_qualified_events'] for r in source_rows),
                'source_project_records':sum(r['source_project_records'] for r in source_rows),
                'unlinked_asset_records':unlinked,'sources':source_rows,
                'limitations':['独立项目尚无跨来源别名核验，不能将来源条目直接计为全局独立项目。',
                    '新增唯一图与采集账本一致：全库首次保留SHA、指定日、采集来源依据；条目组与关系保存率按当日资产记录，口径分别展示。',
                    '首次资格事件是已验证计数；缺失项目关系和未核验记录不当成零。',
                    '资格状态为最近一次核验；新图按本日，项目库存/资格按当前记录，不能直接相除作为同批通过率。',
                    '发现量、云端重复次数、积压年龄缺少完整事件台账时显示未知。']}


def public_case(store, db, case_id, *, policy=None):
    case=project_cases.get_case(db,case_id)
    case['qualification']=case_qualification.state(db,case_id,store=store,policy=policy)
    for member in case['members']:
        row=db.execute('SELECT document FROM assets WHERE id=?',(member['asset_id'],)).fetchone()
        member['title']=json.loads(row['document']).get('title','') if row else '素材已缺失'
        member['thumbnail_url']='/workbench/api/assets/'+member['asset_id']+'/thumbnail'
    return case
