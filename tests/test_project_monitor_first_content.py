"""Monitoring must share acquisition's retained first-content/day semantics."""
from datetime import datetime
import io

from PIL import Image
import pytest

from omnisignal.workbench import acquisition, project_monitor
from omnisignal.workbench.store import Store


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES', '0')
    for name in ('OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS', 'OMNISIGNAL_WORKBENCH_COLLECTION_RESERVATIONS'):
        monkeypatch.delenv(name, raising=False)
    clock = [datetime.fromisoformat('2026-11-10T00:00:00+08:00').timestamp()]
    return Store(tmp_path / 'store', clock=lambda: clock[0], recover_publications=False), clock


def add(store, source='bpando', number=1, *, color='blue', actor='collector'):
    output = io.BytesIO()
    Image.new('RGB', (64, 64), color).save(output, 'PNG')
    urls = {'bpando': f'https://bpando.org/2026/11/10/fixture-{number}/',
            'potw': f'https://packagingoftheworld.com/2026/11/fixture-{number}.html',
            'huaban': f'https://huaban.com/pins/{number}/', 'manual': 'https://example.org/reference'}
    return store.import_asset({'title': 'synthetic metric fixture', 'source_id': source,
                               'project_id': f'{source}-fixture-{number}', 'source_url': urls[source]},
                              output.getvalue(), actor=actor, deduplicate_images=False)


def check_current(store):
    ledger = acquisition.progress(store)
    report = project_monitor.summary(store, ledger['date'])
    assert report['new_unique_images'] == ledger['new_unique_images']
    for row in report['sources']:
        assert row['new_unique_images'] == ledger['by_source'].get(row['source_id'], 0)
    assert report['new_unique_images_basis'] == ledger['basis']
    return report


@pytest.mark.parametrize('second_source', ['bpando', 'potw'])
def test_previous_day_content_is_not_new_in_another_row_or_source(context, second_source):
    store, clock = context
    add(store)
    clock[0] += 86400
    add(store, second_source, 2)
    report = check_current(store)
    assert report['new_unique_images'] == 0
    assert report['new_asset_records'] == 1
    assert sum(row['new_asset_records'] for row in report['sources']) == 1


def test_same_day_duplicate_rows_count_only_first_global_content(context):
    store, clock = context
    add(store)
    clock[0] += 10
    add(store, 'potw', 2)
    report = check_current(store)
    assert report['new_unique_images'] == 1 and report['new_asset_records'] == 2


def test_collector_provenance_is_required_for_old_cloud_sources(context):
    store, _ = context
    add(store, actor='operator')
    add(store, 'huaban', 2, color='red', actor='operator')
    report = check_current(store)
    assert report['new_unique_images'] == 1
    assert next(row for row in report['sources'] if row['source_id'] == 'bpando')['new_unique_images'] == 0
    assert next(row for row in report['sources'] if row['source_id'] == 'huaban')['new_unique_images'] == 1


def test_prior_manual_content_blocks_later_collector_newness(context):
    store, clock = context
    add(store, 'manual', actor='operator')
    clock[0] += 86400
    add(store, number=2)
    assert check_current(store)['new_unique_images'] == 0


def test_historical_day_uses_half_open_beijing_window_not_current_clock(context):
    store, clock = context
    add(store)  # exactly inclusive midnight
    clock[0] += 86400 - 1
    add(store, number=2, color='red')
    clock[0] += 1
    add(store, number=3, color='green')  # excluded next midnight
    clock[0] += 86400 * 7
    report = project_monitor.summary(store, '2026-11-10')
    assert report['new_unique_images'] == 2
    assert report['new_asset_records'] == 2
    assert check_current(store)['new_unique_images'] == 0
