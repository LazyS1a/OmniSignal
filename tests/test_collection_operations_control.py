from test_source_agent_v22 import env, enable, Client, Reader, run
from omnisignal.workbench.pipeline_control import PipelineControl
from omnisignal.workbench import local_agent


def pause(store):
    return PipelineControl(store).update({'collection': True}, 0, 'admin', 'test pause')


def test_paused_old_agent_cannot_claim(env):
    app, client, clock = env
    enable(client)
    pause(app.state.store)
    result = local_agent.claim(app.state.store, 'behance', {}, 'admin')
    assert result['should_run'] is False
    assert result['reason'] == 'pipeline_paused'
    assert result['active_run'] is None


def test_paused_upgraded_agent_only_recovers_without_discovery(env, tmp_path):
    app, client, clock = env
    enable(client)
    pause(app.state.store)
    Reader.downloads = []
    Reader.instances = []
    result = run(env, tmp_path)
    assert result['receipts'] == {}
    assert Reader.downloads == []
    assert all(reader.request_count == 0 for reader in Reader.instances)
    assert result['report_confirmed']


def test_pause_heartbeat_denies_new_work_keeps_live_lease(env):
    app, client, clock = env
    store = app.state.store
    enable(client)
    claim = local_agent.claim(store, 'behance', {'executor_id': 'collector-v22', 'control_protocol': 1}, 'admin')
    pause(store)
    lease = {key: claim[key] for key in ('run_id', 'lease_token')}
    state = local_agent.heartbeat(store, 'behance', lease, 'admin')
    assert not state['allow_new_work']
    assert not state['should_continue']
    assert local_agent.read(store, 'behance')['active_run']['run_id'] == claim['run_id']
    result = local_agent.report(store, 'behance', {**lease, 'status': 'skipped'}, 'admin')
    assert result['active_run'] is None


def test_pause_during_download_finishes_receipt_but_no_second_download(env, tmp_path, monkeypatch):
    app, client, clock = env
    enable(client)
    Reader.downloads = []
    Reader.fail_image = None
    Reader.fail_discovery = False
    original = Reader.image
    def image_then_pause(self, candidate):
        data = original(self, candidate)
        pause(app.state.store)
        return data
    monkeypatch.setattr(Reader, 'image', image_then_pause)
    result = run(env, tmp_path)
    assert len(Reader.downloads) == 1
    assert len(result['receipts']) == 1
    assert result['report_confirmed']
    with app.state.store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1


def test_paused_recovery_reconciles_lost_report_without_network(env, tmp_path, monkeypatch):
    import pytest
    from test_source_agent_v22 import agent
    app, client, clock = env
    enable(client)
    Reader.downloads = []
    Reader.fail_image = None
    Reader.fail_discovery = False
    original = Client.post
    def lost(self, source, action, body):
        if action == 'report':
            raise agent.AgentFailure('report_response_unknown')
        return original(self, source, action, body)
    monkeypatch.setattr(Client, 'post', lost)
    with pytest.raises(agent.AgentFailure):
        run(env, tmp_path)
    before = list(Reader.downloads)
    pause(app.state.store)
    clock[0] += 601
    monkeypatch.setattr(Client, 'post', original)
    result = run(env, tmp_path)
    assert result['report_confirmed']
    assert Reader.downloads == before
    assert result['server_run']['ingested'] == 0


def test_corrupt_control_preserves_heartbeat_and_finish(env):
    app, client, clock = env
    store = app.state.store
    enable(client)
    claim = local_agent.claim(store, 'behance', {}, 'admin')
    lease = {key: claim[key] for key in ('run_id', 'lease_token')}
    with store.db() as db:
        db.execute("INSERT INTO meta(key,value) VALUES('pipeline_control_v1','invalid-json')")
    heartbeat = local_agent.heartbeat(store, 'behance', {**lease, 'control_revision': 0}, 'admin')
    assert heartbeat['control_revision'] is None
    assert not heartbeat['should_continue']
    result = local_agent.report(store, 'behance', {**lease, 'status': 'skipped', 'control_revision': 0}, 'admin')
    assert result['active_run'] is None
    assert result['last_run']['status'] == 'skipped'


def test_idle_real_api_ack_new_client_confirms_pause(env, tmp_path):
    from test_source_agent_v22 import agent
    app, client, clock = env
    store = app.state.store
    pause(store)
    control = PipelineControl(store)
    for component in ('cloud', 'huaban', 'zcool'):
        control.observe('collection', component, 0)
    revisions = {}
    first = Client(client)
    first.control_revisions = revisions
    assert agent.run_source_v22(first, 'behance', spool_path=tmp_path/'spool')['reason'] == 'disabled'
    assert control.snapshot()['runtime']['collection']['state'] == 'pausing'
    second = Client(client)
    second.control_revisions = revisions
    assert agent.run_source_v22(second, 'behance', spool_path=tmp_path/'spool')['reason'] == 'disabled'
    assert control.snapshot()['runtime']['collection']['state'] == 'paused'
