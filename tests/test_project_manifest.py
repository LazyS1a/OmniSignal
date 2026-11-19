"""Offline collector contract checks; no production/source requests."""
import json

import pytest

from omnisignal.workbench.project_manifest import SOURCES, candidate_key, observe, observe_cloud_article, reconcile


def snapshot(n=5, **overrides):
    values = dict(source_id='potw', project_id='existing-project-id',
                  observed_at='2026-11-13T02:00:00Z', parser_version='fixture-v1',
                  page_sha256='a' * 64,
                  candidates=[{'url': f'https://example.test/{i}.jpg', 'basis': 'project-detail'} for i in range(n)],
                  parser_exhausted=True, pagination_exhausted=True)
    return observe(**(values | overrides))


def records(manifest, count=None, state='verified', **overrides):
    return [dict(source_id=manifest['source_id'], project_id=manifest['project_id'],
                 candidate_key=c['key'], state=state, image_sha256='b' * 64,
                 receipt_id='durable-receipt', relationship_confirmed=True, **overrides)
            for c in manifest['candidates'][:count]]


@pytest.mark.parametrize('source', sorted(SOURCES))
def test_seven_sources_three_receipts_do_not_complete_five_candidates(source):
    m = snapshot(source_id=source)
    report = reconcile(m, records(m, 3))
    assert report['coverage_state'] == 'partial'
    assert report['verified_count'] == 3
    assert report['download_keys'] == [c['key'] for c in m['candidates'][3:]]
    assert reconcile(m, records(m))['coverage_state'] == 'snapshot_complete'


@pytest.mark.parametrize('kwargs,state', [
    ({'parser_exhausted': False}, 'partial'),
    ({'pagination_exhausted': False}, 'partial'),
    ({'continuation_present': True}, 'partial'),
    ({'issues': ['unsupported_module']}, 'partial'),
    ({'stop_reason': 'legacy_three_image_sample'}, 'truncated'),
    ({'stop_reason': 'request_budget'}, 'truncated'),
    ({'stop_reason': 'robots_denied'}, 'blocked'),
    ({'stop_reason': 'access_denied'}, 'blocked'),
    ({'stop_reason': 'rate_limited'}, 'blocked'),
])
def test_counts_cannot_override_missing_or_contradictory_evidence(kwargs, state):
    m = snapshot(**kwargs)
    report = reconcile(m, records(m))
    assert report['coverage_state'] == state
    assert report['expected_count'] is None
    assert report['rediscovery_required']


def test_unknown_upload_must_reconcile_not_retry_and_downloaded_uses_spool():
    m = snapshot(3)
    rows = records(m)
    rows[0]['state'] = 'upload_unknown'
    rows[1]['state'] = 'downloaded'
    report = reconcile(m, rows)
    assert report['acquired_count'] == 3 and report['verified_count'] == 1
    assert report['download_keys'] == []
    assert report['upload_keys'] == [m['candidates'][1]['key']]
    assert report['reconcile_keys'] == [m['candidates'][0]['key']]
    assert report['stop_reason'] == 'upload_unknown'


def test_limits_explicit_and_no_invented_candidates():
    m = snapshot(101, candidate_limit=100)
    assert m['discovered_count'] == 101 and len(m['candidates']) == 100
    assert len(m['observed_candidates']) == 101
    assert m['observed_candidates'][-1]['url'] == 'https://example.test/100.jpg'
    assert reconcile(m, records(m))['coverage_state'] == 'truncated'
    m = snapshot(8)
    report = reconcile(m, project_budget=3)
    assert len(report['download_keys']) == 3
    assert report['coverage_state'] == 'truncated'
    assert report['stop_reason'] == 'project_budget'
    assert snapshot(100)['discovery_state'] == 'snapshot_complete'


def test_restart_json_and_incremental_new_observation_preserve_receipts():
    previous = snapshot(3)
    rows = json.loads(json.dumps(records(previous)))
    current = json.loads(json.dumps(snapshot(5)))
    assert reconcile(current, rows)['download_keys'] == [c['key'] for c in current['candidates'][3:]]
    # A new source-item relationship is required even for identical content.
    other = snapshot(5, project_id='different-project')
    with pytest.raises(ValueError, match='relationship_conflict'):
        reconcile(other, rows)
    assert len(reconcile(other)['download_keys']) == 5


def test_verified_requires_relationship_and_receipt_even_when_sha_duplicate():
    m = snapshot(1)
    for field, value in [('relationship_confirmed', False), ('receipt_id', ''), ('image_sha256', 'invalid')]:
        rows = records(m)
        rows[0][field] = value
        with pytest.raises(ValueError, match='proof_missing'):
            reconcile(m, rows)


def test_rejected_not_fake_verified_or_requeued_without_revalidation():
    m = snapshot(1)
    rows = records(m, state='rejected', reason='invalid_image')
    result = reconcile(m, rows)
    assert result['coverage_state'] == 'partial'
    assert result['rejected_count'] == 1 and result['verified_count'] == 0
    assert not result['download_keys']
    rows[0]['state'] = 'retryable'
    assert len(reconcile(m, rows)['download_keys']) == 1


def test_blocked_stops_new_work_but_preserves_unknown_reconciliation():
    m = snapshot(2, stop_reason='robots_denied')
    rows = records(m, 1, state='upload_unknown')
    result = reconcile(m, rows)
    assert not result['download_keys'] and not result['upload_keys']
    assert len(result['reconcile_keys']) == 1


def test_integrity_ambiguity_and_input_validation():
    m = snapshot(1)
    m['discovered_count'] += 1
    with pytest.raises(ValueError, match='integrity'):
        reconcile(m)
    m = snapshot(1)
    rows = records(m)
    with pytest.raises(ValueError, match='invalid_manifest_record'):
        reconcile(m, rows + rows)
    for budget in (0, -1, True, 1001):
        with pytest.raises(ValueError, match='budget'):
            reconcile(m, project_budget=budget)
    with pytest.raises(ValueError, match='timestamp'):
        snapshot(observed_at='2026-11-13T02:00:00')
    assert snapshot(0)['discovery_state'] == 'partial'


def test_same_observed_url_dedupes_only_inside_this_snapshot():
    c = {'url': 'https://example.test/image.jpg', 'basis': 'project-detail'}
    m = snapshot(candidates=[c, c])
    assert m['candidate_count'] == 1
    assert m['candidates'][0]['key'] == candidate_key(c['url'])


@pytest.mark.parametrize('source,count,state', [('adsofbrands', 6, 'truncated'),
    ('potw', 8, 'truncated'), ('adsofbrands', 3, 'partial'), ('potw', 3, 'partial'),
    ('bpando', 9, 'partial'), ('itsnicethat', 9, 'partial')])
def test_cloud_bridge_preserves_observed_sequence_and_never_claims_end(source, count, state):
    candidates = [{'url': f'https://example.test/{i}.jpg'} for i in reversed(range(count))]
    m = observe_cloud_article(source_id=source, project_id='existing-id',
        observed_at='2026-11-13T02:00:00Z', article={'candidates': candidates}, document=b'<html/>')
    assert [c['url'] for c in m['candidates']] == [c['url'] for c in candidates]
    assert m['discovery_state'] == state
    assert reconcile(m, records(m))['coverage_state'] == state


def test_disappeared_candidate_does_not_hide_unknown_upload():
    old = snapshot(2)
    rows = records(old)
    rows[1]['state'] = 'upload_unknown'
    result = reconcile(snapshot(1), rows)
    assert result['reconcile_keys'] == [old['candidates'][1]['key']]
    assert result['download_keys'] == []
