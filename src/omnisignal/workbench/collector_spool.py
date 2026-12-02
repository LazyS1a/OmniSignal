"""Private single-runner durable spool. No business database or credentials."""
from contextlib import contextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3

from .collection_tasks import ReceiptMismatch, confirmed_import
from .filesystem_paths import filesystem_path


MAX_IMAGE = 10 * 1024 * 1024
IMAGE_REJECTION_CODES = frozenset({"response_too_large", "invalid_image", "unsupported_image"})


def rejection_eligible(row, outcome):
    """Only explicit image-quality refusal plus authoritative pre-upload proof.

    Missing history evidence (older servers) fails closed. failed alone cannot
    prove that an earlier generation never uploaded. Generic spool/decode and
    access/identity failures are deliberately excluded.
    """
    return (isinstance(row, dict) and isinstance(row.get("task_id"), str) and bool(row["task_id"])
            and isinstance(outcome, dict) and row.get("state") in {"blocked", "rejected"}
            and row.get("error") in IMAGE_REJECTION_CODES
            and outcome.get("task_id") == row.get("task_id")
            and outcome.get("status") == "failed"
            and "receipt" in outcome and outcome["receipt"] is None
            and outcome.get("ever_upload_started") is False
            and type(outcome.get("generation")) is int and outcome["generation"] > 0)


def confirmed_rejection(row):
    """Validate locally retained server proof before using rejected as progress."""
    if row.get("state") != "rejected":
        return False
    try:
        proof = json.loads(row.get("rejection") or "null")
    except (ValueError, TypeError):
        return False
    return (isinstance(proof, dict) and proof.get("reason") == row.get("error")
            and rejection_eligible(row, proof))


class Backpressure(ValueError):
    pass


class Spool:
    def __init__(self, root, *, max_bytes=200 * 1024 * 1024, min_free=5 * 1024**3, max_pending=1000):
        self.root = filesystem_path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "spool.sqlite3"
        self.max_bytes, self.min_free, self.max_pending = max_bytes, min_free, max_pending
        if max_bytes < MAX_IMAGE or min_free < 0 or not 1 <= max_pending <= 1000:
            raise ValueError("invalid_spool_limits")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(task_id TEXT PRIMARY KEY,source TEXT NOT NULL,
                candidate TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',sha TEXT,size INTEGER,
                reserved INTEGER NOT NULL DEFAULT 0,error TEXT,created INTEGER NOT NULL)""")
            if "rejection" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN rejection TEXT")
            if "preupload_hold" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN preupload_hold TEXT")
            # Includes jobs created before local registration intents existed.
            db.execute("""CREATE INDEX IF NOT EXISTS jobs_image_identity ON jobs(
                source,json_extract(candidate,'$.meta.project_id'),json_extract(candidate,'$.image_identity'),
                json_extract(candidate,'$.identity_version'),json_extract(candidate,'$.content_version'))""")

    @contextmanager
    def db(self):
        for suffix in ("", "-journal", "-wal", "-shm"):
            if Path(str(self.path) + suffix).is_symlink():
                raise Backpressure("unsafe_spool_database")
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    @contextmanager
    def runner(self):
        """OS lock spans all worker threads; process death releases it."""
        if (self.root / "runner.lock").is_symlink():
            raise Backpressure("unsafe_spool_lock")
        with open(self.root / "runner.lock", "a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0"); handle.flush()
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise Backpressure("runner_busy") from None
            else:
                import fcntl
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise Backpressure("runner_busy") from None
            try:
                # No other runner can own these reservations/partial writes.
                with self.db() as db:
                    pending = [dict(row) for row in db.execute("SELECT * FROM jobs WHERE state NOT IN ('done','rejected')")]
                for row in pending:
                    part = self.file(row["task_id"], ".part")
                    if part.is_file() and part.stat().st_size <= MAX_IMAGE:
                        data = part.read_bytes()
                        if len(data) == row["size"] and hashlib.sha256(data).hexdigest() == row["sha"]:
                            os.replace(part, self.file(row["task_id"]))
                for part in self.root.glob("*.part"):
                    if part.is_symlink():
                        raise Backpressure("unsafe_spool_file")
                    part.unlink()
                with self.db() as db:
                    db.execute("UPDATE jobs SET reserved=0")
                    done = [row[0] for row in db.execute("SELECT task_id FROM jobs WHERE state='done'")]
                for task_id in done:
                    self.file(task_id).unlink(missing_ok=True)
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def file(self, task_id, suffix=".blob"):
        key = hashlib.sha256(task_id.encode()).hexdigest()
        path = self.root / (key + suffix)
        if path.is_symlink():
            raise Backpressure("unsafe_spool_file")
        return path

    def _insert_candidate(self, db, task_id, source, candidate, state):
        encoded = json.dumps(candidate, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(encoded.encode()) > 16000:
            raise ValueError("candidate_too_large")
        if db.execute("SELECT count(*) FROM jobs WHERE state NOT IN ('done','rejected')").fetchone()[0] >= self.max_pending:
            raise Backpressure("pending_limit")
        db.execute("""INSERT INTO jobs(task_id,source,candidate,state,created)
            VALUES(?,?,?,?,coalesce((SELECT max(created)+1 FROM jobs),1))""", (task_id, source, encoded, state))

    def enqueue(self, task_id, source, candidate):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM jobs WHERE task_id=?", (task_id,)).fetchone()
            if old:
                if old["source"] != source:
                    raise ValueError("candidate_source_conflict")
                # Keep the original attempt metadata; do not swap signed URLs mid-flight.
                return False
            self._insert_candidate(db, task_id, source, candidate, "pending")
            return True

    def stage_registration(self, key, source, candidate):
        """Reserve a slot and commit all restart inputs before any remote mutation."""
        local_id = "register:" + key
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("""SELECT * FROM jobs WHERE source=? AND json_extract(candidate,'$.meta.project_id')=?
                    AND json_extract(candidate,'$.image_identity')=? AND json_extract(candidate,'$.identity_version')=?
                    AND json_extract(candidate,'$.content_version')=?""", (
                source, candidate["meta"]["project_id"], candidate["image_identity"],
                candidate["identity_version"], candidate["content_version"])).fetchone()
            if found:
                return dict(found)
            self._insert_candidate(db, local_id, source, candidate, "registering")
            return dict(db.execute("SELECT * FROM jobs WHERE task_id=?", (local_id,)).fetchone())

    def bind_registration(self, local_id, task_id):
        """Atomically replace the intent key only after a matching server response."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE jobs SET task_id=?,state='pending',error=NULL
                WHERE task_id=? AND state='registering'""", (task_id, local_id))
            row = db.execute("SELECT * FROM jobs WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError("missing_registration_intent")
            return dict(row)

    def rows(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM jobs WHERE state NOT IN ('done','blocked','rejected') ORDER BY created")]

    def reject(self, task_id, outcome):
        """Retain a terminal refusal and its proof; never import or retry.

        The authenticated server/kernel owns outcome and the upload-history
        boolean. This method trusts no local state-only completion claim.
        Image bytes, if any, remain subject to existing disk backpressure.
        """
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute("SELECT * FROM jobs WHERE task_id=?", (task_id,)).fetchone()
            if record is None or not rejection_eligible(dict(record), outcome):
                return False
            proof = {key: outcome[key] for key in
                     ("task_id", "generation", "status", "receipt", "ever_upload_started")}
            proof["reason"] = record["error"]
            db.execute("UPDATE jobs SET state='rejected',reserved=0,rejection=? WHERE task_id=?",
                       (json.dumps(proof, sort_keys=True, separators=(",", ":")), task_id))
            return True

    def preupload_hold(self, source, row, outcome, *, skip_denial_scope=None):
        """Persist a disposition only after a fresh, authenticated outcome check.

        Keep the blocked spool row intact. Older runners fail closed on rollback.
        Never infer site health or image quality from a failed task.
        """
        scopes = {"image_http_403": "image", "image_http_404": "image", "image_http_410": "image",
                  "source_http_error": "project", "access_denied": "source",
                  "source_access_or_validation_failure": "source",
                  "source_rate_limited": "source"}
        reason = row["error"]
        if (row["state"] != "blocked" or row["source"] != source or reason not in scopes
                or outcome.get("task_id") != row["task_id"] or outcome.get("status") != "failed"
                or "receipt" not in outcome or outcome["receipt"] is not None
                or outcome.get("ever_upload_started") is not False
                or type(outcome.get("generation")) is not int or outcome["generation"] < 1):
            return None
        proof = {key: outcome[key] for key in ("task_id", "status", "generation", "receipt", "ever_upload_started")}
        proof.update(source=source, scope=scopes[reason], reason=reason)
        if reason == "access_denied" and source == "zcool":
            # A historic denial used the same code for HTTP 401 and 403.
            # Only the specifically authorized task can acquire this decision.
            # It stays bound to the same server generation on future runs.
            for scope in ("image", "project"):
                operator_proof = {**proof, "scope": scope, "disposition": "operator_skip_" + scope}
                if skip_denial_scope == scope or (skip_denial_scope is None and
                        row["preupload_hold"] == json.dumps(operator_proof, sort_keys=True)):
                    proof = operator_proof
                    break
        encoded = json.dumps(proof, sort_keys=True)
        with self.db() as db:
            changed = db.execute("UPDATE jobs SET preupload_hold=? WHERE task_id=? AND source=? "
                                 "AND state='blocked' AND error=? AND preupload_hold IS NOT ?",
                                 (encoded, row["task_id"], source, reason, encoded)).rowcount
            if not changed and not db.execute("SELECT 1 FROM jobs WHERE task_id=? AND source=? "
                    "AND state='blocked' AND error=? AND preupload_hold=?",
                    (row["task_id"], source, reason, encoded)).fetchone():
                return None
        return proof

    def counts(self):
        with self.db() as db:
            return {row["state"]: row["n"] for row in db.execute("SELECT state,count(*) n FROM jobs GROUP BY state")}

    def update(self, task_id, *, state=None, sha=None, size=None, error=None):
        with self.db() as db:
            db.execute("UPDATE jobs SET state=coalesce(?,state),sha=coalesce(?,sha),size=coalesce(?,size),error=? WHERE task_id=?",
                       (state, sha, size, error, task_id))

    def reserve(self, task_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            used = sum(p.stat().st_size for p in self.root.glob("*.blob"))
            reserved = db.execute("SELECT coalesce(sum(reserved),0) FROM jobs").fetchone()[0]
            free = shutil.disk_usage(self.root).free
            if free - reserved - MAX_IMAGE < self.min_free:
                raise Backpressure("disk_backpressure")
            if used + reserved + MAX_IMAGE > self.max_bytes:
                raise Backpressure("spool_capacity")
            db.execute("UPDATE jobs SET reserved=? WHERE task_id=?", (MAX_IMAGE, task_id))

    def release(self, task_id):
        with self.db() as db:
            db.execute("UPDATE jobs SET reserved=0 WHERE task_id=?", (task_id,))

    def cached(self, row):
        path = self.file(row["task_id"])
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_IMAGE:
            raise ValueError("invalid_spool_blob")
        data = path.read_bytes()
        if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["sha"]:
            raise ValueError("invalid_spool_blob")
        return data

    def write(self, task_id, chunks):
        part = self.file(task_id, ".part")
        total = 0
        try:
            with open(part, "xb") as stream:
                for chunk in chunks:
                    if not isinstance(chunk, bytes) or len(chunk) > MAX_IMAGE:
                        raise ValueError("invalid_image_chunk")
                    total += len(chunk)
                    if total > MAX_IMAGE:
                        raise ValueError("image_too_large")
                    stream.write(chunk)
                stream.flush(); os.fsync(stream.fileno())
            data = part.read_bytes()
            if not data:
                raise ValueError("empty_image")
            sha = hashlib.sha256(data).hexdigest()
            # The DB digest authorizes recovery of a fully fsynced .part after a
            # process crash before rename. A mere filename is never sufficient.
            self.update(task_id, sha=sha, size=total)
            os.replace(part, self.file(task_id))
            return data
        finally:
            if part.exists():
                part.unlink()
            self.release(task_id)

    def hold_mismatched_receipt(self, task_id):
        # A reader outside the worker may be first to observe the contradiction.
        # Persist the hold before another drain; terminal rows are never reopened.
        with self.db() as db:
            db.execute("UPDATE jobs SET state='unknown',error='receipt_mismatch' WHERE task_id=? "
                       "AND state NOT IN ('done','blocked','rejected') "
                       "AND (state!='unknown' OR error IS NOT 'receipt_mismatch')", (task_id,))

    def confirm_import(self, row, outcome):
        task_id = row["task_id"]
        sha = row["sha"]
        if sha is None and isinstance(outcome, dict) and outcome.get("receipt") is not None:
            evidence = json.loads(row["candidate"]).get("meta", {}).get("collection_evidence", {})
            sha = evidence.get("image_sha256")
        try:
            receipt = confirmed_import(outcome, task_id, row["source"], sha)
        except ReceiptMismatch:
            self.hold_mismatched_receipt(task_id)
            raise
        if receipt is not None:
            if row["state"] != "done":
                self.update(task_id, state="done")
            self.file(task_id).unlink(missing_ok=True)
        return receipt
