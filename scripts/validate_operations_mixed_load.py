"""Isolated Linux resource acceptance; synthetic images, offline model, no network.

Run against the frozen image with tests on PYTHONPATH, a fresh writable /teststate,
finite 768 MiB cgroup, no production mounts or provider credentials. This is not
a collector/network, real-model, or DeepFlare acceptance test. No pytest runner:
the unit-test synthetic memory fixture must NOT replace real cgroup observations.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import gc
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import threading
import time
import traceback

from PIL import Image
import pytest
from omnisignal.knowledge import release, resource_control as rc
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.pipeline_control import PipelineControl
from test_workbench_auto_editorial import setup, complete, SUGGESTION
from test_workbench_publication_use import enable
from test_publish_short_transactions import publish


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--profile', choices=('normal', 'large'), default='normal')
    parser.add_argument('--drain-retry', action='store_true', help='Retry only private fixture publication after analysis drains')
    parser.add_argument('--external-fixtures', action='store_true', help='Generate compressed fixtures in disposable child before measuring workload')
    parser.add_argument('--keep-workers', action='store_true', help='Require publication recovery before persistent worker threads exit')
    args = parser.parse_args()
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=False)
    assert rc._memory()[3] == 'cgroup_v2'
    assert rc._memory()[0] == 768 * rc.MIB
    events = Counter()
    samples = []
    sampling_errors = []
    finished = threading.Event()
    lock = threading.Lock()
    report = {'paid_calls': 0, 'real_model': False, 'real_network_collection': False,
              'production_data': False, 'image_dimensions': [], 'passed': False, 'profile': args.profile,
              'phases': [], 'drain_retry': args.drain_retry, 'external_fixtures': args.external_fixtures,
              'keep_workers': args.keep_workers}
    publish_size = (7600, 5000) if args.profile == 'large' else (4000, 3000)
    analysis_size = (6000, 4000) if args.profile == 'large' else (3000, 2000)
    import_size = (4000, 3000) if args.profile == 'large' else (2400, 1800)
    fixture_paths = root / 'compressed-fixtures'
    if args.external_fixtures:
        fixture_paths.mkdir()
        specs = [(1, publish_size)] + [(i, analysis_size) for i in range(2, 5)] + [(i, import_size) for i in range(10, 14)]
        source = """import json,sys
from pathlib import Path
from PIL import Image
root=Path(sys.argv[1])
for index, dimensions in json.loads(sys.argv[2]):
 with Image.new('RGB',tuple(dimensions),(index*23%256,61,137)) as image:
  image.save(root/(str(index)+'.png'),'PNG')
"""
        subprocess.run([sys.executable, '-c', source, str(fixture_paths), json.dumps(specs)], check=True, timeout=60)

    def process_memory():
        """RSS/PSS across this cgroup; distinguish file cache from live processes."""
        result = []
        for value in Path('/sys/fs/cgroup/cgroup.procs').read_text().split():
            try:
                values = {}
                for line in Path('/proc', value, 'smaps_rollup').read_text().splitlines():
                    fields = line.split()
                    if fields[0].rstrip(':') in ('Rss', 'Pss', 'Pss_Anon', 'Pss_File', 'Private_Dirty'):
                        values[fields[0].rstrip(':') + '_bytes'] = int(fields[1]) * 1024
                result.append({'pid': int(value), 'is_parent': int(value) == os.getpid(), **values})
            except (OSError, ValueError):
                pass
        return result

    def observation():
        cg = Path('/sys/fs/cgroup')
        stat = {k: int(v) for k, v in (line.split() for line in (cg/'memory.stat').read_text().splitlines())}
        return {'t': time.monotonic(), 'memory': int((cg/'memory.current').read_text()),
                'anon': stat['anon'], 'file': stat['file'], 'kernel': stat.get('kernel'),
                'processes': process_memory(),
                'cpu': dict(line.split() for line in (cg/'cpu.stat').read_text().splitlines())}

    def phase(name):
        report['phases'].append({'name': name, **observation()})

    def sample():
        while not finished.is_set():
            try:
                samples.append(observation())
            except (OSError, ValueError, KeyError) as exc:
                sampling_errors.append(type(exc).__name__)
                break
            finished.wait(.1)

    def memory_events():
        return {k: int(v) for k, v in (line.split() for line in Path('/sys/fs/cgroup/memory.events').read_text().splitlines())}

    baseline = memory_events()
    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    patch = pytest.MonkeyPatch()
    active = 0
    peak = 0
    calls = []
    two = threading.Event()
    unblock = threading.Event()

    class Provider:
        cache_identity = 'offline-mixed-load-v1'
        model_version = 'offline-fixture'

        def fork_for_worker(self):
            return Provider()

        def analyze(self, asset, image):
            nonlocal active, peak
            with lock:
                calls.append(asset['id'])
                active += 1
                peak = max(peak, active)
                if active == 2:
                    two.set()
            try:
                assert unblock.wait(100), 'offline provider bounded wait expired'
                return deepcopy(SUGGESTION)
            finally:
                with lock:
                    active -= 1

    def image_bytes(index, dimensions):
        if args.external_fixtures:
            return (fixture_paths / (str(index)+'.png')).read_bytes()
        output = io.BytesIO()
        with Image.new('RGB', dimensions, (index * 23 % 256, 61, 137)) as image:
            image.save(output, 'PNG')
        return output.getvalue()

    def imported(store, index, dimensions):
        payload = image_bytes(index, dimensions)
        item = store.import_asset({'title': 'Synthetic mixed-load fixture', 'source_id': 'potw',
                 'source_url': 'https://example.invalid/mixed/' + str(index)}, payload)
        report['image_dimensions'].append(list(dimensions))
        return item

    def retry_resource(fn, seconds=50):
        until = time.monotonic() + seconds
        while True:
            try:
                return fn()
            except rc.ResourceBlocked as exc:
                with lock:
                    events[exc.reason] += 1
                if time.monotonic() >= until:
                    raise
                time.sleep(.25)

    try:
        fixture = setup.__wrapped__(root, patch)
        store, old_analysis, auto, _, key = fixture
        item, _ = complete(store, old_analysis, auto, imported(store, 1, publish_size))
        phase('publication_fixture_ready')
        auto.tick()
        enable(auto)
        service = AnalysisService(store, Provider(), worker_count=2)
        assets = []
        for index in range(2, 5):
            asset = imported(store, index, analysis_size)
            assets.append(store.review(asset['id'], {'expected_revision': asset['revision'],
                'permissions': {'analysis': 'allowed', 'display': 'unknown', 'export': 'unknown'},
                'permission_note': 'Self-generated isolated fixture'}, 'test', 'admin'))
        jobs = [service.enqueue(a['id'], a['revision'], 'test') for a in assets]
        phase('analysis_fixtures_ready')
        usage_before = service.configuration()['used']
        # Count real publication pixel decodes, including repeated verification.
        original = release._image_decode
        decode_times = []
        def decoded(data):
            began = time.monotonic()
            try:
                return original(data)
            finally:
                with lock:
                    decode_times.append(time.monotonic()-began)
        patch.setattr(release, '_image_decode', decoded)

        def execute():
            deadline = time.monotonic() + 85
            while time.monotonic() < deadline:
                result = service.run_pending()
                if result and result.get('status') == 'completed':
                    return result
                time.sleep(.1)
            raise AssertionError('analysis local poll did not complete')

        control = PipelineControl(store)
        def collect():
            for index in range(10, 14):
                retry_resource(lambda: imported(store, index, import_size))
            return 4

        began = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [pool.submit(execute) for _ in range(2)]
            try:
                assert two.wait(45), 'two offline model calls did not overlap'
                phase('two_model_waits')
                control.update({'analysis': True}, 0, 'test', 'mixed-load safe pause')
                before = len(calls)
                assert service.run_pending() is None
                assert len(calls) == before == 2
                collector = pool.submit(collect)
                publisher = pool.submit(retry_resource, lambda: publish(store, auto, item))
                assert collector.result(timeout=55) == 4
                phase('four_imports_done')
                try:
                    publication = publisher.result(timeout=55)
                    assert publication['status'] == 'published'
                    report['publication_during_model_wait'] = True
                except rc.ResourceBlocked as exc:
                    phase('publication_deferred')
                    report['publication_during_model_wait'] = False
                    report['publication_defer_reason'] = exc.reason
                    if not args.drain_retry:
                        raise
                assert active == 2, 'load did not overlap model waits'
            finally:
                unblock.set()
            results = [t.result(timeout=20) for t in tasks]
            phase('analysis_drained_workers_alive')
            if args.keep_workers and not report.get('publication_during_model_wait'):
                gc.collect()
                phase('before_retry_workers_alive')
                publication = retry_resource(lambda: publish(store, auto, item))
                report['publication_with_workers_alive'] = publication['status'] == 'published'
        phase('two_analysis_drained')
        assert {r['id'] for r in results} == {j['id'] for j in jobs[:2]}
        assert len(calls) == 2 and peak == 2
        assert service.configuration()['used'] - usage_before == 2
        control.update({'analysis': False}, 1, 'test', 'resume queued fixture')
        assert execute()['id'] == jobs[2]['id']
        assert len(calls) == len(set(calls)) == 3
        assert service.configuration()['used'] - usage_before == 3
        phase('third_analysis_drained')
        if not report.get('publication_during_model_wait') and not report.get('publication_with_workers_alive'):
            # No paid retry; same isolated signed candidate / job identity only.
            gc.collect()
            phase('before_publication_retry_after_drain')
            publication = retry_resource(lambda: publish(store, auto, item))
            report['publication_after_drain'] = publication['status'] == 'published'
        with rc.resource_scope(store.root):
            release.verify_release(store.root/'published'/'releases'/publication['version'],
                                   {'synthetic-key': key.public_key()})
        report.update(mixed_seconds=time.monotonic()-began, offline_model_peak=peak,
                      offline_calls=len(calls), new_imports=4, publication_verified=True,
                      safe_pause_and_resume=True, usage_delta=3,
                      publication_pixel_decodes=len(decode_times), publication_decode_seconds=sum(decode_times))
        # Real task-specific denial: no artificial memory allocation or OOM injection.
        try:
            with rc.image_slot(store.root, 'release', required_bytes=768*rc.MIB):
                raise AssertionError('impossible task admitted')
        except rc.ResourceBlocked as exc:
            assert exc.reason == 'task_memory_budget'
        with rc.image_slot(store.root, 'collection', required_bytes=64*rc.MIB):
            pass
        report['large_denial_small_progress'] = True
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
    finally:
        unblock.set()
        patch.undo()
        gc.collect()
        phase('final_after_gc')
        finished.set()
        sampler.join(2)
        after = memory_events()
        report['memory_events_delta'] = {k: after[k]-baseline.get(k, 0) for k in after}
        report['sample_count'] = len(samples)
        report['sampling_errors'] = sampling_errors
        report['sampled_memory_peak_bytes'] = max((s['memory'] for s in samples), default=0)
        report['sampled_anon_peak_bytes'] = max((s['anon'] for s in samples), default=0)
        report['sampled_file_peak_bytes'] = max((s['file'] for s in samples), default=0)
        report['sampled_parent_rss_peak_bytes'] = max((p.get('Rss_bytes', 0) for s in samples for p in s['processes'] if p['is_parent']), default=0)
        report['sampled_child_rss_peak_bytes'] = max((sum(p.get('Rss_bytes', 0) for p in s['processes'] if not p['is_parent']) for s in samples), default=0)
        try:
            from omnisignal.knowledge.decode_success_cache import cache_stats
            from omnisignal.workbench.publication_process import statuses, enabled
            report['parent_decode_cache'] = cache_stats()
            report['publication_process_enabled'] = enabled()
            report['publication_jobs'] = statuses(root / 'store')
        except ImportError:
            pass  # Baseline V1 intentionally has no O2 diagnostics.
        report['cgroup_memory_peak_bytes'] = int(Path('/sys/fs/cgroup/memory.peak').read_text())
        report['deferrals'] = dict(events)
        if len(samples) > 1:
            report['cpu_average_one_core_percent'] = (int(samples[-1]['cpu']['usage_usec'])-int(samples[0]['cpu']['usage_usec']))/(samples[-1]['t']-samples[0]['t'])/10000
        report['passed'] = report['passed'] and not sampling_errors and bool(samples) and report['memory_events_delta'].get('oom_kill', 0) == 0
        (root/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps(report, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
