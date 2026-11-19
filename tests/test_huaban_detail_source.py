import importlib.util
import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, parse_huaban_detail


PIN_URL = 'https://huaban.com/pins/12345678'
KEY = 'a' * 40 + '-Fixture'
ORIGINAL = 'https://gd-hbimg-edge.huaban.com/' + KEY + '?auth_key=fixture%2Bvalue&expires=123'


def state():
    return {'query': {'pinId': '12345678'}, 'props': {'pageProps': {'pin': {
        'pin_id': 12345678, 'is_private': 0, 'file': {
            'key': KEY, 'url': ORIGINAL, 'width': 64, 'height': 96,
            'frames': 1, 'type': 'image/png'},
        'board': {'pins': [{'pin_id': 999, 'file': {'url': 'https://gd-hbimg.huaban.com/unrelated'}}]},
    }}}}


def document(value=None, *, canonical=PIN_URL):
    link = '<link rel="canonical" href="' + canonical + '">' if canonical else ''
    return ('<html><head>' + link + '<title>Fixture Pin</title></head><body>'
            '<img src="https://gd-hbimg.huaban.com/unrelated-preview">'
            '<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(state() if value is None else value) + '</script></body></html>')


def png(size=(64, 96)):
    out = io.BytesIO()
    Image.new('RGB', size, 'blue').save(out, format='PNG')
    return out.getvalue()


def reader_for_bytes(monkeypatch, data):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data)))
    reader = PublicReader('huaban', client=client)
    monkeypatch.setattr(reader, '_before', lambda url: None)
    return reader


def test_exact_pin_original_and_declared_dimensions_preserve_signed_query():
    project = parse_huaban_detail(document(), PIN_URL)
    assert project['native_id'] == '12345678'
    assert project['images'] == [{'url': ORIGINAL, 'basis': 'project-detail',
                                  'declared_width': 64, 'declared_height': 96,
                                  'declared_type': 'image/png'}]


@pytest.mark.parametrize('field', ['canonical', 'query', 'pin'])
def test_identity_disagreements_are_rejected(field):
    value = state()
    canonical = PIN_URL
    if field == 'canonical':
        canonical = 'https://huaban.com/pins/999'
    elif field == 'query':
        value['query']['pinId'] = '999'
    else:
        value['props']['pageProps']['pin']['pin_id'] = 999
    with pytest.raises(SourceFailure, match='identity_conflict'):
        parse_huaban_detail(document(value, canonical=canonical), PIN_URL)


def test_canonical_required_even_with_matching_state():
    with pytest.raises(SourceFailure, match='identity_unverified'):
        parse_huaban_detail(document(canonical=None), PIN_URL)


@pytest.mark.parametrize('value', [{}, [], {'query': {}}, {'query': {'pinId': '12345678'}, 'props': {'pageProps': {'pin': []}}}])
def test_missing_or_wrong_state_has_no_preview_fallback(value):
    with pytest.raises(SourceFailure, match='project_state_missing'):
        parse_huaban_detail(document(value), PIN_URL)


def test_no_file_url_does_not_use_recommendation_or_dom_image():
    value = state()
    del value['props']['pageProps']['pin']['file']['url']
    with pytest.raises(SourceFailure, match='invalid_image_metadata'):
        parse_huaban_detail(document(value), PIN_URL)


@pytest.mark.parametrize(('field', 'value'), [
    ('width', 0), ('height', 31), ('width', True), ('width', '64'),
    ('height', 1_000_000), ('frames', 2), ('frames', True), ('frames', None),
    ('type', 'image/gif'), ('type', 'video/mp4'), ('key', '../other'),
])
def test_invalid_or_animated_file_metadata_rejected(field, value):
    source = state()
    source['props']['pageProps']['pin']['file'][field] = value
    with pytest.raises(SourceFailure, match='invalid_image_metadata'):
        parse_huaban_detail(document(source), PIN_URL)


@pytest.mark.parametrize('url', [
    'https://example.org/' + KEY,
    'http://gd-hbimg-edge.huaban.com/' + KEY,
    'https://gd-hbimg-edge.huaban.com/' + KEY + '_fw240',
    'https://gd-hbimg-edge.huaban.com/another-key',
])
def test_original_url_host_and_key_are_bound(url):
    value = state()
    value['props']['pageProps']['pin']['file']['url'] = url
    with pytest.raises(SourceFailure):
        parse_huaban_detail(document(value), PIN_URL)


@pytest.mark.parametrize('status', [401, 403, 405, 429, 500])
def test_http_error_cannot_become_a_detail_even_with_complete_state(status):
    with pytest.raises(SourceFailure):
        parse_huaban_detail(document(), PIN_URL, status)


def test_project_reads_detail_instead_of_returning_feed_thumbnail(monkeypatch):
    reader = PublicReader('huaban')
    calls = []
    def page(url):
        calls.append(url)
        return document(), 200
    monkeypatch.setattr(reader, 'page', page)
    try:
        project = reader.project({'source_url': PIN_URL, 'images': [{'url': 'preview', 'basis': 'listing-preview'}]})
        assert calls == [PIN_URL]
        assert project['images'][0]['url'] == ORIGINAL
    finally:
        reader.close()


def test_verified_original_bytes_pass(monkeypatch):
    data = png()
    reader = reader_for_bytes(monkeypatch, data)
    assert reader.image(parse_huaban_detail(document(), PIN_URL)['images'][0]) == data


@pytest.mark.parametrize('kind', ['dimensions', 'type'])
def test_decoded_dimensions_and_format_must_match_page(monkeypatch, kind):
    candidate = parse_huaban_detail(document(), PIN_URL)['images'][0]
    if kind == 'type':
        candidate['declared_type'] = 'image/jpeg'
    reader = reader_for_bytes(monkeypatch, png((32, 48)) if kind == 'dimensions' else png())
    with pytest.raises(SourceFailure, match='invalid_image'):
        reader.image(candidate)


def test_preview_cannot_bypass_detail_validation(monkeypatch):
    reader = PublicReader('huaban')
    monkeypatch.setattr(reader, '_get', lambda *args: pytest.fail('Preview must not download'))
    try:
        with pytest.raises(SourceFailure, match='invalid_image'):
            reader.image({'url': ORIGINAL, 'basis': 'listing-preview'})
    finally:
        reader.close()


def test_smaller_returned_bytes_never_reach_import(monkeypatch):
    spec = importlib.util.spec_from_file_location('huaban_detail_agent', Path(__file__).resolve().parents[1] / 'scripts/workbench_source_agent.py')
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    reader = reader_for_bytes(monkeypatch, png((32, 48)))
    monkeypatch.setattr(reader, 'projects', lambda cursor: [{'source_url': PIN_URL}])
    monkeypatch.setattr(reader, 'page', lambda url: (document(), 200))
    calls, reports = [], []
    class Client:
        def post(self, source, action, body):
            calls.append(action)
            if action == 'claim':
                return {'should_run': True, 'run_id': 'fixture', 'lease_token': 'fixture', 'max_images': 20}
            if action == 'heartbeat':
                return {'should_continue': True, 'remaining': 500}
            if action == 'report':
                reports.append(body)
                return {'last_run': {'status': body['status'], 'ingested': 0, 'duplicates': 0}}
            pytest.fail('Image mismatch must not call import')
    result = agent.run_source(Client(), 'huaban', reader_factory=lambda *args, **kwargs: reader)
    assert result['status'] == 'failed' and result['error'] == 'invalid_image'
    assert result['collected'] == 0 and 'assets' not in calls
    assert reports[0]['cursor']['pending_index'] == 0 and not reports[0]['cursor']['seen']
    assert list(reports[0]['cursor']['failures'].values()) == [1]
