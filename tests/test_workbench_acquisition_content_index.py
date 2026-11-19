"""Expression index must preserve the existing quota query's exact semantics."""
import inspect
import json
import re
from datetime import datetime, timezone

from omnisignal.workbench.acquisition import progress_in_transaction
from omnisignal.workbench.store import Store


def test_content_rank_index_preserves_first_content_and_day_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '600')
    store = Store(tmp_path, clock=lambda: datetime(2026, 11, 13, 8, tzinfo=timezone.utc).timestamp())
    with store.db() as db:
        def add(id, sha, source, at, collected=False):
            db.execute('INSERT INTO assets VALUES(?,?,?,?,?)', (id, json.dumps({'sha256':sha,'source_id':source}), 'pending', 1, at))
            if collected:
                db.execute('INSERT INTO audit(entity,actor,action,at,details) VALUES(?,?,?,?,?)', (id,'collector','import',at,'{}'))
        # Historical first occurrence means today's duplicate does not spend quota.
        add('old','cross-day','bpando','2026-11-12T15:59:59Z',True)
        add('new','cross-day','behance','2026-11-13T00:00:00Z')
        # Manual original excludes subsequent collector import of the same content.
        add('manual-first','manual-sha','manual','2026-11-12T16:00:00Z')
        add('collected-later','manual-sha','potw','2026-11-12T16:00:01Z',True)
        # Same instant in different timezone syntax: ID remains the tie breaker.
        add('a-tie','tie','zcool','2026-11-13T00:01:00+08:00')
        add('b-tie','tie','behance','2026-11-12T16:01:00Z')
        # Local sources count without collector audit. UTC boundary is Shanghai day.
        add('start','start','huaban','2026-11-12T16:00:00Z')
        add('last','last','bpando','2026-11-13T15:59:59Z',True)
        add('end','end','potw','2026-11-13T16:00:00Z',True)
        add('missing',None,'behance','2026-11-13T01:00:00Z')
        add('no-audit','no-audit','bpando','2026-11-13T01:00:00Z')
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name='acquisition_content_rank'").fetchone()[0]
        db.execute('DROP INDEX acquisition_content_rank')
        before = progress_in_transaction(store, db)
        assert before['new_unique_images'] == 3
        assert before['by_source'] == {'huaban':1,'zcool':1,'bpando':1}
        assert before['remaining'] == 597
        db.execute(sql)
        assert progress_in_transaction(store, db) == before
        # Same caller transaction sees new rows: the optimization is not a cache.
        add('fresh','fresh','behance','2026-11-13T01:00:01Z')
        after = progress_in_transaction(store, db)
        assert after['new_unique_images'] == 4
        assert after['remaining'] == 596
    # Reopening an existing database is idempotent and keeps all data intact.
    Store(tmp_path, clock=store.clock)
    with store.db() as db:
        assert progress_in_transaction(store, db) == after
        query = re.search(r'rows = db.execute\("""(.*?)""",', inspect.getsource(progress_in_transaction), re.S).group(1)
        plan = [r[3] for r in db.execute('EXPLAIN QUERY PLAN '+query, ('2026-11-12T16:00:00Z','2026-11-13T16:00:00Z'))]
        assert any('acquisition_content_rank' in line for line in plan)
        assert not any('TEMP B-TREE FOR ORDER BY' in line for line in plan)
