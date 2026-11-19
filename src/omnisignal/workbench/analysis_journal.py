"""Private, durable outcome journal. It never invokes a model or changes quota.

The existing global analysis lock remains the live-owner authority. Expiry alone
must never steal an executing request. Files live outside all publication paths.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import traceback
import uuid

MAX_BYTES = 2 * 1024 * 1024
LEASE_SECONDS = 900


def diagnostic(error, stage):
    """Preserve SQLite codes and traceback locations, never SQL bound values."""
    code = getattr(error, 'sqlite_errorcode', None)
    name = getattr(error, 'sqlite_errorname', None)
    # Error messages can contain response text/SQL parameters. Only fixed SQLite
    # messages are safe to retain; traceback locals and source lines are omitted.
    message = str(error).lower()
    category = next((label for fragment, label in (
        ('database is locked', 'database_locked'), ('database table is locked', 'table_locked'),
        ('database is busy', 'database_busy'), ('disk is full', 'disk_full'),
        ('readonly database', 'readonly'), ('no such column', 'schema_column'),
        ('no such table', 'schema_table'), ('disk i/o error', 'io_error')) if fragment in message), 'other')
    frames = [{'file': Path(f.filename).name, 'function': f.name, 'line': f.lineno}
              for f in traceback.extract_tb(error.__traceback__)[-20:]]
    return {'stage': stage, 'type': type(error).__name__, 'category': category,
            'sqlite_code': code if type(code) is int else None,
            'sqlite_name': name if isinstance(name, str) and re.fullmatch(r'SQLITE_[A-Z_]+', name) else None,
            'frames': frames}


class AnalysisJournal:
    def __init__(self, root, clock):
        self.root = Path(root) / 'analysis-journal-v1'
        if self.root.is_symlink():
            raise ValueError('journal_path_invalid')
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.clock = clock

    def path(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r'[a-f0-9]{32}', job_id):
            raise ValueError('journal_job_invalid')
        path = self.root / (job_id + '.json')
        if path.is_symlink():
            raise ValueError('journal_path_invalid')
        return path

    def read(self, job_id):
        path = self.path(job_id)
        if not path.exists():
            return None
        if not 0 < path.stat().st_size <= MAX_BYTES:
            raise ValueError('journal_size_invalid')
        wrapper = json.loads(path.read_text(encoding='utf-8'))
        value = wrapper['record']
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')
        if hashlib.sha256(raw).hexdigest() != wrapper['sha256']:
            raise ValueError('journal_checksum_invalid')
        if (value.get('job_id') != job_id or value.get('phase') not in {'in_flight', 'ready', 'held'}
                or not re.fullmatch(r'[a-f0-9]{32}', value.get('token', ''))
                or type(value.get('expires_at')) not in (int, float)
                or not math.isfinite(value['expires_at'])):
            raise ValueError('journal_record_invalid')
        return value

    def write(self, value):
        path = self.path(value['job_id'])
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')
        wrapper = json.dumps({'record': value, 'sha256': hashlib.sha256(raw).hexdigest()},
                             ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(wrapper) > MAX_BYTES:
            raise ValueError('journal_size_invalid')
        temporary = self.root / (uuid.uuid4().hex + '.tmp')
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(wrapper)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            if os.name != 'nt':
                fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)

    def begin(self, job):
        if self.read(job['id']) is not None:
            raise ValueError('journal_unresolved_attempt')
        value = {'job_id': job['id'], 'asset_id': job['asset_id'], 'provider': job['provider'],
                 'cache_key': job['cache_key'], 'input_binding': job.get('input_binding'),
                 'started_at': job.get('started_at'), 'token': uuid.uuid4().hex,
                 'expires_at': self.clock() + LEASE_SECONDS, 'phase': 'in_flight'}
        self.write(value)
        return value

    def ready(self, value, outcome):
        value = {**value, 'phase': 'ready', 'outcome': outcome}
        self.write(value)
        return value

    def remove(self, job_id):
        self.path(job_id).unlink(missing_ok=True)

    def pending(self):
        return [path.stem for path in sorted(self.root.glob('*.json'))]

    def public_status(self, job_id):
        try:
            value = self.read(job_id)
            if value is None:
                return None
            return {'phase': value['phase'], 'lease_expires_at': value['expires_at'],
                    'result_staged': value['phase'] in {'ready', 'held'},
                    'diagnostic': value.get('diagnostic'), 'model_retry_allowed': False}
        except (ValueError, KeyError, TypeError, OSError):
            return {'phase': 'journal_unreadable', 'model_retry_allowed': False}
