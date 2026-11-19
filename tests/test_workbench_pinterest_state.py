"""Offline public-page fixture and adversarial identity/URL contracts."""
import copy
import json
from pathlib import Path

from lxml import html
import pytest

from omnisignal.workbench.pinterest_state import extract_pin_resource, MAX_STATE_BYTES
from omnisignal.workbench.source_adapters import SourceAdapterError

PIN = 'https://www.pinterest.com/pin/1039064945302557234/'
ID = '1039064945302557234'
FIXTURE = Path(__file__).parent / 'fixtures/pinterest_pin_resource_sanitized.html'


def captured():
    root = html.fromstring(FIXTURE.read_text(encoding='utf-8'))
    return json.loads(root.xpath('//script[@id="__PWS_INITIAL_PROPS__"]/text()')[0])


def document(value, extra=''):
    return '<html><head><script id="__PWS_INITIAL_PROPS__" type="application/json">' + json.dumps(value) + '</script>' + extra + '</head></html>'


def resource(value):
    return next(iter(value['initialReduxState']['resources']['PinResource'].values()))['data']


def resource_key(value):
    return next(iter(value['initialReduxState']['resources']['PinResource']))


def test_observed_resource_yields_explicit_1080_image_not_foreign_seo_pin():
    result = extract_pin_resource(FIXTURE.read_text(encoding='utf-8'), PIN)
    assert result['project_url'] == PIN
    assert result['native_id'] == result['resource_query_pin_id'] == result['resource_data_pin_id'] == ID
    assert result['identity_basis'] == 'pin-resource'
    assert result['images'] == [{'url': 'https://i.pinimg.com/originals/f8/b3/90/f8b3906a1f67bb7532d2feced3a927c3.jpg',
                                'width': 1080, 'height': 1350, 'alt': 'RUCHI Cookies Branding & Packaging Design'}]
    assert any('/pin/64598575902525455/' in url for url in result['canonical_urls'])


def test_missing_resource_is_none_not_recursive_recommendation_discovery():
    state = captured()
    pin = resource(state)
    state['initialReduxState']['resources'] = {'RecommendationResource': {'data': pin}}
    assert extract_pin_resource(document(state), PIN) is None
    assert extract_pin_resource('<main>Normal page</main>', PIN) is None


def test_resource_for_another_pin_cannot_supply_the_requested_image():
    state = captured()
    value = state['initialReduxState']['resources']['PinResource'].pop(resource_key(state))
    value['data']['id'] = '987654321'
    state['initialReduxState']['resources']['PinResource'][json.dumps([['id', '987654321']])] = value
    assert extract_pin_resource(document(state), PIN) is None


def test_query_and_resource_identity_must_match():
    state = captured()
    resource(state)['id'] = '987654321'
    with pytest.raises(SourceAdapterError, match='pin_resource_identity_conflict'):
        extract_pin_resource(document(state), PIN)


def test_data_matching_without_request_key_binding_is_rejected():
    state = captured()
    resources = state['initialReduxState']['resources']['PinResource']
    value = resources.pop(resource_key(state))
    resources[json.dumps([['id', '987654321']])] = value
    with pytest.raises(SourceAdapterError, match='pin_resource_identity_conflict'):
        extract_pin_resource(document(state), PIN)


@pytest.mark.parametrize('key', ['not-json', '[]', json.dumps([['id', ID], ['id', '987654321']]), json.dumps([['id', {'nested': ID}]])])
def test_malformed_or_duplicate_resource_parameters_fail_closed(key):
    state = captured()
    resources = state['initialReduxState']['resources']['PinResource']
    value = resources.pop(resource_key(state))
    resources[key] = value
    with pytest.raises(SourceAdapterError, match='pin_resource_state_invalid'):
        extract_pin_resource(document(state), PIN)


@pytest.mark.parametrize('url', ['https://evil.example/image.jpg', 'http://i.pinimg.com/a.jpg',
                                'https://user:secret@i.pinimg.com/a.jpg', 'https://i.pinimg.com:8080/a.jpg',
                                'https://i.pinimg.com/a.gif', 'https://i.pinimg.com/a.jpg#fragment'])
def test_untrusted_image_url_never_reaches_download(url):
    state = captured()
    resource(state)['images'] = {'orig': {'url': url, 'width': 1080, 'height': 1350}}
    state['initialReduxState']['pins'] = {}
    with pytest.raises(SourceAdapterError, match='pin_resource_images_missing'):
        extract_pin_resource(document(state), PIN)


def test_redux_pin_disagreement_is_not_silently_merged():
    state = captured()
    state['initialReduxState']['pins'][ID]['image_signature'] = 'foreign-signature'
    with pytest.raises(SourceAdapterError, match='pin_resource_identity_conflict'):
        extract_pin_resource(document(state), PIN)


def test_foreign_images_without_signature_are_still_conflicting():
    state = captured()
    state['initialReduxState']['pins'][ID].pop('image_signature', None)
    state['initialReduxState']['pins'][ID]['images'] = {'orig': {'url': 'https://i.pinimg.com/originals/foreign.jpg', 'width': 1200, 'height': 1600}}
    with pytest.raises(SourceAdapterError, match='pin_resource_identity_conflict'):
        extract_pin_resource(document(state), PIN)


def test_duplicate_matching_resource_must_be_consistent():
    state = captured()
    other = copy.deepcopy(resource(state))
    other['image_signature'] = 'foreign-signature'
    state['initialReduxState']['resources']['PinResource'][json.dumps([['id', ID], ['field_set_key', 'other']])] = {'data': other}
    with pytest.raises(SourceAdapterError, match='pin_resource_identity_conflict'):
        extract_pin_resource(document(state), PIN)


def test_duplicate_script_ids_and_duplicate_json_members_are_rejected():
    state = captured()
    extra = '<script id="__PWS_INITIAL_PROPS__" type="application/json">{}</script>'
    with pytest.raises(SourceAdapterError, match='pin_resource_state_invalid'):
        extract_pin_resource(document(state, extra), PIN)
    with pytest.raises(SourceAdapterError, match='pin_resource_state_invalid'):
        extract_pin_resource('<script id="__PWS_INITIAL_PROPS__" type="application/json">{"initialReduxState":{},"initialReduxState":{}}</script>', PIN)


def test_playwright_snapshot_uses_request_bound_resource_parser():
    from omnisignal.workbench.browser_collection import _PlaywrightBrowser
    fixture = FIXTURE.read_text(encoding='utf-8')
    class Page:
        def evaluate(self, expression):
            return {'url': PIN, 'title': 'SEO title', 'canonical_urls': [], 'detail_images': []}
        def content(self):
            return fixture
    transport = object.__new__(_PlaywrightBrowser)
    transport.page = Page()
    transport.access_status = None
    snapshot = transport.snapshot()
    assert snapshot['pin_resource']['native_id'] == ID
    assert snapshot['pin_resource']['images'][0]['width'] == 1080
    assert snapshot['access_status'] is None


def test_static_dependency_host_is_not_an_image_host():
    from omnisignal.workbench.source_adapters import SOURCE_CONFIGS, normalize_project
    assert 's.pinimg.com' in SOURCE_CONFIGS['pinterest']['hosts']
    assert 's.pinimg.com' not in SOURCE_CONFIGS['pinterest']['image_hosts']
    with pytest.raises(SourceAdapterError, match='project_images_missing'):
        normalize_project('pinterest', {'project_url': PIN, 'title': 'A public Pin',
            'images': [{'url': 'https://s.pinimg.com/webapp/not-a-project.jpg'}]})


def test_large_state_and_invalid_dimensions_are_rejected():
    with pytest.raises(SourceAdapterError, match='document_too_large'):
        extract_pin_resource('<script id="__PWS_INITIAL_PROPS__" type="application/json">' + (' ' * (MAX_STATE_BYTES + 1)) + '</script>', PIN)
    state = captured()
    resource(state)['images'] = {'orig': {'url': 'https://i.pinimg.com/a.jpg', 'width': True, 'height': 1350}}
    state['initialReduxState']['pins'] = {}
    with pytest.raises(SourceAdapterError, match='pin_resource_images_missing'):
        extract_pin_resource(document(state), PIN)
