"""Observed image/jpg declaration alias; no external requests or business data."""
import io
import json

import pytest
from PIL import Image

from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, parse_huaban_detail
from omnisignal.workbench.collector_spool import Spool, confirmed_rejection
from test_huaban_detail_source import state, document, PIN_URL, png
from test_source_metadata_failure_recovery import HuabanReader, enable_huaban
from test_project_foundation_integration import env
from test_source_agent_v22 import agent, Client


def jpeg_document(mime='image/jpg'):
    value = state()
    value['props']['pageProps']['pin']['file']['type'] = mime
    return document(value)


def jpeg():
    out = io.BytesIO()
    Image.new('RGB', (64, 96), 'blue').save(out, format='JPEG')
    return out.getvalue()


def test_exact_observed_jpg_alias_normalizes_before_real_byte_validation(monkeypatch):
    candidate = parse_huaban_detail(jpeg_document(), PIN_URL)['images'][0]
    assert candidate['declared_type'] == 'image/jpeg'
    reader = PublicReader('huaban')
    data = jpeg()
    monkeypatch.setattr(reader, '_get', lambda *a, **kw: data)
    try:
        assert reader.image(candidate) == data
        monkeypatch.setattr(reader, '_get', lambda *a, **kw: png())
        with pytest.raises(SourceFailure, match='^invalid_image$'):
            reader.image(candidate)
    finally:
        reader.close()


@pytest.mark.parametrize('mime', ['image/gif', 'image/JPG', 'image/jpg; charset=utf-8', 'image/pjpeg', 'video/mp4', None, ['image/jpg']])
def test_jpg_compatibility_does_not_admit_unknown_or_nonstatic_types(mime):
    with pytest.raises(SourceFailure, match='^invalid_image_metadata$'):
        parse_huaban_detail(jpeg_document(mime), PIN_URL)


class AliasReader(HuabanReader):
    data = b''
    downloads = []
    image_attempts = []
    def projects(self, cursor):
        self.before_request()
        return [{'source_url': PIN_URL}]
    def page(self, url):
        self.before_request()
        return jpeg_document(), 200
    def _get(self, url, maximum, **kwargs):
        type(self).downloads.append(url)
        return self.data


@pytest.mark.parametrize('actual_format', ['JPEG', 'PNG'])
def test_alias_real_http_task_receipt_chain_still_rejects_misdeclared_bytes(env, tmp_path, actual_format):
    app, client, _ = env
    AliasReader.data = jpeg() if actual_format == 'JPEG' else png()
    AliasReader.downloads = []
    AliasReader.image_attempts = []
    enable_huaban(client)
    result = agent.run_source(Client(client), 'huaban', mode='v22', spool_path=tmp_path/'spool',
                              max_images=20, reader_factory=AliasReader)
    assert result['status'] == 'ok', result
    expected = int(actual_format == 'JPEG')
    assert len(result['receipts']) == expected
    assert len(result['terminal_rejected']) == 1 - expected
    assert len(AliasReader.downloads) == 1
    with app.state.store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == expected
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == expected
        if not expected:
            assert db.execute("SELECT count(*) FROM collection_task_events WHERE action IN ('uploading','reconciling')").fetchone()[0] == 0
    with Spool(tmp_path/'spool').db() as db:
        row = dict(db.execute('SELECT * FROM jobs').fetchone())
        assert json.loads(row['candidate'])['image_candidate']['declared_type'] == 'image/jpeg'
        assert row['state'] == ('done' if expected else 'rejected')
        if not expected:
            assert row['error'] == 'invalid_image' and confirmed_rejection(row)
