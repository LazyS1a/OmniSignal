"""Compact parent case retention, complete equality guard, no production data."""
from copy import deepcopy
import gc
import json
import tracemalloc
import weakref

import pytest

from omnisignal.knowledge.release import read_latest
from omnisignal.workbench import publishing
from omnisignal.workbench.store import Conflict
from test_publish_short_transactions import publish
from test_workbench_auto_editorial import setup, asset, complete
from test_workbench_publication_use import enable


def reverse_keys(value):
    if isinstance(value, dict):
        return {key: reverse_keys(item) for key, item in reversed(list(value.items()))}
    if isinstance(value, list):
        return [reverse_keys(item) for item in value]
    return value


def test_complete_case_digest_preserves_dict_equality_and_sequence_order():
    cases = {'b': {'editorial': {'publication_use_basis': {'x': '值'}},
                   'unknown': {'nested': [1, True, None, 0.0, {'future': '🌊'}]}}, 'a': {}}
    digest = publishing._publication_cases_digest(cases)
    assert publishing._publication_cases_digest(reverse_keys(cases)) == digest
    equal = deepcopy(cases)
    equal['b']['unknown']['nested'][:2] = [True, 1.0]
    equal['b']['unknown']['nested'][3] = -0.0
    assert equal == cases and publishing._publication_cases_digest(equal) == digest
    changed = deepcopy(cases)
    changed['b']['unknown']['nested'][-1]['future'] = 'unknown field changed'
    assert publishing._publication_cases_digest(changed) != digest
    changed = deepcopy(cases)
    changed['b']['unknown']['nested'].reverse()
    assert publishing._publication_cases_digest(changed) != digest
    assert publishing._publication_cases_digest({'x': 2**60 + 1}) != publishing._publication_cases_digest({'x': float(2**60 + 1)})
    assert publishing._publication_cases_digest({'x': '1'}) != publishing._publication_cases_digest({'x': 1})


def test_missing_basis_keeps_none_and_does_not_erase_full_comparison():
    cases = {'missing-editorial': {}, 'missing-basis': {'editorial': {}},
             'explicit-none': {'editorial': {'publication_use_basis': None}}}
    digest, bases = publishing._publication_cases_snapshot(cases)
    assert bases == dict.fromkeys(cases)
    changed = deepcopy(cases)
    changed['missing-basis']['editorial']['publication_use_basis'] = None
    assert changed != cases
    assert publishing._publication_cases_digest(changed) != digest


def test_full_case_maps_are_released_and_only_basis_objects_remain():
    class CaseMap(dict):
        pass
    cases = CaseMap({'one': CaseMap({'editorial': {'publication_use_basis': {'sha256': 'a'*64}},
                                   'large_unknown': ['metadata' * 1000]})})
    map_ref, case_ref = weakref.ref(cases), weakref.ref(cases['one'])
    digest, bases = publishing._publication_cases_snapshot(cases)
    del cases
    assert map_ref() is None and case_ref() is None
    assert digest and bases['one']['sha256'] == 'a'*64


def test_synthetic_1000_case_retained_memory_is_bounded_to_basis():
    gc.collect()
    tracemalloc.start()
    cases = {str(index): {'editorial': {'publication_use_basis': {'asset_id': str(index), 'sha256': f'{index:064x}'}},
                         'unknown_text': ('case-' + str(index)) * 1500} for index in range(1000)}
    before = tracemalloc.get_traced_memory()[0]
    digest, bases = publishing._publication_cases_snapshot(cases)
    del cases
    after, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print('case_snapshot_memory=' + json.dumps({'count': 1000, 'before': before, 'after': after, 'peak': peak,
                                               'scope': 'synthetic live Python allocations, not RSS'}))
    assert digest and len(bases) == 1000
    assert after < before / 5


def two_ready(setup):
    store, analysis, auto, _, _ = setup
    first, _ = complete(store, analysis, auto, asset(store, 1))
    second, _ = complete(store, analysis, auto, asset(store, 2))
    auto.tick(); enable(auto)
    prior = publish(store, auto, first)
    return store, auto, first, second, prior


@pytest.mark.parametrize('change', ['unknown-field', 'removed-case', 'added-case'])
def test_shadow_complete_content_or_inventory_change_rejected(setup, monkeypatch, change):
    store, auto, first, second, prior = two_ready(setup)
    original = publishing.current_publication_cases
    def read(root):
        cases = original(root)
        if root != store.root / 'published':
            if change == 'unknown-field':
                cases[first['id']]['future_extension'] = {'nested': 'must remain covered'}
            elif change == 'removed-case':
                cases.pop(first['id'])
            else:
                cases['unexpected-case'] = deepcopy(cases[first['id']])
        return cases
    monkeypatch.setattr(publishing, 'current_publication_cases', read)
    with pytest.raises(Conflict, match='publication baseline changed'):
        publish(store, auto, second)
    assert read_latest(store.root / 'published')['release_id'] == prior['version']
    with store.db() as db:
        assert db.execute('SELECT COUNT(*) FROM releases').fetchone()[0] == 1


def test_shadow_key_order_is_still_accepted(setup, monkeypatch):
    store, auto, _, second, _ = two_ready(setup)
    original = publishing.current_publication_cases
    monkeypatch.setattr(publishing, 'current_publication_cases',
                        lambda root: original(root) if root == store.root / 'published' else reverse_keys(original(root)))
    assert publish(store, auto, second)['status'] == 'published'


def test_missing_historical_basis_still_rejected(setup, monkeypatch):
    store, auto, first, second, prior = two_ready(setup)
    original = publishing.current_publication_cases
    def read(root):
        cases = original(root)
        cases[first['id']]['editorial'].pop('publication_use_basis')
        return cases
    monkeypatch.setattr(publishing, 'current_publication_cases', read)
    with pytest.raises(Conflict, match='用途依据已变化'):
        publish(store, auto, second)
    assert read_latest(store.root / 'published')['release_id'] == prior['version']


def test_withdrawal_arriving_after_build_still_blocks_activation(setup, monkeypatch):
    store, auto, first, second, prior = two_ready(setup)
    original_publish, original_withdrawn = publishing.publish_assets, publishing._withdrawn
    after_build = [False]
    def prepare(*args, **kwargs):
        result = original_publish(*args, **kwargs)
        after_build[0] = True
        return result
    monkeypatch.setattr(publishing, 'publish_assets', prepare)
    monkeypatch.setattr(publishing, '_withdrawn', lambda directory: original_withdrawn(directory) | ({first['id']} if after_build[0] else set()))
    with pytest.raises(Conflict, match='publication withdrawals changed'):
        publish(store, auto, second)
    assert read_latest(store.root / 'published')['release_id'] == prior['version']
