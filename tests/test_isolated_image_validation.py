import json,subprocess
from types import SimpleNamespace
import pytest
from omnisignal.knowledge import image_validation as v
from omnisignal.knowledge.release import KnowledgeError

@pytest.fixture
def allowed(monkeypatch):
 monkeypatch.setattr(v.sys,'platform','linux');monkeypatch.setattr(v,'_headroom',lambda:True)

def test_headroom_fail_closed(monkeypatch):
 monkeypatch.setattr(v,'_headroom',lambda:False)
 with pytest.raises(KnowledgeError,match='resource_blocked'):v.descriptor(b'x',100,100)

@pytest.mark.parametrize('code,reason',[(71,'resource_blocked'),(-9,'resource_blocked'),(72,'decode failed')])
def test_child_failures(allowed,monkeypatch,code,reason):
 monkeypatch.setattr(v.subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=code,stdout=b''))
 with pytest.raises(KnowledgeError,match=reason):v.descriptor(b'x',100,100)

def test_timeout_blocked(allowed,monkeypatch):
 def timeout(*a,**kw):raise subprocess.TimeoutExpired('child',20)
 monkeypatch.setattr(v.subprocess,'run',timeout)
 with pytest.raises(KnowledgeError,match='resource_blocked'):v.descriptor(b'x',100,100)

def test_metadata_only_protocol_and_no_secrets(allowed,monkeypatch):
 monkeypatch.setenv('PROVIDER_SECRET','never-child')
 def run(*a,**kw):
  assert 'PROVIDER_SECRET' not in kw['env'];assert kw['timeout']==20
  return SimpleNamespace(returncode=0,stdout=json.dumps({'mime':'image/png','width':2,'height':2,'frames':1}).encode())
 monkeypatch.setattr(v.subprocess,'run',run)
 assert v.descriptor(b'x',100,100)['width']==2

def test_malformed_child_not_success(allowed,monkeypatch):
 monkeypatch.setattr(v.subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=0,stdout=b'{}'))
 with pytest.raises(KnowledgeError,match='decode failed'):v.descriptor(b'x',100,100)

def test_parallel_decoder_blocks_without_queue():
 v._DECODE_LOCK.acquire()
 try:
  with pytest.raises(KnowledgeError,match='resource_blocked'):v.descriptor(b'x',100,100)
 finally:v._DECODE_LOCK.release()
