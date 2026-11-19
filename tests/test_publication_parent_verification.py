"""Actual child output must survive independent parent checks before activation."""
import json
from pathlib import Path

import pytest

from omnisignal.knowledge import release, snapshot_v3
from omnisignal.workbench import publication_process as pp
from omnisignal.workbench.publishing import publish_store_assets
from test_publish_short_transactions import ready
from test_workbench_auto_editorial import setup as base_setup, ACTOR
from test_workbench_library_publication import enable_library, POLICY


@pytest.mark.parametrize('v3,tamper',
    [(v3, tamper) for v3 in (False, True) for tamper in
     ('none', 'signature', 'object', 'pointer', 'pointer_hash', 'receipt', 'signed_title',
      'signed_revision', 'signed_recipient', 'other_pointer', 'withdrawal', 'unlisted_object', 'baseline')]
    + [(True, 'signed_object_width'), (True, 'signed_object_mime'), (True, 'signed_history'), (True, 'history_none')]
    + [(v3, kind) for v3 in (False, True) for kind in ('png_tail', 'png_tail_changed', 'webp_tail', 'webp_tail_changed')])
def test_real_child_parent_verifies_before_activation(tmp_path_factory, monkeypatch, v3, tamper):
    fixture = base_setup.__wrapped__(tmp_path_factory.mktemp('pv'), monkeypatch)
    if '_tail' in tamper:
        original_import = fixture[0].import_asset
        def import_with_tail(meta, content, *args, **kwargs):
            if tamper.startswith('webp'):
                import io
                from PIL import Image
                output = io.BytesIO()
                with Image.open(io.BytesIO(content)) as image:
                    image.save(output, format='WEBP', lossless=True)
                content = output.getvalue()
            return original_import(meta, content+b'EXTRA', *args, **kwargs)
        monkeypatch.setattr(fixture[0], 'import_asset', import_with_tail)
    store, auto, item = ready(fixture)
    key = fixture[-1]
    target = enable_library(store, auto)
    if tamper == 'baseline':
        (target/'baseline-note.json').write_text('before', encoding='utf-8')
    monkeypatch.setenv(pp.ENV, 'true')
    monkeypatch.setenv('OMNISIGNAL_SNAPSHOT_V3_ENABLED', 'true' if v3 else 'false')
    history_id = None
    if tamper in ('signed_history', 'history_none'):
        publish_store_assets(store, [item['id']], ACTOR, automated_only=True,
                             publication_policy=POLICY, policy_loader=auto.configuration)
        history_id = item['id']
        from test_workbench_auto_editorial import asset, complete
        auto._config['auto_publish'] = False
        item, _ = complete(store, fixture[1], auto, asset(store, index=1))
        auto.tick()
        auto._config['auto_publish'] = True
    baseline_pointers = {name: pp._pointer_bytes(target, name) for name in ('latest.json', 'v3/latest.json')}
    with store.db() as db:
        baseline_releases = db.execute('SELECT count(*) FROM releases').fetchone()[0]
    original_run = pp.subprocess.run
    def run(*args, **kwargs):
        completed = original_run(*args, **kwargs)
        attempt = Path(args[0][-1])
        request = json.loads((attempt/'request.json').read_text(encoding='utf-8'))
        response_path = attempt/'result.json'
        response = json.loads(response_path.read_text(encoding='utf-8'))
        assert response['status'] == 'ready'
        shadow, version = Path(request['shadow']), request['publication_id']
        folder = snapshot_v3.storage(shadow) if v3 else shadow
        manifest_path = folder/'releases'/version/'manifest.json'
        pointer_path = folder/'latest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if '_tail' in tamper:
            object_path = next((folder/'objects').iterdir()) if v3 else next((folder/'releases'/version/'images').iterdir())
            encoded = object_path.read_bytes()
            selected = request['selected'][0]
            assert encoded.endswith(b'EXTRA') and release.digest(encoded) == selected['sha256']
            header = pp._object_header(object_path)
            assert (header['width'], header['height']) == (selected['width'], selected['height'])
        if tamper == 'signature':
            manifest['signature'] = 'invalid'
            manifest_path.write_bytes(release.canonical(manifest)+b'\n')
        elif tamper == 'object' or tamper.endswith('_tail_changed'):
            path = next((folder/'objects').iterdir()) if v3 else next((folder/'releases'/version/'images').iterdir())
            data = bytearray(path.read_bytes())
            if tamper.endswith('_tail_changed'):
                assert data.endswith(b'EXTRA')
                assert release.digest(data) == request['selected'][0]['sha256']
            data[-1] ^= 1
            path.write_bytes(data)  # same-size corruption must still fail
        elif tamper in ('pointer', 'pointer_hash'):
            pointer = json.loads(pointer_path.read_text(encoding='utf-8'))
            if tamper == 'pointer':
                pointer['sequence'] += 1
            else:
                pointer['manifest_sha256'] = '0'*64
            pointer_path.write_bytes(release.canonical(pointer)+b'\n')
        elif tamper == 'other_pointer':
            other = shadow/'latest.json' if v3 else shadow/'v3'/'latest.json'
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_bytes(release.canonical({'release_id': 'unverified', 'sequence': 99999, 'manifest_sha256': '0'*64})+b'\n')
        elif tamper in ('withdrawal', 'unlisted_object'):
            extra = shadow/('withdrawals/extra.json' if tamper == 'withdrawal' else 'v3/objects/'+'f'*64)
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_bytes(b'unverified')
        elif tamper == 'baseline':
            (shadow/'baseline-note.json').write_bytes(b'changed')
        elif tamper == 'receipt':
            response['result']['manifest_sha256'] = '0'*64
        elif tamper.startswith('signed_'):
            if tamper == 'signed_recipient':
                manifest['recipient'] = {**manifest['recipient'], 'library_id': 'wrong-recipient'}
            else:
                if v3:
                    descriptor = manifest['parts'][0]
                    if tamper == 'signed_history':
                        descriptor = next(p for p in manifest['parts'] if any(r['case_id'] == history_id for r in
                            json.loads((folder/'parts'/p['sha256']).read_text(encoding='utf-8'))['records']))
                    part = json.loads((folder/'parts'/descriptor['sha256']).read_text(encoding='utf-8'))
                    record_index = next(i for i, r in enumerate(part['records']) if r['case_id'] == history_id) if tamper == 'signed_history' else 0
                    record = part['records'][record_index]
                else:
                    records_path = folder/'releases'/version/'records.jsonl'
                    record = json.loads(records_path.read_text(encoding='utf-8'))
                if tamper in ('signed_title', 'signed_history'):
                    record['case']['title'] = 'signed but not selected content'
                elif tamper == 'signed_revision':
                    record['case']['revision'] += 1
                changed = release.make_record(record['case'])
                if v3:
                    part['records'][record_index] = changed
                    if tamper == 'signed_object_width':
                        part['objects'][0]['width'] += 1
                    elif tamper == 'signed_object_mime':
                        # Keep descriptor/path/record references internally valid
                        # while claiming JPEG for the signed PNG bytes.
                        entry = part['objects'][0]
                        old_path = entry['path']
                        entry.update(mime='image/jpeg', path=old_path.rsplit('.', 1)[0]+'.jpg')
                        record['case']['images'][0]['path'] = entry['path']
                        part['records'][0] = release.make_record(record['case'])
                    data = release.canonical(part)+b'\n'
                    sha = release.digest(data)
                    (folder/'parts'/sha).write_bytes(data)
                    # Remove the superseded newly-created part so this negative
                    # case reaches header validation, not the additions guard.
                    if tamper != 'signed_history':
                        (folder/'parts'/descriptor['sha256']).unlink()
                    descriptor.update(sha256=sha, size=len(data))
                else:
                    data = release.canonical(changed)+b'\n'
                    records_path.write_bytes(data)
                    entry = next(x for x in manifest['files'] if x['path'] == 'records.jsonl')
                    entry.update(size=len(data), sha256=release.digest(data))
            manifest.pop('signature'); manifest.pop('key_id')
            manifest = release._signed(manifest, key, 'synthetic-key')
            data = release.canonical(manifest)+b'\n'
            manifest_path.write_bytes(data)
            sha = release.digest(data)
            response['result']['manifest_sha256'] = sha
            pointer = json.loads(pointer_path.read_text(encoding='utf-8'))
            pointer['manifest_sha256'] = sha
            pointer_path.write_bytes(release.canonical(pointer)+b'\n')
        response_path.write_text(json.dumps(response), encoding='utf-8')
        return completed
    monkeypatch.setattr(pp.subprocess, 'run', run)
    verify = pp._verify_candidate
    def checked(*args, **kwargs):
        try:
            return verify(*args, **kwargs)
        except Exception as exc:
            if tamper in ('none', 'history_none', 'png_tail', 'webp_tail'):
                raise AssertionError(str(exc)) from exc
            if tamper == 'signed_history':
                assert str(exc) == 'candidate historical content mismatch'
            raise
    monkeypatch.setattr(pp, '_verify_candidate', checked)
    # These patches affect the parent only. The actual subprocess must still
    # complete its native image validation; parent verification must not decode.
    def no_parent_decode(*args, **kwargs):
        pytest.fail('parent independently decoded pixels')
    monkeypatch.setattr(release, '_image', no_parent_decode)
    monkeypatch.setattr(snapshot_v3, 'validate_object', no_parent_decode)
    before_calls = fixture[-2].calls
    def publish():
        return publish_store_assets(store, [item['id']], ACTOR, automated_only=True,
                                    publication_policy=POLICY, policy_loader=auto.configuration)
    if tamper in ('none', 'history_none', 'png_tail', 'webp_tail'):
        receipt = publish()
        assert receipt['status'] == 'published'
        assert pp.statuses(store.root)[0]['state'] == 'activated'
        advice = pp.statuses(store.root)[0]['metrics']['parent_file_cache_advice']
        assert advice['advice_attempted'] + advice['advice_unsupported'] > 0
    else:
        with pytest.raises(release.KnowledgeError, match='publication_parent_verification_failed'):
            publish()
        state = pp.statuses(store.root)[0]
        assert state['state'] == 'blocked'
        assert state['reason'] == 'publication_parent_verification_failed'
        assert {name: pp._pointer_bytes(target, name) for name in baseline_pointers} == baseline_pointers
        with store.db() as db:
            assert db.execute('SELECT count(*) FROM releases').fetchone()[0] == baseline_releases
    assert fixture[-2].calls == before_calls


def test_stream_hash_rejects_symlink(tmp_path):
    original = tmp_path/'original'; original.write_bytes(b'fixture')
    link = tmp_path/'linked'
    try:
        link.symlink_to(original)
    except OSError:
        pytest.skip('symlink creation unavailable')
    with pytest.raises(release.KnowledgeError):
        pp._stream_sha(link)


# Bit layouts checked against Google WebP Container/Lossless specifications and
# RFC 6386 section 9.1; fixtures below are encoded independently by local Pillow.
@pytest.mark.parametrize('format,mode,options', [
    ('PNG', 'RGBA', {}), ('JPEG', 'RGB', {}), ('JPEG', 'RGB', {'progressive': True}),
    ('WEBP', 'RGB', {'lossless': False}), ('WEBP', 'RGBA', {'lossless': True}),
    ('WEBP', 'RGBA', {'lossless': False, 'icc_profile': b'synthetic-profile'}),
])
def test_bounded_headers_match_independent_encoder_without_pillow_read(tmp_path, monkeypatch, format, mode, options):
    from PIL import Image
    path = tmp_path/'encoded'
    with Image.new(mode, (321, 123), (12, 34, 56, 78) if mode == 'RGBA' else (12, 34, 56)) as image:
        image.save(path, format=format, **options)
    raw = path.read_bytes()
    original_open, reads = Path.open, []
    class BoundedReader:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): return self
        def __exit__(self, *args): self.stream.close()
        def __getattr__(self, name): return getattr(self.stream, name)
        def read(self, count=-1):
            assert 0 <= count <= 13
            reads.append(count)
            return self.stream.read(count)
    def open_file(value, *args, **kwargs):
        stream = original_open(value, *args, **kwargs)
        return BoundedReader(stream) if args and args[0] == 'rb' else stream
    monkeypatch.setattr(Path, 'open', open_file)
    monkeypatch.setattr(Image, 'open', lambda *a, **k: pytest.fail('Pillow/native decoder opened'))
    assert pp._object_header(path) == {'mime': {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}[format],
                                       'width': 321, 'height': 123}
    assert max(reads) <= 13
    for length in (0, 11, 20):
        path.write_bytes(raw[:length])
        with pytest.raises(release.KnowledgeError):
            pp._object_header(path)


@pytest.mark.parametrize('format', ['PNG', 'WEBP'])
def test_header_rejects_independently_encoded_animation(tmp_path, format):
    from PIL import Image
    path = tmp_path/'animation'
    with Image.new('RGBA', (23, 17), 'red') as first, Image.new('RGBA', (23, 17), 'blue') as second:
        first.save(path, format=format, save_all=True, append_images=[second], duration=100, loop=0)
    with pytest.raises(release.KnowledgeError, match='animated'):
        pp._object_header(path)


def test_header_rejects_unknown_and_jpeg_mpf(tmp_path):
    from PIL import Image
    path = tmp_path/'image'
    path.write_bytes(b'not-an-image-at-all')
    with pytest.raises(release.KnowledgeError, match='unsupported'):
        pp._object_header(path)
    with Image.new('RGB', (23, 17), 'red') as image:
        image.save(path, format='JPEG')
    raw = path.read_bytes()
    path.write_bytes(raw[:2]+b'\xff\xe2\x00\x06MPF\x00'+raw[2:])
    with pytest.raises(release.KnowledgeError, match='multi-picture'):
        pp._object_header(path)


def test_other_pointer_bytes_cannot_change_even_if_stat_restored(tmp_path):
    import os
    from omnisignal.workbench.publication_candidate import _inventory
    path = tmp_path/'latest.json'
    path.write_bytes(b'old-value')
    before, stamp = _inventory(tmp_path), path.stat()
    path.write_bytes(b'new-value')
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(release.KnowledgeError, match='other protocol pointer'):
        pp._verify_candidate_changes(tmp_path, before, {'v3/latest.json'}, 'v3/latest.json', 'latest.json', b'old-value')


def test_webp_tail_does_not_extend_declared_chunk_bounds(tmp_path):
    from PIL import Image
    path = tmp_path/'image'
    with Image.new('RGB', (23, 17), 'red') as image:
        image.save(path, format='WEBP', lossless=True)
    raw = bytearray(path.read_bytes())
    declared_end = len(raw)
    raw.extend(b'EXTRA'*100)
    # The complete file is long enough, but the first chunk escapes its RIFF.
    raw[16:20] = declared_end.to_bytes(4, 'little')
    path.write_bytes(raw)
    with pytest.raises(release.KnowledgeError, match='invalid candidate segment'):
        pp._object_header(path)
