"""Executor wiring: sample outside transactions, acknowledge only at claim gates."""
import json
import threading

from .resource_manager import ResourceManager, TTL
from .store import encode

ACK_KEY = 'resource_ack_v2'


def _object(raw):
    try:
        value = json.loads(raw) if raw else {}
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def decision(store, stage, component, db=None):
    return image_admission(store, stage, ResourceManager(store).admit(stage, component, db=db))


def image_admission(store, stage, value):
    if stage not in ('collection', 'analysis') or value['admission'] != 'allow':
        return value
    from .image_storage import expected_volume, checked_volume
    from omnisignal.knowledge.resource_control import ResourceBlocked, image_work_memory_block
    reason = image_work_memory_block(store.root)
    try:
        if reason is None and stage == 'collection':
            legacy = store.root / 'images'
            expected = expected_volume(legacy)
            if expected is not None:
                with checked_volume(legacy, expected):
                    pass
    except ResourceBlocked as error:
        reason = error.reason
    if reason is None:
        return value
    labels = {'memory_headroom': '容器内存余量不足，暂停领取需要解码的新任务',
              'resource_recovery_cooldown': '正在确认内存余量恢复',
              'image_data_volume_unavailable': '图片数据盘不可用，已暂停新图写入'}
    return {**value, 'admission': 'defer', 'would_admission': 'defer',
            'reason_code': reason, 'would_reason_code': reason, 'reason_text': labels.get(reason, reason),
            'proposed_limit': 0, 'would_limit': 0, 'limiting_factors': [reason],
            'next_evaluation_at': store.clock() + 30}


def claim_allowed(store, stage, component, db, *, active=0, recovery=False, executor_capacity=None):
    if recovery:
        return True
    value = decision(store, stage, component, db)
    if type(executor_capacity) is int and type(value['proposed_limit']) is int:
        value = {**value, 'proposed_limit': min(value['proposed_limit'], executor_capacity)}
    allowed = value['admission'] == 'allow'
    if allowed and value['enabled'] and type(value['proposed_limit']) is int and active >= value['proposed_limit']:
        allowed = False
        value = {**value, 'reason_code': 'inflight_limit'}
    row = db.execute('SELECT value FROM meta WHERE key=?', (ACK_KEY,)).fetchone()
    acknowledgments = _object(row[0] if row else None)
    if not isinstance(acknowledgments, dict):
        acknowledgments = {}
    acknowledgments[stage + ':' + component] = {
        'observed_revision': value['requested_revision'], 'observed_at': store.clock(),
        'effective': value['proposed_limit'] if value['admission'] == 'allow' else 0,
        'reason_code': value['reason_code'], 'admission': 'allow' if allowed else 'defer'}
    db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (ACK_KEY, encode(acknowledgments)))
    return allowed


def snapshot(store):
    manager = ResourceManager(store)
    with store.db() as db:
        config = manager.configuration(db)
        row = db.execute('SELECT value FROM meta WHERE key=?', (ACK_KEY,)).fetchone()
        acknowledgments = _object(row[0] if row else None)
        if not isinstance(acknowledgments, dict):
            acknowledgments = {}
        decisions = []
        for stage, component in [('collection', 'cloud'), ('analysis', 'analysis'), ('release', 'release')]:
            value = image_admission(store, stage, manager.preview(stage, component, db=db))
            ack = acknowledgments.get(stage + ':' + component, {})
            if not isinstance(ack, dict) or not isinstance(ack.get('observed_at'), (int, float)):
                ack = {}
            if (ack.get('observed_revision') == config['revision']
                    and 0 <= store.clock() - ack.get('observed_at', -TTL-1) <= TTL):
                value.update({k: ack.get(k) for k in ('effective', 'observed_revision')})
                value['acknowledged_at'] = ack['observed_at']
            decisions.append(value)
        waits = [_object(r[0]) for r in db.execute(
            "SELECT value FROM meta WHERE key LIKE 'resource-wait-v2:analysis:%'")]
    counts = {state: sum(v.get('state') == state for v in waits) for state in ('deferred', 'blocked')}
    return {'config': config, 'decisions': decisions, 'runtime': {
        'acknowledgments': acknowledgments, 'analysis_waits': counts}}


class ResourceSampler:
    def __init__(self, store):
        self.manager = ResourceManager(store)
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        def loop():
            while not self.stop_event.is_set():
                try:
                    self.manager.sample()
                except Exception:
                    # No invented healthy sample. Enabled gates become stale/unknown.
                    pass
                self.stop_event.wait(10)
        self.thread = threading.Thread(target=loop, name='omni-resource-sampler', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(25)
