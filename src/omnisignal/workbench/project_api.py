"""Additive authenticated project and optional task-kernel endpoints."""
from datetime import datetime,timezone
from fastapi import Depends,HTTPException,Query,Request
from starlette.concurrency import run_in_threadpool
from . import auth,project_cases,project_monitor,case_qualification,local_agent,collection_tasks
from .store import require


def install(app, store, policy_loader):
    from .app import BASE,body
    def policy():
        value=policy_loader()
        return value.get('publication_authorized') if value else None

    @app.get(BASE+'/projects/summary')
    def summary(day:str|None=Query(None,max_length=10),identity=Depends(auth.principal)):
        return project_monitor.summary(store,day,policy=policy())

    @app.get(BASE+'/projects')
    def projects(page:int=Query(1,ge=1,le=10000),identity=Depends(auth.principal)):
        current_policy=policy()
        with store.db() as db:
            db.execute('BEGIN')
            rows=project_cases.list_cases(db,limit=20,offset=(page-1)*20)
            return {'items':[project_monitor.public_case(store,db,r['id'],policy=current_policy) for r in rows],
                    'total':db.execute('SELECT count(*) FROM project_cases').fetchone()[0],'page':page,'page_size':20}

    @app.get(BASE+'/projects/{case_id}')
    def project(case_id:str,identity=Depends(auth.principal)):
        with store.db() as db:
            db.execute('BEGIN')
            return project_monitor.public_case(store,db,case_id,policy=policy())

    @app.post(BASE+'/projects/{case_id}/roles')
    async def roles(case_id:str,request:Request,identity=Depends(auth.operator)):
        data=await body(request,16000)
        require(set(data)=={'expected_revision','roles'},'invalid_project_roles_request')
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            result=project_cases.set_roles(db,case_id,data['expected_revision'],data['roles'],at=datetime.fromtimestamp(store.clock(),timezone.utc).isoformat())
            store.audit(db,case_id,identity['actor'],'project_roles_updated',{'revision':result['revision']})
            return result

    @app.post(BASE+'/projects/{case_id}/evaluate')
    async def evaluate(case_id:str,request:Request,identity=Depends(auth.operator)):
        data=await body(request,4096)
        require(set(data)=={'expected_revision'},'invalid_project_evaluation_request')
        result=await run_in_threadpool(case_qualification.evaluate,store,case_id,data['expected_revision'],identity['actor'],policy=policy())
        return {key:result[key] for key in ('case_id','project_revision','qualified','scope','rule_version','gates','claims','release','historical_only')}

    @app.post(BASE+'/projects/{case_id}/source-snapshot')
    async def source_snapshot(case_id:str,request:Request,identity=Depends(auth.operator)):
        from .project_snapshots import MAX_CAPTURE_REQUEST_BYTES, register
        data=await body(request,MAX_CAPTURE_REQUEST_BYTES)
        require(set(data) - {'roles'} == {'expected_revision','source_url','html','http_status'},'invalid_project_snapshot_request')
        return await run_in_threadpool(register,store,case_id,data['expected_revision'],data['source_url'],data['html'],data['http_status'],identity['actor'],roles=data.get('roles'))

    @app.post(BASE+'/local-agent/{source}/source-snapshot')
    async def collected_snapshot(source:str,request:Request,identity=Depends(auth.operator)):
        from .project_snapshots import MAX_CAPTURE_REQUEST_BYTES, register_leased_capture
        if source not in local_agent.SOURCES: raise HTTPException(404,'未知来源')
        data=await body(request,MAX_CAPTURE_REQUEST_BYTES)
        require(set(data)=={'run_id','lease_token','source_url','html','http_status'},'invalid_project_snapshot_request')
        snapshot=await run_in_threadpool(register_leased_capture,store,data,identity['actor'],source)
        return {'id':snapshot['id'],'coverage_state':snapshot['manifest']['coverage_state'],
                'acquired_count':snapshot['acquired_count']}

    @app.post(BASE+'/local-agent/{source}/tasks/{action}')
    async def task_action(source:str,action:str,request:Request,identity=Depends(auth.operator)):
        if source not in local_agent.SOURCES or action not in {'register','claim','checkpoint','reconcile','retry_preupload'}:
            raise HTTPException(404,'未支持的图片任务操作')
        data=await body(request,16000)
        require(set(data)=={'run_id','lease_token','args'} and isinstance(data['args'],dict),'invalid_task_request')
        owner={'kind':'source_lease','source_id':source,'run_id':data['run_id'],'actor':identity['actor']}
        allowed={'register':{'project_id','image_identity','identity_version','content_version'},
                 'claim':{'task_id','expected_generation','ttl_seconds'},
                 'checkpoint':{'context','stage','image_sha','byte_count'},
                 'reconcile':{'task_id','expected_generation'},'retry_preupload':{'task_id','expected_generation'}}
        required={'register':{'project_id','image_identity'},
                  'claim':{'task_id','expected_generation'},
                  'checkpoint':{'context','stage'},
                  'reconcile':{'task_id','expected_generation'},'retry_preupload':{'task_id','expected_generation'}}
        require(required[action]<=set(data['args'])<=allowed[action],'invalid_task_arguments')
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            local_agent.validate_lease(store,db,source,data,identity['actor'])
            if action=='claim':
                from .quota_admission import check_claim
                collection_tasks.get_task(db,data['args']['task_id'],owner)
                check_claim(store,db,source,data['args']['task_id'])
            args=dict(data['args'])
            if action=='reconcile':
                from omnisignal.knowledge.resource_control import image_work_memory_block
                args['reopen']=image_work_memory_block(store.root) is None
            if action in {'claim','reconcile','retry_preupload'}:
                return getattr(collection_tasks,action)(db,args.pop('task_id'),owner,at=store.clock(),**args)
            if action=='checkpoint':
                return collection_tasks.checkpoint(db,args.pop('context'),owner,at=store.clock(),**args)
            return collection_tasks.register(db,owner,at=store.clock(),**args)

    @app.get(BASE+'/local-agent/{source}/tasks/{task_id}')
    def task_outcome(source:str,task_id:str,run_id:str=Query(...,max_length=128),identity=Depends(auth.operator)):
        if source not in local_agent.SOURCES:raise HTTPException(404,'未支持的图片来源')
        owner={'kind':'source_lease','source_id':source,'run_id':run_id,'actor':identity['actor']}
        with store.db() as db:
            return collection_tasks.outcome(db,task_id,owner)
