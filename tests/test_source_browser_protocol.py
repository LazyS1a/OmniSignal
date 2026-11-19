import base64
import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, robots_text

URL = 'https://huaban.com/'
RULES = 'User-agent: *\nDisallow: /oauth/\nAllow: /\n'


@pytest.mark.parametrize('document', [RULES, '<html><head></head><body><pre>'+RULES+'</pre></body></html>'])
def test_plain_rules_and_inert_browser_wrapper(document):
    assert robots_text(document) == RULES


@pytest.mark.parametrize('document', [
    '<html><body><script>verify()</script><pre>'+RULES+'</pre></body></html>',
    '<html><body><h1>Verify</h1><pre>'+RULES+'</pre></body></html>',
])
def test_challenge_quoting_policy_is_not_a_policy(document):
    with pytest.raises(SourceFailure, match='robots_access_challenge'):
        robots_text(document)


@pytest.mark.parametrize('rules,expected', [(RULES, None), ('User-agent: *\nDisallow: /\n', 'robots_denied')])
def test_browser_fallback_obeys_complete_rules_and_is_cached(monkeypatch, rules, expected):
    calls = []
    def render(url):
        calls.append(url)
        return '<html><body><pre>'+rules+'</pre></body></html>', 200
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200,text='<script>challenge()</script>')))
    reader = PublicReader('huaban', client=client, render=render)
    monkeypatch.setattr(reader, '_before', lambda url: None)
    if expected:
        with pytest.raises(SourceFailure, match=expected): reader.check(URL)
    else:
        reader.check(URL)
        reader.check(URL+'pins/123/')
    assert calls == [URL+'robots.txt']


def test_policy_fallback_network_failure_stays_unknown(monkeypatch):
    def render(url): raise SourceFailure('browser_timeout')
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    reader = PublicReader('huaban', client=client, render=render)
    monkeypatch.setattr(reader, '_before', lambda url: None)
    with pytest.raises(SourceFailure, match='robots_network_error'): reader.check(URL)
    assert not reader.rules


@pytest.mark.parametrize('failure,code', [
    (FileNotFoundError(), 'browser_not_found'),
    (subprocess.TimeoutExpired('browser',45), 'browser_timeout'),
    (PermissionError(), 'browser_process_failed'),
])
def test_process_failure_classes(monkeypatch, failure, code):
    def run(*args, **kwargs): raise failure
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',run)
    with PublicReader('huaban').client as client:
        with pytest.raises(SourceFailure, match=code): PublicReader('huaban',client=client)._moli(URL)


@pytest.mark.parametrize('stderr,code', [
    (b'ConnectTimeout secret=session-token', 'browser_timeout'),
    (b'HTTP status 403 secret=session-token', 'access_denied'),
    (b'net::ERR_CONNECTION_RESET secret=session-token', 'browser_network_error'),
    (b'unknown secret=session-token', 'browser_process_failed'),
])
def test_engine_stderr_maps_to_fixed_codes_only(monkeypatch, stderr, code):
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',
                        lambda *a,**k:SimpleNamespace(returncode=1,stdout=b'',stderr=stderr))
    with httpx.Client() as client:
        with pytest.raises(SourceFailure) as result: PublicReader('huaban',client=client)._moli(URL)
    assert str(result.value) == code


@pytest.mark.parametrize('data,expected', [
    ([], 'browser_response_invalid'),
    ({'status':200,'html':123}, 'browser_response_invalid'),
    ({'status':200,'final_url':'chrome-error://chromewebdata/','html':'error'}, 'browser_error_page'),
])
def test_invalid_browser_responses(monkeypatch,data,expected):
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',
                        lambda *a,**k:SimpleNamespace(returncode=0,stdout=json.dumps(data).encode(),stderr=b''))
    with httpx.Client() as client:
        with pytest.raises(SourceFailure, match=expected): PublicReader('huaban',client=client)._moli(URL)


def test_moli_raw_text_response_restores_policy_bytes(monkeypatch):
    data={'status':200,'final_url':URL+'robots.txt','html':None,'body_base64':base64.b64encode(RULES.encode()).decode()}
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',
                        lambda *a,**k:SimpleNamespace(returncode=0,stdout=json.dumps(data).encode(),stderr=b''))
    with httpx.Client() as client:
        assert PublicReader('huaban',client=client)._moli(URL+'robots.txt') == (RULES,200)


def test_huaban_detail_waits_for_bound_state_not_unrelated_widget_stability(monkeypatch):
    calls=[]
    def run(command,**kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0,stdout=json.dumps({'status':200,'final_url':command[-1],'html':'fixture'}).encode(),stderr=b'')
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',run)
    with httpx.Client() as client:
        reader=PublicReader('huaban',client=client)
        reader._moli(URL+'pins/123/')
        reader._moli(URL)
    assert calls[0][calls[0].index('--wait')+1]=='domcontentloaded'
    assert calls[0][calls[0].index('--wait-selector')+1]=='script#__NEXT_DATA__'
    assert '--wait-selector' not in calls[1]
