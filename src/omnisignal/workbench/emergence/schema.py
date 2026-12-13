"""Durable outbox, frozen jobs, immutable method versions and version-bound opinions."""


def initialize(db):
    import json
    from .retrieval import index_version

    for sql in (
        """CREATE TABLE IF NOT EXISTS em_supplements(asset TEXT PRIMARY KEY, revision INTEGER NOT NULL,
            job TEXT NOT NULL UNIQUE, digest TEXT NOT NULL)""",
        """CREATE TRIGGER IF NOT EXISTS em_supplement_removed AFTER DELETE ON inspiration_decisions BEGIN
            INSERT INTO em_events(kind,ref,revision)
                SELECT 'invalidated',asset,revision FROM em_supplements
                WHERE asset=OLD.asset_id AND OLD.action='archive';
            DELETE FROM em_supplements WHERE asset=OLD.asset_id; END""",
        """CREATE TABLE IF NOT EXISTS em_events(id INTEGER PRIMARY KEY, kind TEXT NOT NULL,
            ref TEXT NOT NULL, revision INTEGER NOT NULL, at TEXT DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS em_processed(event INTEGER, lane TEXT, reason TEXT, job TEXT,
            PRIMARY KEY(event,lane))""",
        """CREATE TABLE IF NOT EXISTS em_jobs(id TEXT PRIMARY KEY, lane TEXT NOT NULL, fingerprint TEXT UNIQUE,
            snapshot TEXT NOT NULL, config TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
            request TEXT, reserved_day TEXT, receipt TEXT, response TEXT, outputs INTEGER,
            created TEXT DEFAULT CURRENT_TIMESTAMP, finished TEXT)""",
        """CREATE TABLE IF NOT EXISTS em_retries(root TEXT, parent TEXT UNIQUE, child TEXT PRIMARY KEY)""",
        """CREATE TABLE IF NOT EXISTS em_questions(
            id TEXT PRIMARY KEY, lane TEXT NOT NULL, origin TEXT NOT NULL UNIQUE,
            question TEXT NOT NULL, cursor INTEGER NOT NULL, answer TEXT,
            created TEXT DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE INDEX IF NOT EXISTS em_waiting ON em_questions(lane,answer,cursor)",
        """CREATE TABLE IF NOT EXISTS em_wakes(
            question TEXT NOT NULL, sha TEXT NOT NULL, event INTEGER UNIQUE NOT NULL,
            PRIMARY KEY(question,sha))""",
        "CREATE INDEX IF NOT EXISTS em_event_input ON em_events(kind,ref,revision)",
        "CREATE INDEX IF NOT EXISTS em_queue ON em_jobs(lane,status,created)",
        """CREATE TABLE IF NOT EXISTS em_methods(id TEXT PRIMARY KEY, lane TEXT NOT NULL, version INTEGER,
            lifecycle TEXT NOT NULL, successors TEXT DEFAULT '[]')""",
        """CREATE TABLE IF NOT EXISTS em_catalog(lane TEXT PRIMARY KEY, revision INTEGER NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS em_lookup(lane TEXT, term TEXT, method TEXT, width INTEGER,
              PRIMARY KEY(lane,term,method)) WITHOUT ROWID""",
        "CREATE INDEX IF NOT EXISTS em_lookup_method ON em_lookup(method)",
        """CREATE TABLE IF NOT EXISTS em_versions(method TEXT, version INTEGER, job TEXT NOT NULL,
            document TEXT NOT NULL, deps TEXT NOT NULL, audiences TEXT, PRIMARY KEY(method,version))""",
        """CREATE TABLE IF NOT EXISTS em_dependencies(asset TEXT, method TEXT, version INTEGER,
            PRIMARY KEY(asset,method,version))""",
        """CREATE TABLE IF NOT EXISTS em_feedback(id INTEGER PRIMARY KEY, event TEXT NOT NULL,
            application TEXT NOT NULL, method TEXT NOT NULL, version INTEGER NOT NULL, actor TEXT NOT NULL,
            audience TEXT, channel TEXT NOT NULL, document TEXT NOT NULL, at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(actor,event))""",
        "CREATE TABLE IF NOT EXISTS em_echoes(feedback INTEGER PRIMARY KEY, original INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS em_held(feedback INTEGER PRIMARY KEY, reason TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS em_actor_time ON em_feedback(actor,at)",
        "CREATE INDEX IF NOT EXISTS em_opinions ON em_feedback(method,version,application)",
    ):
        db.execute(sql)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='em_method_insert'").fetchone():
        for op in ("insert", "update"):
            db.execute(
                f"""CREATE TRIGGER em_method_{op} AFTER {op} ON em_methods BEGIN
                INSERT INTO em_catalog VALUES(NEW.lane,1) ON CONFLICT(lane) DO UPDATE SET revision=revision+1;
                END"""
            )
        for row in db.execute(
            """SELECT m.lane,m.id,v.document FROM em_methods m JOIN em_versions v
                ON m.id=v.method AND m.version=v.version"""
        ):
            index_version(db, *row[:2], json.loads(row[2]))
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='em_review_added'").fetchone():
        db.execute(
            """CREATE TRIGGER em_review_added AFTER INSERT ON inspiration_decisions
            WHEN NEW.action!='archive' AND NOT EXISTS(SELECT 1 FROM em_events
                WHERE kind='review' AND ref=NEW.asset_id AND revision=NEW.revision) BEGIN
              INSERT INTO em_events(kind,ref,revision) VALUES('review',NEW.asset_id,NEW.revision);
            END"""
        )
        db.execute(
            """CREATE TRIGGER em_review_removed AFTER DELETE ON inspiration_decisions
            WHEN OLD.action!='archive' BEGIN
              INSERT INTO em_events(kind,ref,revision) VALUES('invalidated',OLD.asset_id,OLD.revision);
            END"""
        )
        db.execute(
            """INSERT INTO em_events(kind,ref,revision) SELECT 'review',asset_id,revision
                   FROM inspiration_decisions WHERE action!='archive' ORDER BY asset_id"""
        )
