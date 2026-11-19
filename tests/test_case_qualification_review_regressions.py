"""Independent review regressions using real local SQLite and Ed25519 fixtures."""
import pytest

from test_case_qualification import setup, link, publish, evaluate, events
from omnisignal.workbench import case_qualification as q, project_cases


def test_historical_pending_then_qualified_then_live_never_becomes_new_first(setup):
    store, item, _, _ = setup
    case = link(store, item, historical=True, hero=False)
    publish(setup)
    checked = evaluate(setup, case)
    assert not checked['qualified'] and checked['historical_only']
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        current = project_cases.get_case(db, case['id'])
        project_cases.set_roles(db, case['id'], current['revision'], {item['id']: 'hero'}, at='2026-11-11T01:00:00Z')
    checked = evaluate(setup, case)
    assert checked['qualified'] and checked['historical_only']
    case = link(store, item, historical=False)
    assert evaluate(setup, case)['qualified']
    history = events(store, case)
    assert history.count('first_observed_qualified') == 1
    assert 'first_qualified' not in history


@pytest.mark.parametrize('damage', ['delete', 'mutate'])
def test_cached_qualification_does_not_survive_damaged_manifest(setup, damage):
    store, item, root, _ = setup
    case = link(store, item)
    release = publish(setup)
    assert evaluate(setup, case)['qualified']
    path = root / 'releases' / release['version'] / 'manifest.json'
    if damage == 'delete':
        path.unlink()
    else:
        path.write_bytes(path.read_bytes().replace(b'"signature"', b'"invalid_signature"'))
    before = events(store, case)
    with store.db() as db:
        cached = q.state(db, case['id'], store=store)
    assert cached['qualified'] is False and cached['status'] == 'stale'
    assert events(store, case) == before  # Read-only monitoring never writes events.
    assert evaluate(setup, case)['qualified'] is False
