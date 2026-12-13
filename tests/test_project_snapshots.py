import hashlib
import io
import json
from PIL import Image
import pytest

from omnisignal.workbench import project_cases,project_snapshots,case_qualification
from omnisignal.workbench.store import Store,Conflict
from omnisignal.workbench.automatic_sources import parse_behance,evidence
from test_source_completeness import PAGE,wrapper,module,document


def add(store,n=1):
    data=io.BytesIO();Image.new('RGB',(320,240),(n,90,140)).save(data,'PNG');data=data.getvalue()
    parsed=parse_behance(document(wrapper([module(n)])),PAGE);candidate=parsed['images'][0]
    asset=store.import_asset({'title':'synthetic','source_id':'behance','project_id':parsed['project_id'],
           'source_url':PAGE,'source_image_url':candidate['url'],'collection_evidence':evidence(parsed,candidate,data)},data)
    with store.db() as db:
        case=project_cases.list_cases(db)[0]
    return asset,case


@pytest.fixture
def setup(tmp_path):
    store=Store(tmp_path/'store',recover_publications=False);asset,case=add(store)
    return store,asset,case


def record(setup,w=None):
    store,_,case=setup
    with store.db() as db:case=project_cases.get_case(db,case['id'])
    return project_snapshots.register(store,case['id'],case['revision'],PAGE,document(w or wrapper()),200,'fixture-operator')


def test_complete_binds_url_import_sha_and_keeps_assets_budget_untouched(setup):
    store,asset,case=setup
    with store.db() as db:before=[tuple(r) for r in db.execute('SELECT * FROM assets')]
    proof=record(setup)
    assert proof['manifest']['coverage_state']=='snapshot_complete'
    assert list(proof['bindings'].values())==[{'asset_id':asset['id'],'image_sha':asset['sha256']}]
    with store.db() as db:
        assert before==[tuple(r) for r in db.execute('SELECT * FROM assets')]
        assert project_cases.get_case(db,case['id'])['revision']==case['revision']+1
        stored=db.execute('SELECT document FROM project_source_snapshots').fetchone()[0]
        assert '<html>' not in stored and 'beconfig-store_state' not in stored


def test_repeat_snapshot_is_idempotent_even_after_role_change(setup):
    store,asset,case=setup;a=record(setup)
    assert record(setup)['id']==a['id']
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE');c=project_cases.get_case(db,case['id'])
        project_cases.set_roles(db,c['id'],c['revision'],{asset['id']:'hero'},at='2026-11-12T00:00:00Z')
    assert record(setup)['id']==a['id']
    with store.db() as db:assert db.execute('SELECT count(*) FROM project_source_snapshots').fetchone()[0]==1


def test_missing_image_is_partial_then_complete_and_new_relation_invalidates(setup):
    store,_,case=setup
    p=record(setup,wrapper([module(),module(2)]))
    assert p['proof']['discovery_state']=='snapshot_complete'
    assert p['manifest']['coverage_state']=='partial' and p['acquired_count']==1
    add(store,2)
    with store.db() as db:assert project_cases.get_case(db,case['id'])['source_snapshot']['stale']
    p=record(setup,wrapper([module(),module(2)]))
    assert p['manifest']['coverage_state']=='snapshot_complete' and p['acquired_count']==2
    add(store,3)
    with store.db() as db:assert project_cases.get_case(db,case['id'])['source_snapshot']['stale']


def test_source_reverts_to_previous_snapshot_is_new_transition(setup):
    a=record(setup);b=record(setup,wrapper([module(),module(2)]));c=record(setup)
    assert len({a['id'],b['id'],c['id']})==3
    assert c['manifest']['coverage_state']=='snapshot_complete'


def test_mismatched_project_or_access_failure_cannot_register(setup):
    store,_,case=setup
    for status in (403,401,429):
        with pytest.raises(ValueError):project_snapshots.register(store,case['id'],case['revision'],PAGE,document(wrapper()),status,'fixture')
    with store.db() as db:assert db.execute('SELECT count(*) FROM project_source_snapshots').fetchone()[0]==0


def test_source_snapshot_does_not_grant_analysis_quality_or_use(setup):
    store,_,case=setup;record(setup)
    with store.db() as db:
        snapshot=case_qualification.inputs(db,case['id'])
        result=case_qualification.check(store,db,snapshot)
    assert result['gates']['P0']['status']=='passed'
    assert not result['qualified']
    assert result['gates']['P1']['status']!='passed' and result['gates']['P3']['status']!='passed'


def test_snapshot_commit_cas_rejects_concurrent_role_edit(setup,monkeypatch):
    store,asset,case=setup;original=project_snapshots.prepare
    def concurrent(*args,**kwargs):
        value=original(*args,**kwargs)
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE');project_cases.set_roles(db,case['id'],case['revision'],{asset['id']:'hero'},at='2026-11-12T00:00:00Z')
        return value
    monkeypatch.setattr(project_snapshots,'prepare',concurrent)
    with pytest.raises(Conflict,match='project_revision_conflict'):record(setup)
    with store.db() as db:assert db.execute('SELECT count(*) FROM project_source_snapshots').fetchone()[0]==0


def test_raw_complete_manifest_without_source_snapshot_is_not_enough(setup):
    store,_,case=setup
    with store.db() as db:
        snapshot=case_qualification.inputs(db,case['id'])
        snapshot['case']['source_project']['manifest'].update(coverage_state='snapshot_complete',expected_count=1,candidate_count=1,discovered_count=1)
        result=case_qualification.check(store,db,snapshot)
    assert 'source_snapshot_missing_or_stale' in result['gates']['P0']['reasons']


def test_cover_remains_in_history_but_not_complete_body_members(setup):
    store,_,case=setup;add(store,2)
    proof=record(setup,wrapper([module()]))
    assert proof['excluded_member_count']==1 and proof['manifest']['coverage_state']=='snapshot_complete'
    with store.db() as db:
        assert len(project_cases.get_case(db,case['id'])['members'])==2
        assert len(case_qualification.inputs(db,case['id'])['case']['members'])==1


def test_unknown_stays_partial_and_does_not_qualify(setup):
    w=wrapper();w.pop('isDoneFetching');p=record(setup,w)
    assert p['manifest']['coverage_state']=='partial'
    assert p['manifest']['expected_count'] is None


def test_wrong_content_binding_does_not_count_as_acquired(setup):
    store,asset,case=setup
    with store.db() as db:
        a=json.loads(db.execute('SELECT document FROM assets WHERE id=?',(asset['id'],)).fetchone()[0])
        a['collection_evidence']['image_sha256']='0'*64
        db.execute('UPDATE assets SET document=? WHERE id=?',(json.dumps(a),asset['id']))
    p=record(setup)
    assert p['acquired_count']==0 and p['manifest']['coverage_state']=='partial'


def test_source_proof_survives_store_restart_without_changing_members(setup):
    store,_,case=setup;proof=record(setup)
    again=Store(store.root,recover_publications=False)
    with again.db() as db:
        current=project_cases.get_case(db,case['id'])
        assert current['source_snapshot']['id']==proof['id']
        assert not current['source_snapshot']['stale']


def test_entire_pipeline_first_once_then_source_change_invalidates(tmp_path,monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from test_case_qualification import approve
    from omnisignal.workbench.publishing import publish_store_assets
    monkeypatch.setenv('OMNISIGNAL_SNAPSHOT_V3_ENABLED','false')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_AUTO_EDITORIAL_CONFIG','')
    key=Ed25519PrivateKey.generate();kp=tmp_path/'key.pem'
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE',str(kp))
    root=tmp_path/'published';monkeypatch.setenv('OMNISIGNAL_KNOWLEDGE_DIR',str(root))
    store=Store(tmp_path/'store',recover_publications=False);a,case=add(store)
    a=approve(store,a)
    record((store,a,case))
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE');c=project_cases.get_case(db,case['id'])
        c=project_cases.set_roles(db,c['id'],c['revision'],{a['id']:'hero'},at='2026-11-12T00:00:00Z')
    publish_store_assets(store,[a['id']],'fixture-publisher',publication_root=root)
    for _ in range(2):
        assert case_qualification.evaluate(store,c['id'],c['revision'],'fixture',publication_root=root)['qualified']
    record((store,a,c),wrapper([module(),module(2)]))
    with store.db() as db:
        assert case_qualification.state(db,c['id'],store=store)['status']=='stale'
        c=project_cases.get_case(db,c['id'])
    assert not case_qualification.evaluate(store,c['id'],c['revision'],'fixture',publication_root=root)['qualified']
    record((store,a,c))
    with store.db() as db:c=project_cases.get_case(db,c['id'])
    assert case_qualification.evaluate(store,c['id'],c['revision'],'fixture',publication_root=root)['qualified']
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM case_qualification_events WHERE event_type='first_qualified'").fetchone()[0]==1


def test_role_assignment_requires_current_capture_binding_and_rolls_back(setup):
    store, asset, case = setup
    args = store, case["id"], case["revision"], PAGE, document(wrapper()), 200, "fixture-operator"
    with pytest.raises(ValueError, match="project_role_binding_missing"):
        project_snapshots.register(*args, roles={"0" * 64: "hero"})
    with store.db() as db:
        assert project_snapshots.current(db, case) is None
    key = hashlib.sha256(asset["source_image_url"].encode()).hexdigest()
    proof = project_snapshots.register(*args, roles={key: "hero"})
    with store.db() as db:
        updated = project_cases.get_case(db, case["id"])
    assert updated["hero_asset_id"] == asset["id"]
    assert updated["source_snapshot"]["id"] == proof["id"]
    assert not updated["source_snapshot"]["stale"]


def test_external_sources_preserve_distinct_end_evidence():
    from test_huaban_detail_source import PIN_URL, document as pin_document
    from test_automatic_sources import ZURL
    pin = project_snapshots.capture_proof("huaban", PIN_URL, pin_document(), 200)
    assert pin["completeness"]["expected_count"] == 1
    assert pin["completeness"]["stop_reason"] == "pin_declared_original"
    doc = f'<meta property="og:url" content="{ZURL}"><meta property="og:image" content="https://img.zcool.cn/community/cover.png">'
    project = project_snapshots.capture_proof("zcool", ZURL, doc, 200)
    assert project["completeness"]["discovery_state"] == "partial"
    assert project["completeness"]["expected_count"] is None
