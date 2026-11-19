import weakref
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_snapshot_v3 import synthetic_inputs
from omnisignal.knowledge import snapshot_v3 as v3, decode_success_cache as cache
from omnisignal.knowledge.release import KnowledgeError


def fresh_cache(monkeypatch):
    monkeypatch.setenv(cache.ENV, 'true')
    cache.clear()
    with v3._IMAGE_CACHE_LOCK: v3._IMAGE_CACHE.clear()


def test_streaming_prevalidation_drops_records_and_reuses_actual_pixel_proof(tmp_path, monkeypatch):
    base = synthetic_inputs(tmp_path, 3)
    manifest = v3.publish_snapshot(**base)
    fresh_cache(monkeypatch)
    refs = []
    part_reader = v3.validate_part
    class Record(dict): pass
    def tracked_part(*args, **kwargs):
        part = part_reader(*args, **kwargs)
        part['records'] = [Record(r) for r in part['records']]
        refs.extend(weakref.ref(r) for r in part['records'])
        return part
    monkeypatch.setattr(v3, 'validate_part', tracked_part)
    validator = v3.validate_object
    def check_no_record_graph(*args, **kwargs):
        assert all(ref() is None for ref in refs)
        return validator(*args, **kwargs)
    monkeypatch.setattr(v3, 'validate_object', check_no_record_graph)
    result = v3.prevalidate_snapshot_images(base['root'], {base['key_id']:base['private_key'].public_key()}, base['recipient'])
    assert result == {'records':3, 'images':manifest['image_count']}
    decoded = cache.cache_stats()['pixel_decode_successes']
    assert decoded == manifest['image_count']
    monkeypatch.setattr(v3, 'validate_part', part_reader)
    monkeypatch.setattr(v3, 'validate_object', validator)
    v3.snapshot_inventory(base['root'], manifest, verify_images=True)
    assert cache.cache_stats()['pixel_decode_successes'] == decoded
    object_path = next((v3.storage(base['root'])/'objects').iterdir())
    object_path.write_bytes(b'changed after successful validation')
    with pytest.raises(KnowledgeError):
        v3.snapshot_inventory(base['root'], manifest, verify_images=True)


def test_prevalidation_rejects_changed_signing_key_before_decode(tmp_path, monkeypatch):
    base = synthetic_inputs(tmp_path, 1)
    v3.publish_snapshot(**base)
    fresh_cache(monkeypatch)
    with pytest.raises(KnowledgeError):
        v3.prevalidate_snapshot_images(base['root'], {base['key_id']:Ed25519PrivateKey.generate().public_key()}, base['recipient'])
    assert cache.cache_stats()['pixel_decode_attempts'] == 0


def test_prevalidation_keeps_recipient_boundary(tmp_path, monkeypatch):
    base = synthetic_inputs(tmp_path, 1)
    v3.publish_snapshot(**base)
    fresh_cache(monkeypatch)
    with pytest.raises(KnowledgeError, match='scope'):
        v3.prevalidate_snapshot_images(base['root'], {base['key_id']:base['private_key'].public_key()}, {})
    assert cache.cache_stats()['pixel_decode_attempts'] == 0


def test_prevalidation_rejects_pointer_tampering_before_decode(tmp_path, monkeypatch):
    import json
    base = synthetic_inputs(tmp_path, 1)
    v3.publish_snapshot(**base)
    pointer = v3.storage(base['root'])/'latest.json'
    value = json.loads(pointer.read_text()); value['manifest_sha256'] = '0'*64
    pointer.write_text(json.dumps(value))
    fresh_cache(monkeypatch)
    with pytest.raises(KnowledgeError, match='hash'):
        v3.prevalidate_snapshot_images(base['root'], {base['key_id']:base['private_key'].public_key()}, base['recipient'])
    assert cache.cache_stats()['pixel_decode_attempts'] == 0


def test_policy_change_requires_real_revalidation_after_warmup(tmp_path, monkeypatch):
    base = synthetic_inputs(tmp_path, 1)
    manifest = v3.publish_snapshot(**base)
    fresh_cache(monkeypatch)
    v3.prevalidate_snapshot_images(base['root'], {base['key_id']:base['private_key'].public_key()}, base['recipient'])
    before = cache.cache_stats()['pixel_decode_successes']
    monkeypatch.setattr(v3.Image, 'MAX_IMAGE_PIXELS', v3.Image.MAX_IMAGE_PIXELS+1)
    v3.snapshot_inventory(base['root'], manifest, verify_images=True)
    assert cache.cache_stats()['pixel_decode_successes'] == before+manifest['image_count']
