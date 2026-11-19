import importlib.util,json,sqlite3,hashlib
from pathlib import Path
import pytest
spec=importlib.util.spec_from_file_location('repair_legacy',Path(__file__).resolve().parents[1]/'scripts/repair_legacy_revision_projection.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

@pytest.fixture
def fixture(tmp_path):
 root=tmp_path/'live';root.mkdir();(root/'images').mkdir();(root/'images/a.png').write_bytes(b'fixture-image')
 path=root/'workbench.sqlite3';base=tmp_path/'baseline.sqlite3'
 a={'id':'a','revision':1,'status':'pending','title':'original','permissions':{'analysis':'unknown','display':'unknown','export':'unknown'},'image_file':'a.png','sha256':hashlib.sha256(b'fixture-image').hexdigest()}
 with sqlite3.connect(path) as d:
  d.executescript('CREATE TABLE assets(id TEXT PRIMARY KEY,revision INTEGER,status TEXT,document TEXT); CREATE TABLE audit(id INTEGER PRIMARY KEY,entity TEXT,actor TEXT,action TEXT,at TEXT,details TEXT); CREATE TABLE analysis_jobs(id TEXT,asset_id TEXT,revision INTEGER,status TEXT,charged INTEGER,asset_revision INTEGER,input_binding TEXT,projection_evidence TEXT,provider TEXT,cache_key TEXT); CREATE TABLE publication_target_deliveries(asset_id TEXT);')
  d.execute('INSERT INTO assets VALUES(?,?,?,?)',('a',1,'pending',json.dumps(a)))
  d.execute("INSERT INTO audit VALUES(1,'a','op','import','t0','{}')")
 with sqlite3.connect(path) as d,sqlite3.connect(base) as b:d.backup(b)
 before=dict(a['permissions']);a['permissions']['analysis']='allowed';a.update(permission_note='grant',analysis_job_id='job',analysis_status='analyzing')
 with sqlite3.connect(path) as d:
  d.execute('UPDATE assets SET revision=2,document=?',(json.dumps(a),))
  key=hashlib.sha256(json.dumps(['a',1,a['sha256'],'fake'],separators=(',',':')).encode()).hexdigest()
  d.execute("INSERT INTO analysis_jobs VALUES('job','a',1,'failed',1,NULL,NULL,NULL,'fake',?)",(key,))
  for action,details in [('analysis_permission_granted',{'before':before,'after':a['permissions']}),('analysis_enqueue',{'job_id':'job','revision':1}),('analysis_failed',{'job_id':'job','revision':1})]:
   d.execute('INSERT INTO audit(entity,actor,action,at,details) VALUES(?,?,?,?,?)',('a','op',action,'t1',json.dumps(details)))
 return root,base

def test_apply_changes_only_redundant_revision_and_audit(fixture,tmp_path):
 root,base=fixture;path=root/'workbench.sqlite3'
 with sqlite3.connect(path) as d:before=json.loads(d.execute('SELECT document FROM assets').fetchone()[0]);job=d.execute('SELECT * FROM analysis_jobs').fetchone()
 plan=m.repair(root,base,['a']);assert not plan['applied']
 result=m.repair(root,base,['a'],apply=True,expected=plan['plan_sha256'],backup=tmp_path/'backup.sqlite3')
 assert result['applied'] and result['provider_calls']==0
 with sqlite3.connect(path) as d:
  after=json.loads(d.execute('SELECT document FROM assets').fetchone()[0]);assert after=={**before,'revision':2,'analysis_status':'not_analyzed'}
  after_job=d.execute('SELECT * FROM analysis_jobs').fetchone()
  assert after_job[:5]==job[:5] and after_job[8:]==job[8:] and after_job[5]==2
  from omnisignal.workbench.analysis import job_matches_asset
  d.row_factory=sqlite3.Row
  assert job_matches_asset(dict(d.execute('SELECT * FROM analysis_jobs').fetchone()),after)
  # Same predicate used by batch planning: repair must not hide past failure.
  assert d.execute('SELECT status FROM analysis_jobs WHERE asset_id=? AND COALESCE(asset_revision,revision)=?',('a',2)).fetchone()[0]=='failed'
  assert d.execute('SELECT count(*) FROM audit').fetchone()[0]==5
 with pytest.raises(ValueError):m.repair(root,base,['a'])

@pytest.mark.parametrize('change',['title','image','job','audit','plan','other_job','suggestion'])
def test_evidence_change_prevents_repair(fixture,tmp_path,change):
 root,base=fixture;plan=m.repair(root,base,['a']);path=root/'workbench.sqlite3'
 with sqlite3.connect(path) as d:
  if change=='title':
   a=json.loads(d.execute('SELECT document FROM assets').fetchone()[0]);a['title']='new';d.execute('UPDATE assets SET document=?',(json.dumps(a),))
  if change=='job':d.execute("UPDATE analysis_jobs SET status='running'")
  if change=='other_job':d.execute("INSERT INTO analysis_jobs(id,asset_id,revision,status,charged) VALUES('other','a',2,'queued',0)")
  if change=='suggestion':
   a=json.loads(d.execute('SELECT document FROM assets').fetchone()[0]);a['analysis_suggestion']={'title':'result'};d.execute('UPDATE assets SET document=?',(json.dumps(a),))
  if change=='audit':d.execute("INSERT INTO audit(entity,actor,action,at,details) VALUES('a','op','review','t2','{}')")
 if change=='image':(root/'images/a.png').write_bytes(b'different')
 with pytest.raises(ValueError):m.repair(root,base,['a'],apply=True,expected='wrong' if change=='plan' else plan['plan_sha256'],backup=tmp_path/'backup.sqlite3')
 with sqlite3.connect(path) as d:assert json.loads(d.execute('SELECT document FROM assets').fetchone()[0])['revision']==1
