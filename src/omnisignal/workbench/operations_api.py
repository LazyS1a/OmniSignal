"""Authenticated control surface; task/quota records remain owned by workers."""
from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

from . import auth
from .pipeline_control import PipelineControl
from .store import require


def install(app, store, editorial, read_body):
    control = PipelineControl(store)

    def status():
        from omnisignal.knowledge.resource_control import snapshot
        result = control.snapshot()
        result['resources'] = snapshot(store.root)
        result['events'] = [{**event, **event.get('details', {})} for event in result['events']]
        try:
            policy = editorial.configuration()
            result['release_policy'] = {
                'enabled': bool(policy and policy.get('enabled')),
                'auto_publish': bool(policy and policy.get('auto_publish')),
            }
        except (ValueError, OSError, TypeError):
            result['release_policy'] = {'enabled': None, 'auto_publish': None}
        result['limits_note'] = '控制开关不改变原有每日额度、模型并发、来源计划和发布用途规则。'
        result['recovery_note'] = '暂停停止新任务；已发起请求、结果保存、上传回执与签名恢复继续收尾。'
        return result

    @app.get('/workbench/api/operations')
    def get_operations(identity=Depends(auth.principal)):
        return status()

    @app.put('/workbench/api/operations')
    async def put_operations(request: Request, identity=Depends(auth.admin)):
        data = await read_body(request, 4096)
        require(set(data) == {'changes', 'expected_revision', 'reason'}, '运行控制参数无效')
        control.update(data['changes'], data['expected_revision'], identity['actor'], data['reason'])
        return status()

    @app.get('/workbench/api/operations/resource-manager')
    def resource_status(identity=Depends(auth.principal)):
        from .resource_execution import snapshot
        return snapshot(store)

    @app.put('/workbench/api/operations/resource-manager')
    async def resource_update(request: Request, identity=Depends(auth.admin)):
        from .resource_manager import ResourceManager
        data = await read_body(request, 4096)
        require(set(data) <= {'changes', 'expected_revision', 'reason', 'maintenance_id'}
                and {'changes', 'expected_revision', 'reason'} <= set(data), '资源控制参数无效')
        ResourceManager(store).update(data['changes'], data['expected_revision'], identity['actor'],
            data['reason'], maintenance_id=data.get('maintenance_id'))
        return resource_status(identity)

    @app.get('/workbench/api/operations/publication-pilots/{pilot_id}')
    async def publication_pilot_status(pilot_id: str, identity=Depends(auth.admin)):
        from .publication_pilot import status as pilot_status
        return await run_in_threadpool(pilot_status, store, pilot_id)

    @app.post('/workbench/api/operations/publication-pilots/{pilot_id}')
    async def publication_pilot_run(pilot_id: str, request: Request, identity=Depends(auth.admin)):
        from .publication_pilot import run_pilot
        data = await read_body(request, 4096)
        require(set(data) == {'asset_ids', 'expected_revisions', 'reason'}, '发布试点参数无效')
        return await run_in_threadpool(run_pilot, store, editorial, pilot_id,
            data['asset_ids'], data['expected_revisions'], identity['actor'], data['reason'])
