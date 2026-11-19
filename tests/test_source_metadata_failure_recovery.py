"""Observed failure shapes, synthetic documents and real local task/receipt chain."""
import json
from types import SimpleNamespace

import httpx
import pytest

from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, parse_huaban_detail
from omnisignal.workbench.acquisition import progress
from omnisignal.workbench.collector_spool import Spool, confirmed_rejection
from test_huaban_detail_source import state, document, png
from test_project_foundation_integration import env, BASE
from test_source_agent_v22 import agent, Client


def pin_document(number, size):
    value = state()
    value['query']['pinId'] = str(number)
    pin = value['props']['pageProps']['pin']
    pin['pin_id'] = number
    pin['file'].update(width=size[0], height=size[1])
    return document(value, canonical=f'https://huaban.com/pins/{number}')


def test_large_valid_declaration_is_rejected_before_image_request(monkeypatch):
    url = 'https://huaban.com/pins/12345678'
    project = parse_huaban_detail(pin_document(12345678, (2954, 16305)), url)
    candidate = project['images'][0]
    assert candidate['declared_width'] * candidate['declared_height'] == 48164970
    reader = PublicReader('huaban')
    monkeypatch.setattr(reader, '_get', lambda *a, **kw: pytest.fail('oversized image must not download'))
    try:
        with pytest.raises(SourceFailure, match='^invalid_image$'):
            reader.image(candidate)
    finally:
        reader.close()


class HuabanReader(PublicReader):
    image_attempts = []
    downloads = []
    def __init__(self, source, before_request):
        super().__init__(source, before_request, client=httpx.Client(transport=httpx.MockTransport(
            lambda request: pytest.fail('no external requests in synthetic fixture'))))
    def projects(self, cursor):
        self.before_request()
        return [{'source_url': f'https://huaban.com/pins/{n}'} for n in (12345678, 12345679)]
    def page(self, url):
        self.before_request()
        number = int(url.rsplit('/', 1)[1])
        return pin_document(number, (2954, 16305) if number == 12345678 else (64, 96)), 200
    def check(self, url):
        self.before_request()
    def image(self, candidate):
        type(self).image_attempts.append(candidate['declared_height'])
        return super().image(candidate)
    def _get(self, url, maximum, **kwargs):
        type(self).downloads.append(url)
        return png()
    def close(self):
        self.client.close()


def enable_huaban(client):
    route = BASE + '/local-agent/huaban'
    state = client.get(route).json()
    assert client.post(route + '/control', json={
        'enabled': True, 'action': 'run_now', 'expected_revision': state['revision']}).status_code == 200


def test_large_pin_durable_refusal_does_not_starve_next_pin(env, tmp_path):
    app, client, _ = env
    HuabanReader.image_attempts = []
    HuabanReader.downloads = []
    enable_huaban(client)
    def run():
        return agent.run_source(Client(client), 'huaban', mode='v22', spool_path=tmp_path/'spool',
                                max_images=20, reader_factory=HuabanReader)
    result = run()
    assert result['status'] == 'ok', result
    assert len(result['terminal_rejected']) == 1
    assert len(result['receipts']) == 1
    assert HuabanReader.image_attempts == [16305, 96]
    assert len(HuabanReader.downloads) == 1
    spool = Spool(tmp_path/'spool')
    with spool.db() as db:
        failed = dict(db.execute("SELECT * FROM jobs WHERE state='rejected'").fetchone())
    assert confirmed_rejection(failed) and failed['error'] == 'invalid_image'
    with app.state.store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1
        task = db.execute('SELECT status FROM collection_tasks WHERE id=?', (failed['task_id'],)).fetchone()
        assert task[0] == 'failed'
        assert db.execute("SELECT count(*) FROM collection_task_events WHERE task_id=? AND action IN ('uploading','reconciling','committed','duplicate')", (failed['task_id'],)).fetchone()[0] == 0
        cursor = json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:huaban'").fetchone()[0])['cursor']
        assert len(cursor['seen']) == 2 and 'pending_url' not in cursor
    assert progress(app.state.store)['new_unique_images'] == 1
    enable_huaban(client)
    again = run()
    assert again['status'] == 'ok' and not again['terminal_rejected']
    assert HuabanReader.image_attempts == [16305, 96]
    assert len(HuabanReader.downloads) == 1


def test_zcool_redirect_to_homepage_is_still_rejected(monkeypatch):
    reader = PublicReader('zcool')
    homepage = '<html><head><link rel="canonical" href="https://www.zcool.com.cn/"></head><body>Home</body></html>'
    response = SimpleNamespace(returncode=0, stdout=json.dumps({
        'status': 200, 'final_url': 'https://www.zcool.com.cn/', 'html': homepage}).encode())
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run', lambda *a, **kw: response)
    try:
        with pytest.raises(SourceFailure, match='^identity_conflict$'):
            reader._moli('https://www.zcool.com.cn/work/ZNzQzMzk4NjA=.html')
    finally:
        reader.close()
