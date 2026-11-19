"""Offline identity tests. Real sanitized Huaban fixture, other parser fixtures synthetic.

These tests do not prove current site availability or real project completeness.
"""
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from omnisignal.workbench.automatic_sources import evidence, parse_behance, parse_huaban, parse_zcool
from omnisignal.workbench.collection import project_id
from omnisignal.workbench.project_identity import describe_import, parsed_manifest, sampled_manifest
from omnisignal.workbench.store import Conflict


DATA = b'offline-image-content'
SHA = hashlib.sha256(DATA).hexdigest()
URLS = {
    'adsofbrands': 'https://adsofbrands.net/en/ads/fixture/123',
    'potw': 'https://packagingoftheworld.com/2026/10/fixture.html',
    'bpando': 'https://bpando.org/2026/10/23/fixture/',
    'itsnicethat': 'https://www.itsnicethat.com/articles/fixture',
    'huaban': 'https://huaban.com/pins/123/',
    'zcool': 'https://www.zcool.com.cn/work/ABC=.html',
    'behance': 'https://www.behance.net/gallery/123/Fixture',
}


def meta(source='behance', *, proof=True):
    url = URLS[source]
    result = {'source_id': source, 'source_url': url, 'project_id': project_id(source, url),
              'source_image_url': 'https://mir-s3-cdn-cf.behance.net/project_modules/source/fixture.png?signature=one'}
    if proof:
        native = 'ABC=' if source == 'zcool' else '123'
        result['collection_evidence'] = evidence({**result, 'native_id': native},
                                                {'url': result['source_image_url'], 'basis': 'project-detail'}, DATA)
    return result


@pytest.mark.parametrize('source,kind', [('adsofbrands', 'ad_entry'), ('potw', 'project'), ('bpando', 'article'),
                                       ('itsnicethat', 'article'), ('huaban', 'pin'), ('zcool', 'project'), ('behance', 'project')])
def test_seven_source_url_identity_is_not_independent_case_qualification(source, kind):
    described = describe_import(meta(source, proof=False), SHA)
    assert described['item_kind'] == kind
    assert described['identity_status'] == 'provisional'
    assert described['manifest']['coverage_state'] == 'unknown'
    assert 'independent_project' not in described
    assert described['native_project_id'].startswith('url:') == (source in {'potw', 'bpando', 'itsnicethat'})


@pytest.mark.parametrize('source', ['huaban', 'zcool', 'behance', 'adsofbrands'])
def test_complete_bound_evidence_verifies_only_source_item(source):
    described = describe_import(meta(source), SHA)
    assert described['identity_status'] == 'verified'
    assert described['manifest']['coverage_state'] == 'unknown'


@pytest.mark.parametrize('key,value', [
    ('source_id', 'huaban'), ('native_id', 'other'), ('project_id', 'other'),
    ('page_url', 'https://www.behance.net/gallery/999/Other'),
    ('page_url', 'https://evil.example/gallery/123/Fixture'),
    ('image_sha256', '0' * 64), ('image_url_sha256', '0' * 64),
])
def test_supplied_evidence_contradictions_rejected(key, value):
    value_meta = meta()
    value_meta['collection_evidence'][key] = value
    with pytest.raises(Conflict, match='project_evidence_conflict'):
        describe_import(value_meta, SHA)


def test_actual_import_sha_is_authority():
    with pytest.raises(Conflict, match='project_evidence_conflict'):
        describe_import(meta(), '1' * 64)


def test_legacy_id_changed_with_matching_forged_evidence_still_rejected():
    value = meta()
    value['project_id'] = value['collection_evidence']['project_id'] = 'forged'
    with pytest.raises(Conflict, match='project_evidence_conflict'):
        describe_import(value, SHA)


@pytest.mark.parametrize('removed', ['source_id', 'native_id', 'project_id', 'page_url', 'image_sha256', 'image_url_sha256'])
def test_partial_evidence_remains_provisional(removed):
    value = meta()
    del value['collection_evidence'][removed]
    assert describe_import(value, SHA)['identity_status'] == 'provisional'


@pytest.mark.parametrize('source,url', [('huaban', 'https://huaban.com/boards/123/'),
                                     ('huaban', 'https://huaban.com/'),
                                     ('behance', 'https://www.behance.net/search/projects'),
                                     ('bpando', ''), ('zcool', 'https://unrelated.example/work/ABC=.html')])
def test_unknown_legacy_or_collection_container_does_not_invent_project(source, url):
    value = meta(source, proof=False)
    value['source_url'] = url
    assert describe_import(value, SHA, historical=True) is None


def test_board_with_claimed_pin_proof_is_conflicting_not_silent_unknown():
    value = meta('huaban')
    value['source_url'] = 'https://huaban.com/boards/123/'
    with pytest.raises(Conflict, match='project_evidence_conflict'):
        describe_import(value, SHA)


def test_missing_legacy_id_stays_empty_and_observation_key_stable_on_legacy_enrichment():
    value = meta(proof=False)
    other = deepcopy(value)
    del other['project_id']
    a, b = describe_import(value, SHA), describe_import(other, SHA)
    assert b['legacy_project_id'] == ''
    assert a['observation_key'] == b['observation_key']


def test_signature_and_clock_rotation_do_not_create_observation_or_project():
    value = meta()
    original = describe_import(value, SHA)
    value['source_image_url'] = value['source_image_url'].replace('one', 'two')
    proof = value['collection_evidence']
    proof['image_url_sha256'] = hashlib.sha256(value['source_image_url'].encode()).hexdigest()
    proof['observed_at'] = '2027-01-01T00:00:00Z'
    value['source_url'] += '?tracking=new#fragment'
    assert describe_import(value, SHA) == original
    assert 'signature' not in json.dumps(original)
    assert 'observed_at' not in json.dumps(original)


def test_manifest_is_immutable_input_and_meaningful_observation_change():
    value = meta()
    value['project_manifest'] = parsed_manifest('behance', 12)
    before = deepcopy(value)
    a = describe_import(value, SHA)
    assert value == before
    value['project_manifest'] = parsed_manifest('behance', 13)
    b = describe_import(value, SHA)
    assert a['native_project_id'] == b['native_project_id']
    assert a['observation_key'] != b['observation_key']


def test_sample_and_parser_caps_are_not_complete():
    three, six, hundred = sampled_manifest(3), sampled_manifest(8), parsed_manifest('behance', 100)
    assert three['coverage_state'] == 'partial'
    assert three['truncation_reason'] == 'legacy_three_image_sample'
    assert six['coverage_state'] == 'truncated' and six['candidate_count'] == 6
    assert hundred['coverage_state'] == 'truncated' and hundred['truncation_reason'] == 'parser_candidate_limit'
    assert parsed_manifest('huaban', 1)['coverage_state'] == 'partial'


def test_client_complete_claim_downgraded_even_with_verified_identity():
    value = meta()
    value['project_manifest'] = {**parsed_manifest('behance', 1), 'coverage_state': 'snapshot_complete', 'expected_count': 1}
    manifest = describe_import(value, SHA)['manifest']
    assert manifest['coverage_state'] == 'partial'
    assert manifest['truncation_reason'] == 'complete_unproven'


@pytest.mark.parametrize('change', [{'unexpected': 'private'}, {'coverage_state': []}, {'basis': {}},
                                  {'truncation_reason': {}}, {'candidate_count': True}, {'candidate_count': 10001},
                                  {'expected_count': -1}, {'candidate_count': 3}, {'expected_count': 0}])
def test_invalid_manifest_rejected_with_static_error(change):
    value = meta()
    value['project_manifest'] = {**parsed_manifest('behance', 1), **change}
    with pytest.raises(Conflict, match='^invalid_project_manifest$'):
        describe_import(value, SHA)


def test_unknown_manifest_and_historical_flag_never_claim_completeness():
    value = meta()
    assert describe_import(value, SHA, historical=True)['manifest'] == {
        'coverage_state': 'unknown', 'discovered_count': None, 'expected_count': None,
        'candidate_count': None, 'truncation_reason': None, 'basis': 'legacy_unknown'}


def test_non_seven_source_ignored():
    assert describe_import({'source_id': 'pinterest'}, 'not-a-sha') is None


def test_real_sanitized_huaban_feed_is_preview_not_complete_project():
    fixture = Path(__file__).parent / 'fixtures' / 'huaban_feed_sanitized.html'
    projects = parse_huaban(fixture.read_text(encoding='utf-8'))
    assert projects
    for project in projects:
        candidate = project['images'][0]
        value = {**project, 'source_image_url': candidate['url'],
                 'collection_evidence': evidence(project, candidate, DATA)}
        described = describe_import(value, SHA)
        assert described['item_kind'] == 'pin'
        assert described['identity_status'] == 'provisional'
        assert described['manifest']['coverage_state'] == 'unknown'


@pytest.mark.parametrize('source', ['behance', 'zcool'])
def test_existing_detail_parsers_bind_synthetic_project_fixture(source):
    url = URLS[source]
    if source == 'behance':
        image = 'https://mir-s3-cdn-cf.behance.net/project_modules/source/fixture.png'
        state = {'project': {'project': {'id': 123, 'modules': [{'src': image}, {'src': image.replace('fixture', 'two')}]}}}
        document = '<meta property="og:url" content="' + url + '"><script id="beconfig-store_state">' + json.dumps(state) + '</script>'
        project = parse_behance(document, url)
    else:
        image = 'https://img.zcool.cn/community/fixture.png?saveexif'
        document = '<link rel="canonical" href="' + url + '"><img data-src="' + image + '">'
        project = parse_zcool(document, url)
    for candidate in project['images']:
        value = {**project, 'source_image_url': candidate['url'],
                 'collection_evidence': evidence(project, candidate, DATA),
                 'project_manifest': parsed_manifest(source, len(project['images']))}
        described = describe_import(value, SHA)
        assert described['identity_status'] == 'verified'
        assert described['manifest']['coverage_state'] == 'partial'


def test_executor_passes_manifest_without_changing_twenty_image_limit():
    spec = importlib.util.spec_from_file_location('identity_progress_fixture', Path(__file__).parent / 'test_source_progress_v21.py')
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    class Client(fixtures.Client):
        def post(self, source, action, body):
            if action == 'assets':
                assert body['project_manifest'] == parsed_manifest('zcool', 100)
            return super().post(source, action, body)
    client = Client()
    reader, result = fixtures.run(client, list(range(100)))
    assert len(reader.downloaded) == len(client.uploads) == 20
    assert result['report_confirmed']


def test_cloud_sampler_passes_truncation_without_changing_calls_or_sample(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('identity_cloud_fixture', Path(__file__).parent / 'test_workbench_collection.py')
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    # Test the unchanged legacy sampler, independent of the invoking shell's
    # production quota settings and wall-clock boundary / lease timing.
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '0')
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS', raising=False)
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS', raising=False)
    clock = lambda: 1_700_000_000
    store = fixtures.Store(tmp_path / 'store', clock=clock)
    plan = store.create_plan({'name': 'Offline sample', 'source_id': 'bpando', 'request_limit': 50}, 'test')
    network = fixtures.FakeNetwork()
    seen, import_errors = [], []
    original = store.import_asset
    def capture(value, *args, **kwargs):
        seen.append(deepcopy(value['project_manifest']))
        try:
            return original(value, *args, **kwargs)
        except Exception as exc:
            # Fixture-only diagnostics: collection intentionally collapses
            # ValueError into a run reason, so retain the actual failing stage.
            import_errors.append({'type': type(exc).__name__, 'reason': str(exc)})
            raise
    monkeypatch.setattr(store, 'import_asset', capture)
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_PROJECT_LIMIT', '2')
    fixtures.enable(store, plan)
    worker = fixtures.WorkbenchCollector(store, fetcher_factory=network.factory, clock=clock)
    result = worker.sweep()[0]
    assert result['imported'] == 6 and len(network.calls) == 10, {
        'run': result, 'request_count': len(network.calls), 'import_errors': import_errors,
        'manifests_observed': len(seen),
    }
    assert seen == [sampled_manifest(4)] * 6
    assert all(item['coverage_state'] == 'truncated' for item in seen)


def test_verified_native_identity_survives_supported_page_host_alias():
    value = meta('huaban')
    original = describe_import(value, SHA)
    value['source_url'] = value['source_url'].replace('huaban.com', 'www.huaban.com')
    assert describe_import(value, SHA) == original


def test_observation_output_hash_only_excludes_legacy_id():
    result = describe_import(meta(), SHA)
    facts = {k: v for k, v in result.items() if k not in {'legacy_project_id', 'observation_key'}}
    actual = hashlib.sha256(json.dumps(facts, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert actual == result['observation_key']
