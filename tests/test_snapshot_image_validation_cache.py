import io
from concurrent.futures import ThreadPoolExecutor
import pytest
from PIL import Image
from omnisignal.knowledge import snapshot_v3 as s
from omnisignal.knowledge.release import KnowledgeError

def png(color='red'):
    b=io.BytesIO();Image.new('RGB',(20,20),color).save(b,format='PNG');return b.getvalue()

@pytest.fixture(autouse=True)
def clear():
    s._IMAGE_CACHE.clear()
    yield
    s._IMAGE_CACHE.clear()

def test_hit_copy_and_exact_hash(monkeypatch):
    data=png();sha=s.digest(data);calls=[];original=s._image
    def check(data):calls.append(1);original(data)
    monkeypatch.setattr(s,'_image',check)
    a=s._image_descriptor(data,sha);a['width']=999
    assert s._image_descriptor(data,sha)['width']==20
    assert len(calls)==1
    with pytest.raises(KnowledgeError,match='hash mismatch'):s._image_descriptor(png('blue'),sha)

def test_policy_change_revalidates(monkeypatch):
    data=png();sha=s.digest(data);s._image_descriptor(data,sha)
    monkeypatch.setattr(s.release_policy,'MAX_IMAGE_PIXELS',1)
    with pytest.raises(KnowledgeError,match='pixel limit'):s._image_descriptor(data,sha)

def test_failure_not_cached():
    data=b'not an image'
    for _ in range(2):
        with pytest.raises(KnowledgeError):s._image_descriptor(data,s.digest(data))
    assert not s._IMAGE_CACHE

def test_animation_not_cached():
    b=io.BytesIO();Image.new('RGB',(20,20),'red').save(b,format='WEBP',save_all=True,append_images=[Image.new('RGB',(20,20),'blue')],duration=200)
    data=b.getvalue()
    with pytest.raises(KnowledgeError,match='animated'):s._image_descriptor(data,s.digest(data))
    assert not s._IMAGE_CACHE

def test_eviction_and_concurrent_access(monkeypatch):
    monkeypatch.setattr(s,'_IMAGE_CACHE_MAX',2)
    inputs=[png(c) for c in ['red','blue','green']]
    with ThreadPoolExecutor(4) as ex:
        results=list(ex.map(lambda data:s._image_descriptor(data,s.digest(data)),inputs*5))
    assert len(s._IMAGE_CACHE)==2
    assert all(r['width']==20 for r in results)
    assert all(isinstance(v,dict) and 'width' in v for v in s._IMAGE_CACHE.values())
