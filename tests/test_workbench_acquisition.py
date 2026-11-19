import io
import json
import time
from datetime import datetime, timezone

import pytest
from PIL import Image

from omnisignal.workbench.acquisition import ArchiveCursor, listing_links, progress, progress_in_transaction
from omnisignal.workbench.collection import WorkbenchCollector
from omnisignal.workbench.store import Store


def picture(number):
    out = io.BytesIO()
    Image.new("RGB", (500, 500), (number % 256, number // 256, 71)).save(out, "PNG")
    return out.getvalue()


class Source:
    def __init__(self, count=40):
        self.calls = []
        self.count = count

    def factory(self, hosts, reserve):
        source = self
        class Fetcher:
            def get(self, url, *, image=False):
                assert reserve()
                source.calls.append(url)
                if image:
                    return picture(int(url.rsplit('/', 1)[-1].split('.')[0]))
                if url == "https://bpando.org/":
                    return ''.join(f'<a href="https://bpando.org/2026/10/30/case-{i}/">case</a>' for i in range(source.count)).encode()
                n = int(url.rstrip('/').split('-')[-1])
                text = 'A synthetic project describes the typography, composition, printed packaging and colour system. ' * 4
                imgs = ''.join(f'<img src="https://bpando.org/{n*3+i}.png" width="500" height="500">' for i in range(3))
                return f'<div class="article-content"><h1>Case {n}</h1><div class="wysiwyg--post"><p>{text}</p>{imgs}</div></div>'.encode()
        return Fetcher()


def plan(store):
    result = store.create_plan({'name': 'test', 'source_id': 'bpando', 'request_limit': 500}, 'test')
    store.control_plan(result['id'], {'action': 'resume', 'expected_revision': result['revision']}, 'test')
    return result['id']


def test_daily_target_counts_100_actual_unique_imports_and_stops(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '100')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_PROJECT_LIMIT', '100')
    store, source = Store(tmp_path), Source()
    pid = plan(store)
    collector = WorkbenchCollector(store, fetcher_factory=source.factory)
    run = collector.run(pid)
    assert run['imported'] == 100
    assert run['acquisition']['new_unique_images'] == 100
    assert run['acquisition']['remaining'] == 0
    calls = len(source.calls)
    assert collector.run(pid, force=True) is None
    assert len(source.calls) == calls
    assert store.list_assets(status='all')['total'] == 100
    assert all(x['permissions']['display'] == 'unknown' for x in store.list_assets(status='all')['items'])


def test_collector_policy_deduplicates_content_across_projects(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '100')
    store = Store(tmp_path)
    meta = {'title': 'same', 'source_url': 'https://bpando.org/a', 'source_id': 'bpando', 'project_id': 'a'}
    one = store.import_asset(meta, picture(1), actor='collector', deduplicate_images=True)
    two = store.import_asset({**meta, 'source_url': 'https://bpando.org/b', 'project_id': 'b'}, picture(1), actor='collector', deduplicate_images=True)
    assert one['created'] is True and two['created'] is False
    assert progress(store)['new_unique_images'] == 1


def test_manual_upload_is_not_counted_as_collected_and_shanghai_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '100')
    clock = [datetime(2026, 10, 30, 16, 0, 1, tzinfo=timezone.utc).timestamp()]
    store = Store(tmp_path, clock=lambda: clock[0])
    before = store.import_asset({'title': 'old', 'source_url': 'https://bpando.org/a'}, picture(1), actor='collector')
    after = store.import_asset({'title': 'new', 'source_url': 'https://bpando.org/b'}, picture(2), actor='collector')
    store.import_asset({'title': 'manual', 'source_url': 'https://bpando.org/c'}, picture(3))
    with store.db() as db:
        db.execute('UPDATE assets SET created_at=? WHERE id=?', ('2026-10-30T15:59:59+00:00', before['id']))
        db.execute('UPDATE assets SET created_at=? WHERE id=?', ('2026-10-30T16:00:00+00:00', after['id']))
    value = progress(store)
    assert value['date'] == '2026-10-31'
    assert value['new_unique_images'] == 1 and value['remaining'] == 99


def test_archive_cursor_retains_interrupted_page_and_advances_persistently(tmp_path):
    store = Store(tmp_path)
    page = b'<a href="/page/2/">Next</a><a href="/page/3/">3</a><a href="https://evil.invalid/page/4/">outside</a>'
    cursor = ArchiveCursor(store, 'bpando', 'https://bpando.org/')
    cursor.observe(page, 'https://bpando.org/')
    assert cursor.next() == 'https://bpando.org/page/2/'
    reloaded = ArchiveCursor(store, 'bpando', 'https://bpando.org/')
    assert reloaded.next() == cursor.next()
    reloaded.complete(reloaded.next())
    reloaded.observe(page, 'https://bpando.org/')
    assert reloaded.next() == 'https://bpando.org/page/3/'


@pytest.mark.parametrize('url', ['http://bpando.org/page/2/', 'https://other.invalid/page/2/', '/page/2/?token=foo', '/admin', 'https://x:y@bpando.org/page/2/'])
def test_discovery_never_follows_unrelated_or_credential_links(url):
    assert listing_links('bpando', f'<a href="{url}">Next</a>', 'https://bpando.org/') == []


def test_fewer_source_images_reports_gap_instead_of_recounting(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '100')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_PROJECT_LIMIT', '100')
    store, source = Store(tmp_path), Source(2)
    pid = plan(store)
    collector = WorkbenchCollector(store, fetcher_factory=source.factory)
    assert collector.run(pid)['imported'] == 6
    assert collector.run(pid, force=True)['imported'] == 0
    assert progress(store)['remaining'] == 94


def test_quota_index_migrates_legacy_store_without_changing_content_day_or_source_counts(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '500')
    clock = lambda: datetime(2026, 11, 9, 3, tzinfo=timezone.utc).timestamp()
    store = Store(tmp_path, clock=clock, recover_publications=False)
    # Synthetic legacy rows include same-day cross-source duplicates, content
    # first seen on prior days/manual uploads, and old Huaban operator imports.
    rows = [
        ('old', 'old-hash', 'bpando', '2026-11-08T15:59:59+00:00', True),
        ('old-copy', 'old-hash', 'behance', '2026-11-09T02:00:00+00:00', False),
        ('cross-first', 'cross-hash', 'bpando', '2026-11-09T01:00:00+00:00', True),
        ('cross-copy', 'cross-hash', 'zcool', '2026-11-09T02:00:00+00:00', False),
        ('manual-first', 'manual-hash', 'manual', '2026-11-09T01:00:00+00:00', False),
        ('manual-copy', 'manual-hash', 'huaban', '2026-11-09T02:00:00+00:00', False),
        ('huaban', 'huaban-hash', 'huaban', '2026-11-09T01:00:00+00:00', False),
        ('zcool', 'zcool-hash', 'zcool', '2026-11-09T01:00:00+00:00', False),
        ('behance', 'behance-hash', 'behance', '2026-11-09T01:00:00+00:00', False),
        ('boundary', 'boundary-hash', 'potw', '2026-11-08T16:00:00+00:00', True),
        ('tomorrow', 'tomorrow-hash', 'potw', '2026-11-09T16:00:00+00:00', True),
    ]
    with store.db() as db:
        db.execute('DROP INDEX audit_collector_import_entity')
        for ident, sha, source, created, collected in rows:
            db.execute('INSERT INTO assets VALUES(?,?,?,?,?)',
                       (ident, json.dumps({'sha256': sha, 'source_id': source}), 'pending', 1, created))
            if collected:
                store.audit(db, ident, 'collector', 'import')
        # Non-import audit volume must not expand the partial index or counts.
        for index in range(500):
            store.audit(db, 'synthetic-' + str(index), 'operator', 'review')
        before_assets = [tuple(row) for row in db.execute('SELECT * FROM assets ORDER BY id')]
        before_audit = [tuple(row) for row in db.execute('SELECT * FROM audit ORDER BY id')]
    before = progress(store)
    migrated = Store(tmp_path, clock=clock, recover_publications=False)
    Store(tmp_path, clock=clock, recover_publications=False)  # Migration is idempotent.
    with migrated.db() as db:
        traced = []
        db.set_trace_callback(traced.append)
        after = progress_in_transaction(migrated, db)
        db.set_trace_callback(None)
        quota_query = next(query for query in traced if query.startswith('WITH first_content'))
        plan = [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + quota_query)]
        assert any('SEARCH x USING' in step and 'audit_collector_import_entity' in step for step in plan)
        assert not any(step == 'SCAN x' for step in plan)
        assert [tuple(row) for row in db.execute('SELECT * FROM assets ORDER BY id')] == before_assets
        assert [tuple(row) for row in db.execute('SELECT * FROM audit ORDER BY id')] == before_audit
    assert before == after
    assert after['new_unique_images'] == 5 and after['remaining'] == 495
    assert after['by_source'] == {'bpando': 1, 'huaban': 1, 'zcool': 1, 'behance': 1, 'potw': 1}
