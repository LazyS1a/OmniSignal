import io
import httpx
import pytest
from PIL import Image
from omnisignal.workbench.automatic_sources import PublicReader,SourceFailure

URL='https://mir-s3-cdn-cf.behance.net/project_modules/source/fixture.png'


def reader_for(monkeypatch,handler):
    reader=PublicReader('behance',client=httpx.Client(transport=httpx.MockTransport(handler)))
    seen=[]
    monkeypatch.setattr(reader,'_before',lambda url:seen.append(url))
    return reader,seen


def test_real_image_redirect_keeps_signed_query_and_checks_every_hop(monkeypatch):
    image=io.BytesIO();Image.new('RGB',(80,60),'blue').save(image,format='PNG')
    def handler(r):
        if r.url.path.endswith('fixture.png'):return httpx.Response(302,headers={'Location':'/project_modules/source/actual.png?signature=fixture'})
        assert r.url.query==b'signature=fixture'
        return httpx.Response(200,content=image.getvalue())
    reader,seen=reader_for(monkeypatch,handler)
    assert reader.image({'url':URL})==image.getvalue()
    assert len(seen)==2 and seen[-1].endswith('?signature=fixture')


@pytest.mark.parametrize('target',['http://mir-s3-cdn-cf.behance.net/a.png','https://127.0.0.1/a.png','https://other.example/a.png','https://mir-cdn.behance.net.attacker.example/a.png'])
def test_image_redirect_cannot_leave_https_cdn_scope(monkeypatch,target):
    reader,seen=reader_for(monkeypatch,lambda r:httpx.Response(302,headers={'Location':target}))
    with pytest.raises(SourceFailure,match='outside_source_scope'):reader.image({'url':URL})
    assert len(seen)==1


def test_observed_behance_rendition_host_is_allowed_only_for_image_redirect(monkeypatch):
    data=io.BytesIO();Image.new('RGB',(80,60),'blue').save(data,format='PNG')
    target='https://mir-cdn.behance.net/v1/rendition/projects/original/fixture.png'
    def handler(r):
        return httpx.Response(302,headers={'Location':target}) if r.url.host=='mir-s3-cdn-cf.behance.net' else httpx.Response(200,content=data.getvalue())
    reader,seen=reader_for(monkeypatch,handler)
    assert reader.image({'url':URL})==data.getvalue() and seen==[URL,target]
    with pytest.raises(SourceFailure,match='outside_source_scope'):reader.image({'url':target})


def test_redirect_loop_is_bounded(monkeypatch):
    reader,seen=reader_for(monkeypatch,lambda r:httpx.Response(302,headers={'Location':URL}))
    with pytest.raises(SourceFailure,match='source_redirect_limit'):reader.image({'url':URL})
    assert len(seen)==3


def test_policy_fetch_does_not_silently_inherit_image_redirects(monkeypatch):
    reader,seen=reader_for(monkeypatch,lambda r:httpx.Response(302,headers={'Location':URL}))
    with pytest.raises(SourceFailure,match='source_http_error'):reader._get('https://www.behance.net/robots.txt',1000)
    assert len(seen)==1


@pytest.mark.parametrize('status,key,headers,expected',[
    (403,'project_modules/source/fixture.png',{},'image_http_403'),
    (403,'another.png',{},'access_denied'),
    (403,'project_modules/source/fixture.png',{'WWW-Authenticate':'Bearer'},'access_denied'),
    (403,'project_modules/source/fixture.png',{'CF-Mitigated':'challenge'},'access_denied'),
    (403,'project_modules/source/fixture.png',{'Content-Type':'text/html'},'access_denied'),
    (401,'project_modules/source/fixture.png',{},'access_denied'),
    (429,'project_modules/source/fixture.png',{},'source_rate_limited'),
])
def test_only_scoped_image_denial_can_be_skipped(monkeypatch,status,key,headers,expected):
    body=f'<Error><Code>AccessDenied</Code><Key>{key}</Key></Error>'
    reader,seen=reader_for(monkeypatch,lambda r:httpx.Response(status,text=body,headers={
        'Content-Type':'application/xml',**headers}))
    with pytest.raises(SourceFailure,match='^'+expected+'$'):
        reader.image({'url':URL})
    assert seen==[URL]
