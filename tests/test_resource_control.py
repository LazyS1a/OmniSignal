import subprocess
import sys
import time

import pytest

from omnisignal.knowledge import resource_control as rc


def healthy():
    return 2048*rc.MIB, 256*rc.MIB, 1792*rc.MIB, 'fixture'


@pytest.fixture(autouse=True)
def ample(monkeypatch):
    monkeypatch.setattr(rc, '_memory', healthy)
    monkeypatch.setattr(rc.shutil, 'disk_usage', lambda _: type('Disk', (), {'free': 2048*rc.MIB})())


def test_shared_process_slot_and_crash_release(tmp_path):
    # A standalone interpreter avoids unrelated runpy tests mutating the main
    # module pathname used by Windows multiprocessing.spawn bootstrapping.
    ready = tmp_path / 'holder.ready'
    holder = '''
import sys,time
from pathlib import Path
from omnisignal.knowledge import resource_control as rc
rc._memory=lambda:(2048*rc.MIB,256*rc.MIB,1792*rc.MIB,'fixture')
with rc.image_slot(sys.argv[1],'collection'):
 Path(sys.argv[2]).write_text('ready')
 time.sleep(60)
'''
    process = subprocess.Popen([sys.executable, '-c', holder, str(tmp_path), str(ready)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic()+45
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.025)
        assert ready.exists(), f'worker did not acquire slot; exitcode={process.poll()}'
        with pytest.raises(rc.ResourceBlocked, match='decode_slot_busy'):
            with rc.image_slot(tmp_path, 'analysis'):
                pytest.fail('concurrent decoder admitted')
    finally:
        process.terminate(); process.communicate(timeout=10)
    assert process.poll() is not None
    with rc.image_slot(tmp_path, 'release'):
        pass


def test_nested_slot_and_exception_cleanup(tmp_path):
    with pytest.raises(ValueError):
        with rc.image_slot(tmp_path, 'analysis'):
            with rc.image_slot(tmp_path, 'release'):
                raise ValueError()
    with rc.image_slot(tmp_path, 'collection'):
        pass


def test_nested_scope_cannot_expand_reserved_budget(tmp_path):
    with rc.image_slot(tmp_path, 'collection', required_bytes=64*rc.MIB):
        with pytest.raises(rc.ResourceBlocked, match='nested_reservation_exceeded'):
            with rc.image_slot(tmp_path, 'release'): pass


def test_bounded_wait_can_follow_short_import(tmp_path):
    import threading
    started = threading.Event()
    def worker():
        with rc.image_slot(tmp_path, 'storage'):
            started.set()
            time.sleep(.1)
    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(5)
        with rc.image_slot(tmp_path, 'storage', wait_seconds=2): pass
    finally:
        thread.join(5)
    assert not thread.is_alive()


def test_bounded_wait_times_out_and_budget_failure_does_not_wait(tmp_path, monkeypatch):
    import threading
    started, release = threading.Event(), threading.Event()
    def worker():
        with rc.image_slot(tmp_path, 'storage'):
            started.set(); release.wait(5)
    thread = threading.Thread(target=worker); thread.start()
    try:
        assert started.wait(5)
        began = time.monotonic()
        with pytest.raises(rc.ResourceBlocked, match='decode_slot_busy'):
            with rc.image_slot(tmp_path, 'storage', wait_seconds=.1): pass
        assert .08 <= time.monotonic()-began < 2
    finally:
        release.set(); thread.join(5)
    monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 640*rc.MIB, 128*rc.MIB, 'fixture'))
    began = time.monotonic()
    with pytest.raises(rc.ResourceBlocked, match='memory_headroom_low'):
        with rc.image_slot(tmp_path, 'storage', wait_seconds=2): pass
    assert time.monotonic()-began < 1


def test_pressure_persists_and_requires_healthy_cooldown(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(rc.time, 'time', lambda: clock[0])
    monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 600*rc.MIB, 168*rc.MIB, 'fixture'))
    with pytest.raises(rc.ResourceBlocked, match='memory_headroom_low'):
        with rc.image_slot(tmp_path, 'release'): pass
    monkeypatch.setattr(rc, '_memory', healthy)
    with pytest.raises(rc.ResourceBlocked, match='cooldown'):
        with rc.image_slot(tmp_path, 'analysis'): pass
    clock[0] = 129
    with pytest.raises(rc.ResourceBlocked, match='cooldown'):
        with rc.image_slot(tmp_path, 'analysis'): pass
    clock[0] = 131
    with rc.image_slot(tmp_path, 'analysis'): pass
    assert rc.snapshot(tmp_path)['protection_reason'] is None


def test_darwin_image_admission_reads_page_size_and_fails_closed(monkeypatch):
    samples = iter([
        "1638400", "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 5.\nPages inactive: 12.\nPages speculative: 10.\n",
        "1638400", "Pages free: 5.",
        "1638400", "(page size of 16384 bytes)\nPages free: 101.\nPages inactive: 12.",
    ])
    monkeypatch.setattr(rc.subprocess, "check_output", lambda *a, **kw: next(samples))
    assert rc._darwin_memory() == (1638400, 83*16384, 17*16384, "darwin_vm_stat")
    for _ in range(2):
        assert rc._darwin_memory() == (None, None, None, "unknown")
    def timeout(*args, **kwargs):
        raise rc.subprocess.TimeoutExpired("vm_stat", 2)
    monkeypatch.setattr(rc.subprocess, "check_output", timeout)
    assert rc._darwin_memory() == (None, None, None, "unknown")


def test_unknown_memory_and_low_disk_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, '_memory', lambda: (None, None, None, 'unknown'))
    with pytest.raises(rc.ResourceBlocked, match='memory_observation_unknown'):
        with rc.image_slot(tmp_path, 'analysis'): pass
    monkeypatch.setattr(rc, '_memory', healthy)
    monkeypatch.setattr(rc.shutil, 'disk_usage', lambda _: type('Disk', (), {'free': 1})())
    with pytest.raises(rc.ResourceBlocked, match='disk_headroom_low'):
        with rc.image_slot(tmp_path, 'collection'): pass


def test_corrupt_protection_does_not_admit(tmp_path):
    path = rc._state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('broken')
    with pytest.raises(rc.ResourceBlocked, match='protection_state_unreadable'):
        with rc.image_slot(tmp_path, 'collection'): pass


def test_protection_write_failure_defers_not_bad_image(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 640*rc.MIB, 128*rc.MIB, 'fixture'))
    def fail(_): raise OSError('fixture disk failure')
    monkeypatch.setattr(rc.os, 'fsync', fail)
    with pytest.raises(rc.ResourceBlocked, match='protection_state_unwritable'):
        with rc.image_slot(tmp_path, 'collection'): pass


def test_observation_is_read_only_and_unknown_cpu_explicit(tmp_path):
    report = rc.snapshot(tmp_path)
    assert report['cpu_percent'] is None
    assert report['cpu_basis'] == 'not_sampled'
    assert report['decode_slots'] == 1
    assert not rc._state_path(tmp_path).exists()


def test_resource_scope_nested_restore(tmp_path):
    assert rc.current_root() is None
    with rc.resource_scope(tmp_path):
        assert rc.current_root() == tmp_path.resolve()
        with rc.resource_scope(tmp_path / 'nested'):
            assert rc.current_root() == (tmp_path / 'nested').resolve()
        assert rc.current_root() == tmp_path.resolve()
    assert rc.current_root() is None


def test_small_decode_admits_without_lowering_recovery_reserve(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 480*rc.MIB, 288*rc.MIB, 'fixture'))
    requested = rc.estimate_decode_bytes(1000, 1000)
    with rc.image_slot(tmp_path, 'analysis', required_bytes=requested):
        pass
    with pytest.raises(rc.ResourceBlocked, match='task_memory_budget'):
        with rc.image_slot(tmp_path, 'release', required_bytes=rc.estimate_decode_bytes(6000, 6000)): pass
    assert rc.RECOVERY_HEADROOM_BYTES == 128*rc.MIB
    assert not rc._state_path(tmp_path).exists()
    for _ in range(3):
        with pytest.raises(rc.ResourceBlocked, match='task_memory_budget'):
            with rc.image_slot(tmp_path, 'release', required_bytes=rc.estimate_decode_bytes(6000, 6000)): pass
        with rc.image_slot(tmp_path, 'analysis', required_bytes=requested): pass


def test_release_slot_deferral_is_not_invalid_image(tmp_path, monkeypatch):
    import io
    from PIL import Image
    from omnisignal.knowledge.release import _image
    monkeypatch.setenv('OMNISIGNAL_ISOLATED_PUBLICATION_DECODE', 'false')
    monkeypatch.setattr(rc, '_memory', lambda: (768*rc.MIB, 640*rc.MIB, 128*rc.MIB, 'fixture'))
    stream = io.BytesIO(); Image.new('RGB', (40, 40)).save(stream, format='PNG')
    with rc.resource_scope(tmp_path), pytest.raises(rc.ResourceBlocked, match='memory_headroom_low'):
        _image(stream.getvalue())
