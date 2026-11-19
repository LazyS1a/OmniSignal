"""Offline checks of diagnostic honesty and read-only preparation boundaries."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('pilot_readiness', ROOT / 'scripts/pilot_readiness.py')
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def snapshot():
    return {'finished_at': '2026-10-25T13:00:00+00:00', 'omni': {
        'ready': True, 'worker': {'enabled': True, 'status': 'healthy'},
        'analysis': {'request_limit': 3, 'used': 1},
        'releases': [{'status': 'published', 'release_id': 'release-4', 'sequence': 4},
                     {'status': 'withdrawn', 'sequence': 1}],
        'assets': [{'id': 'fixture', 'technical_fixture': True, 'status': 'accepted'},
                   {'id': 'one', 'technical_fixture': False, 'source_id': 'source', 'project_id': 'same',
                    'status': 'pending', 'permissions': {'display': 'unknown', 'export': 'unknown'}},
                   {'id': 'two', 'technical_fixture': False, 'source_id': 'source', 'project_id': 'same',
                    'status': 'pending', 'permissions': {'display': 'unknown', 'export': 'unknown'}}]},
        'nova': {'enabled': True, 'syncConfigured': True, 'activeRelease': {'id': 'release-4', 'sequence': 4},
                 'withdrawalSequence': 1, 'lastSyncAt': '2026-10-25T12:58:00Z', 'error_present': False}}


def test_technical_success_never_becomes_business_or_hash_acceptance():
    result = pilot.assess(snapshot())
    assert result['release_id_and_sequence_match'] is True
    assert result['withdrawal_sequence_match'] is True
    assert result['sync_fresh_within_15_minutes'] is True
    assert result['manifest_hash_match'] is None
    assert result['withdrawal_hash_match'] is None
    assert result['independent_withdrawal_check_freshness'] is None
    assert result['candidate_image_count'] == 2
    assert result['candidate_source_group_count'] == 1
    assert result['formal_business_cases_verified'] == 0
    assert result['continuous_observation_days_verified'] == 0
    assert result['analysis_remaining'] == 2


@pytest.mark.parametrize('change', ['id', 'sequence', 'missing'])
def test_version_mismatch_fails_closed(change):
    data = snapshot()
    if change == 'missing':
        data['nova']['activeRelease'] = None
    else:
        data['nova']['activeRelease'][change] = 'wrong'
    assert pilot.assess(data)['release_id_and_sequence_match'] is (None if change == 'missing' else False)


@pytest.mark.parametrize('date', [None, 'invalid', '2026-10-25T12:00:00Z', '2026-10-26T13:00:00Z', '2026-10-25T12:58:00'])
def test_stale_future_and_unparseable_dates_are_not_fresh(date):
    data = snapshot()
    data['nova']['lastSyncAt'] = date
    assert pilot.assess(data)['sync_fresh_within_15_minutes'] is False


def test_missing_component_does_not_claim_zero_inventory():
    result = pilot.assess({'finished_at': '2026-10-25T13:00:00+00:00'})
    assert result['candidate_image_count'] is None
    assert result['asset_count'] is None
    assert result['omni_ready'] is None
    assert result['technical_observation'] == 'partial'


def test_current_error_is_degraded_even_with_matching_recent_replica():
    data = snapshot()
    data['nova']['error_present'] = True
    result = pilot.assess(data)
    assert result['release_id_and_sequence_match'] is True
    assert result['sync_without_reported_error'] is False
    assert result['technical_observation'] == 'degraded'


def test_missing_nova_cannot_be_reported_as_withdrawal_mismatch():
    data = snapshot()
    del data['nova']
    result = pilot.assess(data)
    assert result['withdrawal_sequence_match'] is None
    assert result['technical_observation'] == 'partial'


@pytest.mark.parametrize('path', ['/workbench/api/publish', '/workbench/api/assets/id/analysis', '/api/workspaces/id/inspiration/chat', '/api/workspaces/id/inspiration/sync'])
def test_business_posts_are_rejected_before_network(path):
    client = pilot.Client('http://127.0.0.1:1')
    with pytest.raises(pilot.ProbeError, match='BUSINESS_WRITE_FORBIDDEN'):
        client.request(path, {})


@pytest.mark.parametrize('origin', ['http://example.org', 'https://user:secret@example.org', 'https://example.org/path', 'https://example.org?token=secret'])
def test_no_plaintext_remote_credentials_or_origins_with_secrets(origin):
    with pytest.raises(pilot.ProbeError):
        pilot.Client(origin)


@pytest.mark.parametrize('value', ['=HYPERLINK("bad")', ' +SUM(1,2)', '\t123', '\n@x', '-123', '@x'])
def test_csv_does_not_execute_source_titles_as_formulas(value):
    assert pilot.csv_cell(value).startswith("'")


def test_signed_query_is_not_written_to_ledger():
    assert pilot.canonical_url('https://example.org/page?token=secret#private') == 'https://example.org/page'
    assert pilot.canonical_url('https://user:secret@example.org/page') == ''


def test_preparation_dataset_remains_unjudged_and_placeholder_searches_skipped():
    data = json.loads((ROOT / 'docs/pilot-preparation-20261025/evaluation-queries.json').read_text(encoding='utf-8'))
    queries = pilot.validate_queries(data)
    assert len([q for q in queries if q['search_query_ready']]) == 16
    assert len([q for q in queries if not q['search_query_ready']]) == 4
    data['queries'][0]['gold_case_ids'] = ['fabricated']
    with pytest.raises(pilot.ProbeError, match='PREPARATION_REQUIRES_UNJUDGED_QUERIES'):
        pilot.validate_queries(data)


def test_collect_nova_never_sends_placeholder_query_or_scores_results():
    class FakeClient:
        calls = []
        def request(self, path):
            self.calls.append(path)
            return {'activeRelease': {'id': 'release'}, 'withdrawalSequence': 1,
                    'cases': [{'caseId': 'fixture', 'revision': 1, 'title': 'TEST'}]}
    client = FakeClient()
    queries = [{'query_id': 'ready', 'search_query': '包装', 'search_query_ready': True},
               {'query_id': 'wait', 'search_query': 'DO_NOT_SEND', 'search_query_ready': False}]
    result = pilot.collect_nova(client, 'workspace', queries, {'fixture'})
    assert len(client.calls) == 3
    assert all('DO_NOT_SEND' not in path for path in client.calls)
    assert result['search_observations'][0]['nonfixture_result_count'] == 0
    assert all(o['business_score'] is None for o in result['search_observations'])


def test_snapshot_directory_is_never_overwritten(tmp_path):
    with pytest.raises(FileExistsError):
        pilot.write_reports(snapshot(), tmp_path)


def test_query_from_different_version_cannot_mix_into_baseline():
    class FakeClient:
        def request(self, path):
            return {'activeRelease': {'id': 'other' if '?' in path else 'baseline'},
                    'withdrawalSequence': 1, 'cases': []}
    with pytest.raises(pilot.ProbeError, match='NOVA_VERSION_CHANGED_RETRY_SNAPSHOT'):
        pilot.collect_nova(FakeClient(), 'workspace', [{'query_id': 'one', 'search_query': 'text', 'search_query_ready': True}], set())


def test_missing_component_report_says_unknown_not_none_count(tmp_path):
    pilot.write_reports({'finished_at': '2026-10-25T13:00:00+00:00'}, tmp_path / 'report')
    report = (tmp_path / 'report/状态报告.md').read_text(encoding='utf-8')
    assert '未取得' in report and '未核验' in report
    assert 'None' not in report
