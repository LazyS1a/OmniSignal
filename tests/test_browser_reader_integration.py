"""Reader/source executor integration; no real subprocess browser or websites."""
from contextlib import contextmanager, nullcontext
import json
from types import SimpleNamespace

import pytest

from omnisignal.workbench import automatic_sources, browser_admission
from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure
from omnisignal.workbench.browser_admission import BrowserAdmissionError
from test_source_agent_v22 import agent, Client, Reader, enable
from test_project_foundation_integration import env


def test_moli_uses_shared_slot_and_lease_heartbeat_without_source_request_debits(monkeypatch):
    calls, heartbeat = [], []
    @contextmanager
    def waiting(**kwargs):
        assert kwargs['wait_seconds'] == 60
        calls.append('waiting')
        for _ in range(3):
            kwargs['heartbeat']()
        calls.append('acquired')
        yield
        calls.append('released')
    def browser(*args, **kwargs):
        assert calls[-1] == 'acquired'
        return SimpleNamespace(returncode=0, stdout=json.dumps({'status':200,'html':'<html>fixture</html>'}).encode())
    monkeypatch.setattr(browser_admission, 'browser_slot', waiting)
    monkeypatch.setattr(automatic_sources.subprocess, 'run', browser)
    reader = PublicReader('behance', before_request=lambda:heartbeat.append(1), client=object())
    document, status = reader._moli('https://www.behance.net/gallery/123456/Synthetic')
    assert status == 200 and 'fixture' in document
    assert calls == ['waiting','acquired','released']
    assert len(heartbeat) == 4 and reader.request_count == 0


@pytest.mark.parametrize('code', ['browser_busy','browser_admission_stopped'])
def test_moli_busy_never_starts_browser_or_turns_into_source_failure(monkeypatch, code):
    @contextmanager
    def busy(**kwargs):
        raise BrowserAdmissionError(code)
        yield
    monkeypatch.setattr(browser_admission, 'browser_slot', busy)
    monkeypatch.setattr(automatic_sources.subprocess, 'run', lambda *a,**k:pytest.fail('browser invoked while busy'))
    reader = PublicReader('behance', client=object())
    with pytest.raises(BrowserAdmissionError, match=code):
        reader._moli('https://www.behance.net/gallery/123456/Synthetic')


@pytest.mark.parametrize('mode', ['legacy','v22'])
def test_discovery_busy_reports_normal_skip_keeps_source_enabled(env, tmp_path, mode):
    app, client, _ = env
    enable(client)
    class BusyReader(Reader):
        def projects(self, cursor):
            raise BrowserAdmissionError('browser_busy')
    result = agent.run_source(Client(client), 'behance', mode=mode, spool_path=tmp_path/'spool',
                              max_images=5, reader_factory=BusyReader)
    assert result['status'] == 'skipped' and result['error'] == 'browser_busy'
    from omnisignal.workbench import local_agent
    state = local_agent.read(app.state.store, 'behance')
    assert state['enabled'] and state['last_run']['status'] == 'skipped'
    with app.state.store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_tasks').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == 0


def test_v22_download_browser_busy_preserves_pending_then_recovers(env, tmp_path):
    app, client, clock = env
    enable(client)
    class BusyReader(Reader):
        project_count = 1
        images_per_project = 2
        downloads = []
        busy = True
        def check(self, url):
            if self.busy:
                raise BrowserAdmissionError('browser_busy')
            return super().check(url)
    def run():
        return agent.run_source(Client(client),'behance',mode='v22',spool_path=tmp_path/'spool',
                                max_images=5,reader_factory=BusyReader)
    first = run()
    assert first['status'] == 'skipped' and first['error'] == 'browser_busy'
    assert not BusyReader.downloads and not first['receipts']
    assert first['spool_states'].get('blocked', 0) == 0
    with app.state.store.db() as db:
        statuses = [row[0] for row in db.execute('SELECT status FROM collection_tasks')]
        assert 'downloading' in statuses and all(s in ('downloading', 'ready') for s in statuses)
    BusyReader.busy = False
    clock[0] += 301
    enable(client)
    second = run()
    assert second['status'] == 'ok'
    assert len(second['receipts']) == len(BusyReader.downloads) == 2
    assert second['spool_states'].get('blocked', 0) == 0


@pytest.mark.parametrize('winerror', [5, 1450, 1455])
def test_moli_process_oserror_exposes_only_safe_numeric_diagnostic(monkeypatch, winerror):
    monkeypatch.setattr(browser_admission, 'browser_slot', lambda **kw:nullcontext())
    def fail(*args, **kwargs):
        error = OSError(12, 'SYNTHETIC_PRIVATE_EXCEPTION_TEXT')
        error.winerror = winerror
        raise error
    monkeypatch.setattr(automatic_sources.subprocess, 'run', fail)
    reader = PublicReader('behance', client=object())
    with pytest.raises(SourceFailure, match='^browser_process_failed$') as failure:
        reader._moli('https://www.behance.net/gallery/123456/Synthetic')
    assert failure.value.diagnostic == {'stage':'browser_spawn','errno':12,'winerror':winerror}
    assert 'SYNTHETIC_PRIVATE' not in json.dumps(failure.value.diagnostic)


@pytest.mark.parametrize('phase', ['discovery', 'download'])
def test_v22_returns_safe_browser_diagnostic_without_server_report_change(env, tmp_path, phase):
    app, client, _ = env
    enable(client)
    reports = []
    class RecordingClient(Client):
        def post(self, source, action, body):
            if action == 'report':reports.append(body.copy())
            return super().post(source, action, body)
    def fail():
        error = SourceFailure('browser_process_failed')
        error.diagnostic = {'stage':'browser_spawn','errno':12,'winerror':1455,
                            'command':'SYNTHETIC_PRIVATE_COMMAND'}
        raise error
    class FailedReader(Reader):
        project_count = 1
        images_per_project = 1
        def projects(self, cursor):
            if phase == 'discovery':fail()
            return super().projects(cursor)
        def check(self, url):
            fail()
    result = agent.run_source(RecordingClient(client),'behance',mode='v22',spool_path=tmp_path/'spool',
                              max_images=5,reader_factory=FailedReader)
    assert result['diagnostic'] == {'stage':'browser_spawn','errno':12,'winerror':1455}
    assert reports and 'diagnostic' not in reports[0]
    assert 'SYNTHETIC_PRIVATE' not in json.dumps(result)


def test_browser_diagnostic_drops_non_numeric_or_dynamic_fields():
    failure = SourceFailure('browser_process_failed')
    failure.diagnostic = {'stage':'browser_spawn','errno':'SYNTHETIC_PRIVATE','winerror':1455}
    assert agent.browser_diagnostic(failure) is None
    failure.diagnostic = {'stage':'SYNTHETIC_PRIVATE','errno':12,'winerror':1455}
    assert agent.browser_diagnostic(failure) is None


def test_robots_browser_fallback_retains_process_diagnostic(monkeypatch):
    reader = PublicReader('behance', client=object())
    monkeypatch.setattr(reader, '_get', lambda *a:(_ for _ in ()).throw(SourceFailure('source_network_error')))
    monkeypatch.setattr(reader, '_before', lambda *a:None)
    error = SourceFailure('browser_process_failed')
    error.diagnostic = {'stage':'browser_spawn','errno':12,'winerror':1455}
    monkeypatch.setattr(reader, 'render', lambda *a:(_ for _ in ()).throw(error))
    with pytest.raises(SourceFailure) as result:
        reader.check('https://www.behance.net/gallery/123456/Synthetic')
    assert result.value is error
    assert agent.browser_diagnostic(result.value) == error.diagnostic
