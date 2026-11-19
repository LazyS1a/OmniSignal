import json
from types import SimpleNamespace

import httpx
import pytest

from omnisignal.workbench import automatic_sources as sources


@pytest.mark.parametrize('value', ['http://user:secret@127.0.0.1:33210', 'http://10.0.0.1:80',
    'http://public.example:80', 'socks5://127.0.0.1:33210', 'http://127.0.0.1',
    'http://127.0.0.1:33210/path', 'http://127.0.0.1:33210?secret=x', 'http://127.0.0.1:99999'])
def test_proxy_configuration_is_explicit_local_and_never_echoed(monkeypatch,value):
    monkeypatch.setenv('OMNISIGNAL_BEHANCE_PROXY_URL',value)
    with pytest.raises(sources.SourceFailure) as exc: sources.source_proxy('behance')
    assert str(exc.value)=='source_proxy_config_invalid'
    assert sources.source_proxy('zcool') is None
    assert sources.source_proxy('huaban') is None


def test_http_and_browser_share_one_source_scoped_proxy(monkeypatch):
    proxy='http://127.0.0.1:33210'
    monkeypatch.setenv('OMNISIGNAL_BEHANCE_PROXY_URL',proxy)
    http_calls=[];browser_calls=[]
    fake=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,text='User-agent: *\nAllow: /\n')))
    def client(**kwargs):http_calls.append(kwargs);return fake
    def run(command,**kwargs):
        browser_calls.append(command)
        return SimpleNamespace(returncode=0,stdout=json.dumps({'status':200,'final_url':command[-1],'html':'fixture'}).encode())
    monkeypatch.setattr(sources.httpx,'Client',client)
    monkeypatch.setattr(sources.subprocess,'run',run)
    reader=sources.PublicReader('behance')
    reader._moli('https://www.behance.net/gallery/123/Example')
    assert http_calls[0]['proxy']==proxy and http_calls[0]['trust_env'] is False
    assert http_calls[0]['follow_redirects'] is False
    assert browser_calls[0][browser_calls[0].index('--http-proxy')+1]==proxy
    assert '--block-private-networks' in browser_calls[0]
    sources.PublicReader('huaban')._moli('https://huaban.com/')
    assert 'proxy' not in http_calls[1] and '--http-proxy' not in browser_calls[1]
    fake.close()


def test_proxy_never_disables_destination_dns_guard(monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_BEHANCE_PROXY_URL','http://127.0.0.1:33210')
    def private(url):raise sources.SourceFailure('private_address')
    monkeypatch.setattr(sources,'require_public_dns',private)
    with httpx.Client() as client:
        reader=sources.PublicReader('behance',client=client)
        with pytest.raises(sources.SourceFailure,match='private_address'):
            reader._before('https://www.behance.net/')
