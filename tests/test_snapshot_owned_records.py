"""Small ownership and CAS integration regressions; no production/model calls."""
from copy import deepcopy

import pytest

from test_snapshot_v3 import synthetic_inputs
from omnisignal.knowledge import snapshot_v3 as v3
from omnisignal.knowledge.release import KnowledgeError, make_record, verify_signature
from omnisignal.workbench import publishing


def test_local_string_sharing_preserves_full_values_and_canonical_bytes():
    import json
    from omnisignal.knowledge.release import canonical
    records = [json.loads('{"unknown":{"tag":"packaging-label","empty":"","unicode":"中文标签"},"long":"'+('x'*129)+'"}') for _ in range(4)]
    before = canonical(records)
    assert records[0]['unknown']['tag'] is not records[1]['unknown']['tag']
    v3._share_owned_strings(records)
    assert canonical(records) == before
    assert records[0]['unknown']['tag'] is records[1]['unknown']['tag']
    assert records[0]['unknown']['unicode'] is records[1]['unknown']['unicode']
    assert records[0]['long'] is not records[1]['long']
    other = json.loads('{"tag":"packaging-label"}')
    v3._share_owned_strings([other])
    assert other['tag'] is not records[0]['unknown']['tag']


def test_adapter_transfers_private_history_but_freezes_external_delta(tmp_path, monkeypatch):
    base = synthetic_inputs(tmp_path, 2)
    v3.publish_snapshot(**base)
    case = deepcopy(base['records'][1]['case'])
    case['revision'] = case['editorial']['publication_use_basis']['revision'] = 2
    case['editorial']['future_extension'] = {'nested': ['preserve me']}
    selected = [make_record(case)]
    expected = deepcopy(selected)
    stage = tmp_path / 'stage'
    for name, source in base['asset_sources'].items():
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    inventory = v3.snapshot_inventory
    history = []
    def capture_history(*args, **kwargs):
        result = inventory(*args, **kwargs)
        if not history:
            history.extend(result[0])
        return result
    monkeypatch.setattr(v3, 'snapshot_inventory', capture_history)
    parts = v3._parts
    seen = []
    def check_owned(records, objects):
        unchanged = next(item for item in records if item['case_id'] == history[0]['case_id'])
        assert unchanged is history[0]
        changed = next(item for item in records if item['case_id'] == selected[0]['case_id'])
        assert changed is not selected[0]
        assert changed['case']['editorial'] is not selected[0]['case']['editorial']
        seen.append(True)
        yield from parts(records, objects)
    monkeypatch.setattr(v3, '_parts', check_owned)
    def mutate_external():
        selected[0]['case']['title'] = 'caller mutated'
        selected[0]['case']['editorial']['future_extension']['nested'].append('untrusted change')
    result = publishing._publish_snapshot_assets(base['root'], selected, stage,
        base['private_key'], base['key_id'], base['recipient'], 'owned-second', mutate_external)
    manifest = v3.read_manifest(base['root'], result['release_id'])
    verify_signature(manifest, {base['key_id']: base['private_key'].public_key()})
    actual, _ = inventory(base['root'], manifest, verify_images=True)
    assert actual == [base['records'][0], expected[0]]
    assert len(seen) == 2
    assert manifest['request_hash'] == v3.request_hash(expected, base['recipient'])


def test_private_owned_core_still_validates_records(tmp_path):
    base = synthetic_inputs(tmp_path, 1)
    with pytest.raises(KnowledgeError):
        v3._publish_owned_snapshot(**{**base, 'records': [{}]})


def test_snapshot_cas_reads_use_verified_helper_and_reject_tampering(tmp_path, monkeypatch):
    base = synthetic_inputs(tmp_path, 1)
    first = v3.publish_snapshot(**base)
    reader = v3.read_verified_cas
    calls = []
    def tracked(path, sha, *, max_bytes):
        calls.append((path, sha))
        return reader(path, sha, max_bytes=max_bytes)
    monkeypatch.setattr(v3, 'read_verified_cas', tracked)
    second = v3.publish_snapshot(**{**base, 'release_id': 'reuse-second', 'asset_sources': {}})
    assert second['image_count'] == first['image_count'] == 1
    object_reads = [path for path, sha in calls if path.parent.name == 'objects']
    assert len(object_reads) >= 3  # preflight, write confirmation, independent inventory
    object_reads[0].write_bytes(b'corrupt')
    with pytest.raises(KnowledgeError, match='hash'):
        v3.publish_snapshot(**{**base, 'release_id': 'bad-third', 'asset_sources': {}})
    assert v3.read_snapshot_latest(base['root'])['release_id'] == 'reuse-second'
