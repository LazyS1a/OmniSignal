"""Real durable boundary and two-stage scheduling; no source/provider traffic."""
import json
import threading

import pytest

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.workbench import collection
from omnisignal.workbench.cloud_concurrency import CloudDispatcher, StagingExecutor, Session, source_states
from omnisignal.workbench.store import Store
from test_plan_pipeline import URLS, png


class Network:
    def __init__(self):
        self.images = []
        self.pages = []
        self.lock = threading.Lock()

    def factory(self, hosts, reserve):
        network = self
        class Fetcher:
            def get(self, url, *, image=False):
                assert reserve() is True
                with network.lock:
                    (network.images if image else network.pages).append(url)
                return png(20 if 'bpando' in url else 80) if image else b'<fixture/>'
        return Fetcher()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_CLOUD_PLAN_V22_SOURCES', 'bpando,potw,itsnicethat,adsofbrands')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_CLOUD_CONCURRENCY', '2')
    for key in ('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', 'OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS',
                'OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS'):
        monkeypatch.delenv(key, raising=False)
    clock = [1800000000.0]
    store = Store(tmp_path / 'store', clock=lambda: clock[0], recover_publications=False)
    network = Network()
    collector = collection.WorkbenchCollector(store, fetcher_factory=network.factory, clock=lambda: clock[0])
    dispatcher = CloudDispatcher(collector, min_free=0)
    collector._cloud = dispatcher
    plans = {}
    for source in ('bpando', 'potw'):
        plan = store.create_plan({'name': source, 'source_id': source, 'request_limit': 100, 'interval_hours': 6}, 'test')
        plans[source] = store.control_plan(plan['id'], {'action': 'resume', 'expected_revision': plan['revision']}, 'test')
    monkeypatch.setattr(collection, '_discover', lambda site, config, fetcher: (b'<fixture/>', [URLS[site]]))
    monkeypatch.setattr(collection, '_extract', lambda site, document, url:
        {'title': 'fixture', 'text': 'Observed body', 'candidates': [{'url': f'https://example.test/{site}.png'}]})
    yield store, collector, dispatcher, plans, network, clock
    collector._stopping.set()
    dispatcher.close()


def test_discovery_handoff_has_no_image_io_before_execution_stage(setup, monkeypatch):
    store, _, dispatcher, plans, network, _ = setup
    execution_started, release = threading.Event(), threading.Event()
    original = Session.execute
    def gated(session):
        if session.discovered:
            execution_started.set()
            assert release.wait(5)
        return original(session)
    monkeypatch.setattr(Session, 'execute', gated)
    session = dispatcher.submit(plans['bpando']['id'])
    try:
        assert execution_started.wait(5)
        assert network.images == []
        with store.db() as db:
            assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM collection_tasks WHERE status='ready'").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM meta WHERE key LIKE 'collector.plan-observation.v1:%'").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM meta WHERE key LIKE 'collector.plan-candidate.v1:%'").fetchone()[0] == 1
    finally:
        release.set()
    assert session.done.wait(5)
    assert session.result['imported'] == 1


def test_disk_wait_visible_in_plan_and_same_candidate_resumes(setup):
    store, _, dispatcher, plans, network, _ = setup
    plan_id = plans['bpando']['id']
    dispatcher.min_free = 10**18
    first = dispatcher.submit(plan_id)
    assert first.done.wait(10)
    assert first.result['reason_code'] == 'disk_backpressure'
    assert first.result['reason'] == collection.explain('disk_backpressure')
    assert not network.images
    dispatcher.min_free = 0
    second = dispatcher.submit(plan_id, force=True)
    assert second.done.wait(10) and second.result['imported'] == 1
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1


def test_slow_source_keeps_owner_while_other_source_completes(setup, monkeypatch):
    store, collector, dispatcher, plans, network, _ = setup
    entered, release = threading.Event(), threading.Event()
    def discover(site, config, fetcher):
        if site == 'bpando':
            entered.set()
            assert release.wait(5)
        return b'<fixture/>', [URLS[site]]
    monkeypatch.setattr(collection, '_discover', discover)
    slow = dispatcher.submit(plans['bpando']['id'])
    assert entered.wait(5)
    try:
        fast = dispatcher.submit(plans['potw']['id'])
        assert fast.done.wait(5) and fast.result['imported'] == 1
        assert not slow.done.is_set()
        # Same source cannot start a second plan or use legacy after flag flip.
        other = store.create_plan({'name': 'other', 'source_id': 'bpando'}, 'test')
        other = store.control_plan(other['id'], {'action': 'resume', 'expected_revision': other['revision']}, 'test')
        assert dispatcher.submit(other['id'], force=True) is None
        monkeypatch.setenv('OMNISIGNAL_WORKBENCH_CLOUD_CONCURRENCY', '0')
        assert collector.run(other['id'], force=True) is None
        with store.db() as db:
            assert db.execute('SELECT active_run FROM plans WHERE id=?', (plans['bpando']['id'],)).fetchone()[0] == slow.run_id
    finally:
        release.set()
    assert slow.done.wait(5)


def test_timeout_backoff_is_source_local_and_status_is_readonly(setup, monkeypatch):
    store, collector, dispatcher, plans, _, clock = setup
    monkeypatch.setattr(collection, '_discover', lambda site, config, fetcher:
        (_ for _ in ()).throw(FetchError('response_timeout')) if site == 'bpando' else (b'<fixture/>', [URLS[site]]))
    slow = dispatcher.submit(plans['bpando']['id'])
    fast = dispatcher.submit(plans['potw']['id'])
    assert slow.done.wait(5) and fast.done.wait(5)
    states = {s['source_id']: s for s in collector.cloud_status()}
    assert states['bpando']['last_reason'] == 'response_timeout'
    assert states['bpando']['retry_at'] > clock[0]
    assert fast.result['imported'] == 1
    with store.db() as db:
        db.execute('UPDATE plans SET next_run=0 WHERE id=?', (plans['bpando']['id'],))
        before = db.execute('SELECT count(*) FROM runs').fetchone()[0]
    assert dispatcher.submit(plans['bpando']['id']) is None
    source_states(store)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM runs').fetchone()[0] == before


def test_shared_last_slot_never_exceeded_by_two_cloud_sources(setup, monkeypatch):
    store, _, dispatcher, plans, _, _ = setup
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '1')
    sessions = [dispatcher.submit(plan['id']) for plan in plans.values()]
    assert all(s.done.wait(10) for s in sessions)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 1
    assert sum(s.result['imported'] for s in sessions) == 1


def test_restart_executes_durable_candidates_without_source_refetch(setup, monkeypatch):
    store, collector, dispatcher, plans, network, _ = setup
    plan = plans['bpando']
    run_id = store.claim_plan(plan['id'], force=True)
    stage = StagingExecutor(store, plan['id'], run_id, 'bpando', network.factory([], lambda: True), min_free=0)
    url = URLS['bpando']
    outcome = stage.process_article({'title': 'fixture', 'text': 'Observed body',
        'candidates': [{'url': 'https://example.test/bpando.png'}]}, b'<fixture/>', url, collection.project_id('bpando', url))
    assert not outcome['selected_candidates_acquired'] and not network.images
    store.finish_run(plan['id'], run_id, 'interrupted', 'fixture process restart', 0)
    monkeypatch.setattr(collection, '_discover', lambda *args: pytest.fail('durable recovery must not refetch source'))
    session = dispatcher.submit(plan['id'], force=True)
    assert session.done.wait(5)
    assert session.result['imported'] == 1 and len(network.images) == 1
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_tasks').fetchone()[0] == 1


def test_sweep_is_nonblocking_and_stop_does_not_release_live_source(setup, monkeypatch):
    store, collector, dispatcher, plans, _, _ = setup
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    def discover(site, config, fetcher):
        if site == 'bpando':
            entered.set()
            assert release.wait(5)
        return b'<fixture/>', [URLS[site]]
    monkeypatch.setattr(collection, '_discover', discover)
    collector.sweep()
    assert entered.wait(5)
    session = dispatcher.sessions['bpando']
    waiter = threading.Thread(target=lambda: (collector.stop(), stopped.set()))
    waiter.start()
    try:
        assert not stopped.wait(.1)
        with store.db() as db:
            assert db.execute('SELECT status FROM runs WHERE id=?', (session.run_id,)).fetchone()[0] == 'running'
    finally:
        release.set()
    waiter.join(5)
    assert stopped.is_set()


def test_queue_has_two_stage_workers_and_one_session_per_source(setup, monkeypatch):
    _, _, dispatcher, plans, _, _ = setup
    assert dispatcher.pool._max_workers == 2
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(collection, '_discover', lambda *args: (entered.set(), release.wait(5), (b'<fixture/>', [URLS['bpando']]))[-1])
    session = dispatcher.submit(plans['bpando']['id'])
    assert entered.wait(5)
    try:
        assert dispatcher.submit(plans['bpando']['id'], force=True) is None
        assert len(dispatcher.sessions) == 1
    finally:
        release.set()
    assert session.done.wait(5)


def test_four_sources_have_at_most_two_simultaneous_discovery_stages(setup, monkeypatch):
    store, _, dispatcher, plans, _, _ = setup
    for source in ('adsofbrands', 'itsnicethat'):
        plan = store.create_plan({'name': source, 'source_id': source}, 'test')
        plans[source] = store.control_plan(plan['id'], {'action': 'resume', 'expected_revision': plan['revision']}, 'test')
    lock, two, release = threading.Lock(), threading.Event(), threading.Event()
    count = {'active': 0, 'maximum': 0, 'entered': 0}
    def discover(site, config, fetcher):
        with lock:
            count['active'] += 1
            count['entered'] += 1
            count['maximum'] = max(count['maximum'], count['active'])
            if count['active'] == 2:
                two.set()
        try:
            assert release.wait(5)
            return b'<fixture/>', [URLS[site]]
        finally:
            with lock:
                count['active'] -= 1
    monkeypatch.setattr(collection, '_discover', discover)
    sessions = [dispatcher.submit(plan['id']) for plan in plans.values()]
    try:
        assert two.wait(5)
        assert count['entered'] == count['maximum'] == 2
        assert len(dispatcher.sessions) == 4
    finally:
        release.set()
    assert all(s.done.wait(10) for s in sessions)
    assert count['entered'] == 4 and count['maximum'] == 2


def test_second_dispatcher_cannot_claim_another_plan_for_live_source(setup, monkeypatch):
    store, collector, dispatcher, plans, _, _ = setup
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(collection, '_discover', lambda *args: (entered.set(), release.wait(5), (b'<fixture/>', [URLS['bpando']]))[-1])
    session = dispatcher.submit(plans['bpando']['id'])
    assert entered.wait(5)
    other = store.create_plan({'name': 'other instance', 'source_id': 'bpando'}, 'test')
    other = store.control_plan(other['id'], {'action': 'resume', 'expected_revision': other['revision']}, 'test')
    second = CloudDispatcher(collector, min_free=0)
    try:
        assert second.submit(other['id'], force=True) is None
    finally:
        second.close()
        release.set()
    assert session.done.wait(5)


def test_global_decode_import_gate_keeps_network_lanes_independent(setup, monkeypatch):
    store, collector, dispatcher, plans, network, _ = setup
    original_import, original_factory = store.import_asset, network.factory
    entered, release, two_images = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    count = {'active': 0, 'max': 0}
    def import_asset(*args, **kwargs):
        with lock:
            count['active'] += 1
            count['max'] = max(count['max'], count['active'])
        entered.set()
        try:
            assert release.wait(5)
            return original_import(*args, **kwargs)
        finally:
            with lock:
                count['active'] -= 1
    def factory(hosts, reserve):
        base = original_factory(hosts, reserve)
        class Fetcher:
            def get(self, url, *, image=False):
                value = base.get(url, image=image)
                if image and len(network.images) == 2:
                    two_images.set()
                return value
        return Fetcher()
    monkeypatch.setattr(store, 'import_asset', import_asset)
    collector.factory = factory
    sessions = [dispatcher.submit(plan['id']) for plan in plans.values()]
    try:
        assert entered.wait(5) and two_images.wait(5)
        assert count['max'] == count['active'] == 1
    finally:
        release.set()
    assert all(s.done.wait(5) for s in sessions)
    assert count['max'] == 1


def test_disabling_both_flags_cannot_replay_pending_tasks_via_legacy(setup, monkeypatch):
    store, collector, _, plans, network, _ = setup
    plan = plans['bpando']
    run_id = store.claim_plan(plan['id'], force=True)
    stage = StagingExecutor(store, plan['id'], run_id, 'bpando', network.factory([], lambda: True), min_free=0)
    url = URLS['bpando']
    stage.process_article({'title': 'fixture', 'text': 'Observed body',
        'candidates': [{'url': 'https://example.test/bpando.png'}]}, b'fixture', url, collection.project_id('bpando', url))
    store.finish_run(plan['id'], run_id, 'interrupted', 'fixture', 0)
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_CLOUD_CONCURRENCY')
    monkeypatch.delenv('OMNISIGNAL_WORKBENCH_CLOUD_PLAN_V22_SOURCES')
    assert collector.run(plan['id'], force=True) is None
    assert not network.images


def test_backlog_reenters_sweep_after_sixty_seconds_not_six_hours(setup, monkeypatch):
    store, collector, dispatcher, plans, network, clock = setup
    store.control_plan(plans['potw']['id'], {'action': 'pause', 'expected_revision': plans['potw']['revision']}, 'test')
    monkeypatch.setattr(collection, '_extract', lambda site, document, url:
        {'title': 'fixture', 'text': 'Observed body',
         'candidates': [{'url': f'https://example.test/bpando-{i}.png'} for i in range(21)]})
    session = dispatcher.submit(plans['bpando']['id'])
    assert session.done.wait(15)
    assert session.result['attempted_images'] == 20
    assert session.result['reason_code'] == 'recovery_pending'
    with store.db() as db:
        assert db.execute('SELECT next_run FROM plans WHERE id=?', (plans['bpando']['id'],)).fetchone()[0] == clock[0] + 21600
    captured = []
    original = dispatcher.submit
    def submit(*args, **kwargs):
        candidate = original(*args, **kwargs)
        if candidate:
            captured.append(candidate)
        return candidate
    monkeypatch.setattr(dispatcher, 'submit', submit)
    clock[0] += 59
    collector.sweep()
    assert captured == []
    pages_before = list(network.pages)
    clock[0] += 1
    collector.sweep()
    assert len(captured) == 1 and captured[0].done.wait(10)
    assert captured[0].result['attempted_images'] == 1
    assert network.pages == pages_before
    assert len(network.images) == 21
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM collection_task_receipts').fetchone()[0] == 21


def test_transient_source_retry_uses_cooldown_even_without_durable_candidates(setup, monkeypatch):
    _, collector, dispatcher, plans, _, clock = setup
    monkeypatch.setattr(collection, '_discover', lambda *args: (_ for _ in ()).throw(FetchError('response_timeout')))
    session = dispatcher.submit(plans['bpando']['id'])
    assert session.done.wait(5)
    monkeypatch.setattr(collection, '_discover', lambda site, *args: (b'fixture', [URLS[site]]))
    clock[0] += 60
    captured = []
    original = dispatcher.submit
    def submit(*args, **kwargs):
        candidate = original(*args, **kwargs)
        if candidate:
            captured.append(candidate)
        return candidate
    monkeypatch.setattr(dispatcher, 'submit', submit)
    collector.sweep()
    retried = next(s for s in captured if s.source == 'bpando')
    assert retried.done.wait(5) and retried.result['imported'] == 1


def test_real_image_validation_is_globally_serialized_without_generator_deadlock(setup, monkeypatch):
    from omnisignal.knowledge import curation
    _, collector, dispatcher, plans, network, _ = setup
    original_inspect, original_factory = curation.inspect_image, network.factory
    entered, release, two_images = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    counts = {'active': 0, 'maximum': 0, 'calls': 0}
    def inspect(*args, **kwargs):
        with lock:
            counts['active'] += 1
            counts['calls'] += 1
            counts['maximum'] = max(counts['maximum'], counts['active'])
        entered.set()
        try:
            assert release.wait(5)
            return original_inspect(*args, **kwargs)
        finally:
            with lock:
                counts['active'] -= 1
    def factory(hosts, reserve):
        base = original_factory(hosts, reserve)
        class Fetcher:
            def get(self, url, *, image=False):
                value = base.get(url, image=image)
                if image and len(network.images) == 2:
                    two_images.set()
                return value
        return Fetcher()
    monkeypatch.setattr(curation, 'inspect_image', inspect)
    collector.factory = factory
    sessions = [dispatcher.submit(plan['id']) for plan in plans.values()]
    try:
        assert entered.wait(5) and two_images.wait(5)
        assert counts['maximum'] == counts['active'] == 1
    finally:
        release.set()
    assert all(s.done.wait(5) and s.result['imported'] == 1 for s in sessions)
    assert counts['calls'] == 2 and counts['maximum'] == 1


@pytest.mark.parametrize('source', ['bpando', 'potw'])
@pytest.mark.parametrize('gate', ['allowed', 'paused', 'exhausted', 'stopped'])
def test_dispatcher_reservation_contract_at_real_transport_boundary(setup, monkeypatch, source, gate):
    from omnisignal.workbench import potw_transport
    store, collector, dispatcher, plans, _, _ = setup
    callbacks, io_calls = [], []
    def factory(hosts, reserve):
        callbacks.append(reserve)
        return type('Unused', (), {})()
    collector.factory = factory
    monkeypatch.setattr(dispatcher, '_schedule', lambda session, phase: None)
    session = dispatcher.submit(plans[source]['id'])
    callback = callbacks[0]
    if gate == 'paused':
        plan = next(p for p in store.list_plans() if p['id'] == plans[source]['id'])
        store.control_plan(plan['id'], {'action': 'pause', 'expected_revision': plan['revision']}, 'test')
    elif gate == 'exhausted':
        for _ in range(100):
            assert store.reserve_request(plans[source]['id'], session.run_id)
    elif gate == 'stopped':
        collector._stopping.set()
    def lower_io(*args, **kwargs):
        io_calls.append(1)
        return b'actual-lower-io'
    if source == 'bpando':
        transport = collection.BudgetedFetcher(['bpando.org'], callback)
        transport.opener.opener = type('Opener', (), {'open': staticmethod(lower_io)})()
        call = lambda: transport.opener.open('https://bpando.org/example')
    else:
        transport = potw_transport.POTWTransport(['packagingoftheworld.com'], callback)
        def fetch(*args, **kwargs):
            return 200, lower_io(), 'text/html'
        monkeypatch.setattr(potw_transport, '_fetch', fetch)
        call = lambda: transport._raw('https://packagingoftheworld.com/example', cap=1000,
                                      host='packagingoftheworld.com', check_robots=False)
    with store.db() as db:
        before = db.execute('SELECT requests FROM runs WHERE id=?', (session.run_id,)).fetchone()[0]
    if gate == 'allowed':
        call()
        assert len(io_calls) == 1
    else:
        with pytest.raises(FetchError):
            call()
        assert io_calls == []
    with store.db() as db:
        after = db.execute('SELECT requests FROM runs WHERE id=?', (session.run_id,)).fetchone()[0]
    assert after - before == (1 if gate == 'allowed' else 0)
