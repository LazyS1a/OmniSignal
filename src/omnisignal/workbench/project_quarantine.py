"""Local, bounded rechecks of identity-conflicted projects; never image receipts."""
import json
import re
import time
from .source_adapters import project_identity

RECHECK_SECONDS = 86400


def valid_proof(proof, url):
    try:
        identity = project_identity('zcool', url)
    except ValueError:
        return False
    return (isinstance(proof, dict) and proof == {
        'kind': 'zcool_project_to_home', 'source_url': identity['source_url'],
        'final_url': 'https://www.zcool.com.cn/', 'status': 200,
        'canonical_home': True, 'og_home': True,
        'body_sha256': proof.get('body_sha256')}
        and isinstance(proof.get('body_sha256'), str)
        and re.fullmatch('[0-9a-f]{64}', proof['body_sha256']) is not None)


class ProjectQuarantine:
    def __init__(self, spool, now=None):
        self.spool = spool
        self.now = now or time.time
        with spool.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS project_blocks(
                source_url TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT NOT NULL,
                proof TEXT NOT NULL, control_url TEXT NOT NULL, observed REAL NOT NULL,
                recheck_after REAL NOT NULL)''')

    def block(self, url, proof, control_url):
        control = project_identity('zcool', control_url)['source_url']
        if not valid_proof(proof, url) or control == url:
            raise ValueError('invalid_project_block_proof')
        now = self.now()
        with self.spool.db() as db:
            db.execute('''INSERT INTO project_blocks VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(source_url) DO UPDATE SET status=excluded.status,
                reason=excluded.reason,proof=excluded.proof,control_url=excluded.control_url,
                observed=excluded.observed,recheck_after=excluded.recheck_after''',
                (url, 'BLOCKED', 'identity_conflict', json.dumps(proof), control, now, now + RECHECK_SECONDS))

    def blocked(self, url):
        with self.spool.db() as db:
            row = db.execute('SELECT * FROM project_blocks WHERE source_url=?', (url,)).fetchone()
        if not row or row['status'] != 'BLOCKED':
            return False
        return valid_proof(json.loads(row['proof']), url) and row['recheck_after'] > self.now()

    def due(self):
        with self.spool.db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute("SELECT * FROM project_blocks WHERE status IN ('BLOCKED','UNVERIFIED') AND recheck_after<=? ORDER BY recheck_after LIMIT 1", (self.now(),)).fetchall()
            # Reserve one attempt, including failed/access-blocked attempts.
            # A process crash must not turn this into a tight recheck loop.
            for row in rows:
                db.execute("UPDATE project_blocks SET status='UNVERIFIED',reason='identity_conflict',recheck_after=? WHERE source_url=?",
                           (self.now()+RECHECK_SECONDS,row['source_url']))
        return [{'source_url': r['source_url']} for r in rows if valid_proof(json.loads(r['proof']), r['source_url'])]

    def invalidate(self, url, reason):
        # Recheck no longer proves the original homepage transition. Preserve
        # the old evidence but do not keep using it to skip a current barrier.
        with self.spool.db() as db:
            db.execute("UPDATE project_blocks SET status='UNVERIFIED',reason=? WHERE source_url=?",
                       (reason, url))

    def waiting_failure(self):
        with self.spool.db() as db:
            row = db.execute("SELECT reason FROM project_blocks WHERE status='UNVERIFIED' AND recheck_after>? ORDER BY recheck_after LIMIT 1", (self.now(),)).fetchone()
        return row['reason'] if row else None

    def resolved(self, url):
        with self.spool.db() as db:
            db.execute("UPDATE project_blocks SET status='RESOLVED' WHERE source_url=?", (url,))

    def records(self):
        with self.spool.db() as db:
            return [dict(r) for r in db.execute('SELECT source_url,status,reason,observed,recheck_after FROM project_blocks ORDER BY observed')]
