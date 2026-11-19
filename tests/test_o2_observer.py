import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
import pytest


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


observer = load('o2_observer')
acceptance = load('o2_acceptance')


def test_resources_cpu_and_pid_identity(tmp_path):
    cg = tmp_path / 'cgroup'; cg.mkdir()
    for name, text in {'memory.current':'100', 'memory.peak':'200', 'memory.max':'805306368',
        'memory.stat':'anon 60\nfile 30\nkernel 10', 'memory.events':'oom 0\noom_kill 0',
        'cpu.stat':'usage_usec 100\nnr_throttled 2\nthrottled_usec 5',
        'cpu.max':'100000 100000', 'cgroup.procs':'42'}.items():
        (cg / name).write_text(text)
    proc = tmp_path / 'proc'; root = proc / '42'; root.mkdir(parents=True)
    fields = ['S', '1'] + ['0'] * 17 + ['12345'] + ['0'] * 3
    (root / 'stat').write_text('42 (weird ) process) ' + ' '.join(fields))
    (root / 'smaps_rollup').write_text('00400000-ffff0000 ---p 00000000 00:00 0 [rollup]\nRss: 10 kB\nPss: 8 kB')
    before = observer.resource_snapshot(cg, proc)
    assert before['unknown'] == []
    assert before['processes'] == [{'pid':42, 'ppid':1, 'starttime_ticks':12345, 'rss_bytes':10240, 'pss_bytes':8192}]
    after = {**before, 'monotonic_ns': before['monotonic_ns'] + 1_000_000_000,
        'cpu.stat': {'usage_usec':500100, 'nr_throttled':3, 'throttled_usec':105}}
    assert observer.cpu_delta(before, after)['quota_percent'] == 50
    assert observer.cpu_delta(after, before) == {'known':False}
    (cg / 'memory.peak').unlink()
    (root / 'smaps_rollup').unlink()
    partial = observer.resource_snapshot(cg, proc)
    assert 'memory.peak' in partial['unknown']
    assert 'process_unavailable:42' in partial['unknown']


def test_ledger_no_write_or_secret_leak(tmp_path):
    db_path = tmp_path / 'db.sqlite'
    with sqlite3.connect(db_path) as db:
        db.executescript('CREATE TABLE assets(id); CREATE TABLE releases(id); CREATE TABLE analysis_jobs(status,charged); CREATE TABLE analysis_usage(day,used);')
        db.executemany('INSERT INTO analysis_jobs VALUES (?,?)', [('waiting_remote',0), ('completed',1), ('secret-raw-status',0)])
        db.execute('INSERT INTO analysis_usage VALUES (?,?)', (datetime.now(timezone.utc).date().isoformat(), 12))
    baseline = db_path.read_bytes()
    journal = tmp_path / 'journal'; journal.mkdir()
    record = {'job_id':'a'*32, 'phase':'ready', 'payload':'sensitive-provider-body'}
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    (journal / ('a'*32 + '.json')).write_text(json.dumps({'record':record, 'sha256':hashlib.sha256(raw).hexdigest()}))
    result = observer.ledger(db_path, journal)
    assert result['quota']['used'] == 12
    assert result['quota']['uncharged_active_reserved'] == 1
    assert result['task_other_count'] == 1
    assert result['journal_counts'] == {'ready':1}
    assert 'sensitive' not in json.dumps(result) and 'secret' not in json.dumps(result)
    assert db_path.read_bytes() == baseline
    (journal / ('a'*32 + '.json')).write_text('{}')
    assert observer.ledger(db_path, journal)['journal_counts']['unreadable_or_invalid'] == 1


def signed_fixture(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from omnisignal.knowledge.release import _signed
    key = Ed25519PrivateKey.generate()
    raw = b'{}\n'
    (tmp_path / 'records.jsonl').write_bytes(raw)
    manifest = {'release_id':'release-one', 'sequence':1, 'files':[{'path':'records.jsonl', 'size':len(raw), 'sha256':hashlib.sha256(raw).hexdigest()}]}
    # Use the project canonical signing format.

    return key, manifest


def test_signed_inventory_and_corruption(tmp_path):
    from omnisignal.knowledge.release import _signed
    key, manifest = signed_fixture(tmp_path)
    signed = _signed(manifest, key, 'test-key')
    (tmp_path / 'manifest.json').write_text(json.dumps(signed))
    result = acceptance.check_release(tmp_path, {'test-key':key.public_key()})
    assert result['signature_verified'] and result['inventory_verified']
    assert not result['full_record_schema_and_image_decode_verified']
    assert not acceptance.compare_receiver(result, {'task_status':'SUCCEEDED'})['receiver_identity_verified']
    assert acceptance.compare_receiver(result, {**result, 'task_status':'SUCCEEDED'})['receiver_identity_verified']
    (tmp_path / 'records.jsonl').write_bytes(b'bad')
    with pytest.raises(ValueError):
        acceptance.check_release(tmp_path, {'test-key':key.public_key()})


def test_cli_bounded_and_sanitized(tmp_path):
    script = Path(observer.__file__)
    bad = subprocess.run([sys.executable, str(script), '--phase','before','--samples','0'], capture_output=True)
    assert bad.returncode != 0
    good = subprocess.run([sys.executable, str(script), '--phase','before','--cgroup',str(tmp_path),'--proc',str(tmp_path)], capture_output=True, text=True)
    value = json.loads(good.stdout)
    assert value['phase'] == 'before' and value['unknown']
    assert len(good.stdout.splitlines()) == 1



def test_receiver_poll_no_replay_and_identity_guard():
    class Client:
        def __init__(self, status): self.calls = 0; self.status = status
        def request(self, path):
            self.calls += 1
            return {'task': {'id':'original', 'status':self.status, 'error':'secret-body'}}
    client = Client('RUNNING')
    result = acceptance.poll_receiver(client, '/sync', 'original', attempts=2, sleep=lambda _: None)
    assert client.calls == 2 and result['reason'] == 'poll_budget_exhausted_preserve_task'
    assert 'secret' not in json.dumps(result)
    assert acceptance.poll_receiver(client, '/sync', 'different')['reason'] == 'target_task_not_visible'
    client.status = 'SUCCEEDED'
    assert acceptance.poll_receiver(client, '/sync', 'original')['task_status'] == 'SUCCEEDED'


def test_signature_tampering_and_unlisted_file(tmp_path):
    from omnisignal.knowledge.release import _signed
    key, manifest = signed_fixture(tmp_path)
    signed = _signed(manifest, key, 'test-key')
    signed['sequence'] = 999
    (tmp_path / 'manifest.json').write_text(json.dumps(signed))
    with pytest.raises(Exception):
        acceptance.check_release(tmp_path, {'test-key':key.public_key()})
    (tmp_path / 'manifest.json').write_text(json.dumps(_signed(manifest, key, 'test-key')))
    (tmp_path / 'extra').write_text('private')
    with pytest.raises(ValueError):
        acceptance.check_release(tmp_path, {'test-key':key.public_key()})
