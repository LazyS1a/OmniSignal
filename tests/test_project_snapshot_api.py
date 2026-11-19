from test_project_foundation_integration import env,BASE
from test_project_snapshots import add
from test_source_completeness import PAGE,wrapper,document


def request_data(case):
    return {'expected_revision':case['revision'],'source_url':PAGE,'html':document(wrapper()),'http_status':200}


def test_operator_replay_and_read_projection(env):
    app,client,_=env;_,case=add(app.state.store)
    r=client.post(BASE+'/projects/'+case['id']+'/source-snapshot',json=request_data(case))
    assert r.status_code==200,r.text
    assert r.json()['manifest']['coverage_state']=='snapshot_complete'
    read=client.get(BASE+'/projects/'+case['id']).json()
    assert read['source_snapshot']['acquired_count']==1
    assert read['qualification']['qualified'] is not True


def test_source_snapshot_denies_viewer_and_missing_csrf(env):
    app,client,_=env;_,case=add(app.state.store);url=BASE+'/projects/'+case['id']+'/source-snapshot'
    client.headers.pop('x-csrf-token')
    assert client.post(url,json=request_data(case)).status_code==403
    login=client.post(BASE+'/session',json={'username':'viewer','password':'fixture-password'})
    client.headers['x-csrf-token']=login.json()['csrf_token']
    assert client.post(url,json=request_data(case)).status_code==403


def test_cannot_supply_complete_flag_or_select_arbitrary_members(env):
    app,client,_=env;_,case=add(app.state.store);data=request_data(case)
    data.update(coverage_state='snapshot_complete',bindings={'fake':'fake'})
    assert client.post(BASE+'/projects/'+case['id']+'/source-snapshot',json=data).status_code==409


def test_revision_conflict_does_not_duplicate_snapshot(env):
    app,client,_=env;_,case=add(app.state.store);url=BASE+'/projects/'+case['id']+'/source-snapshot'
    assert client.post(url,json=request_data(case)).status_code==200
    assert client.post(url,json=request_data(case)).status_code==409
    with app.state.store.db() as db:assert db.execute('SELECT count(*) FROM project_source_snapshots').fetchone()[0]==1
