import threading

import pytest
from omnisignal.workbench import allocator_reclaim as reclaim


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(reclaim, '_last_attempt', None)
    monkeypatch.setattr(reclaim, '_observation', lambda: {'rss_bytes': 123})


def test_unsupported_never_loads_libc(monkeypatch):
    monkeypatch.setattr(reclaim.sys, 'platform', 'win32')
    def unexpected(*a):raise AssertionError('unsupported platform must not load libc')
    monkeypatch.setattr(reclaim.ctypes, 'CDLL', unexpected)
    result=reclaim.release_idle_pages()
    assert result['status']=='unsupported' and result['attempted'] is False


@pytest.mark.parametrize('status,code',[('released',1),('no_effect',0),('unsupported',None)])
def test_outcome_and_cooldown(monkeypatch,status,code):
    calls=[]
    def trim():calls.append(True);return status,code
    clock=[100.0]
    monkeypatch.setattr(reclaim,'_trim',trim)
    monkeypatch.setattr(reclaim,'_clock',lambda:clock[0])
    assert reclaim.release_idle_pages()['status']==status
    assert reclaim.release_idle_pages()['status']=='cooldown'
    clock[0]+=31
    assert reclaim.release_idle_pages()['return_code']==code
    assert len(calls)==2


def test_failure_is_telemetry_not_exception(monkeypatch):
    def fail():raise OSError('synthetic libc failure')
    monkeypatch.setattr(reclaim,'_trim',fail)
    result=reclaim.release_idle_pages()
    assert result['status']=='failed'
    assert result['before']==result['after']=={'rss_bytes':123}


def test_concurrent_attempt_does_not_block(monkeypatch):
    entered,finish=threading.Event(),threading.Event()
    def held():
        entered.set()
        assert finish.wait(3)
        return 'no_effect',0
    monkeypatch.setattr(reclaim,'_trim',held)
    worker=threading.Thread(target=reclaim.release_idle_pages)
    worker.start()
    try:
        assert entered.wait(2)
        assert reclaim.release_idle_pages()=={'status':'busy','attempted':False}
    finally:
        finish.set();worker.join(3)
