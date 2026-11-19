"""Acceptance CLI isolation and truthful blocked-state tests, without a browser/network."""
import argparse
import importlib.util
import io
import json
from pathlib import Path

from PIL import Image
import pytest

from omnisignal.knowledge.design_collection import FetchError
from omnisignal.workbench.source_adapters import normalize_project
from omnisignal.workbench.store import Store

SPEC = importlib.util.spec_from_file_location('pinterest_acceptance_under_test', Path(__file__).parents[1] / 'scripts/pinterest_browser_acceptance.py')
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)
PIN = 'https://www.pinterest.com/pin/123456789/'


def arguments(tmp_path):
    return argparse.Namespace(mode='live', output_dir=tmp_path / 'reports', profile_dir=tmp_path / 'profile',
        listing_url='https://www.pinterest.com/', pin_url=[PIN], max_requests=10, max_seconds=30,
        html_fixture=None, image_fixture=None)


@pytest.mark.parametrize('limit', [0, -1, 501, True, '10', None])
def test_budget_rejects_invalid_limits(limit):
    with pytest.raises(ValueError, match='invalid_config'):
        CLI.RequestBudget(limit)


def test_budget_is_monotonic_and_does_not_refund():
    budget = CLI.RequestBudget(2)
    assert budget.reserve() and budget.reserve()
    assert not budget.reserve() and budget.used == 2


def test_root_requires_empty_or_owned_directory(tmp_path):
    root = CLI.output_root(tmp_path / 'reports')
    assert CLI.output_root(root) == root
    arbitrary = tmp_path / 'arbitrary'
    arbitrary.mkdir()
    (arbitrary / 'existing.txt').write_text('keep', encoding='utf-8')
    with pytest.raises(ValueError, match='invalid_config'):
        CLI.output_root(arbitrary)
    assert (arbitrary / 'existing.txt').read_text(encoding='utf-8') == 'keep'


@pytest.mark.parametrize('name', ['workbench-data', 'Workbench-Data'])
def test_production_like_directory_is_never_touched(tmp_path, name):
    directory = tmp_path / name / 'diagnostic'
    with pytest.raises(ValueError, match='invalid_config'):
        CLI.output_root(directory)
    assert not directory.exists()


def test_relative_output_path_is_rejected():
    with pytest.raises(ValueError, match='invalid_config'):
        CLI.output_root(Path('relative-report'))


def test_robots_block_produces_receipt_without_browser_store_or_operational_acceptance(tmp_path, monkeypatch):
    class DeniedFetcher:
        def __init__(self, hosts, reserve):
            self.reserve = reserve
        def before_browser_request(self, url):
            self.reserve()
            raise FetchError('robots_denied')
        def get(self, *args, **kwargs):
            raise AssertionError('image transport must not run')
    monkeypatch.setattr(CLI, 'BudgetedFetcher', DeniedFetcher)
    args = arguments(tmp_path)
    report = CLI.execute(args)
    assert report['status'] == 'blocked' and report['reason_code'] == 'robots_denied'
    assert report['request_reservations'] == 1
    assert not report['actual_browser_started'] and not report['live_source_accepted']
    assert not report['automatic_plans_enabled'] and not report['production_store_writes']
    assert report['items'] == []
    assert not args.profile_dir.exists() and not (args.output_dir / 'isolated-store').exists()
    receipt = args.output_dir / 'live-receipt.json'
    original = receipt.read_bytes()
    assert json.loads(original)['status'] == 'blocked'
    with pytest.raises(ValueError, match='invalid_config'):
        CLI.execute(args)
    assert receipt.read_bytes() == original


def test_import_decodes_real_dimensions_and_preserves_pending_unknown_permissions(tmp_path):
    store = Store(tmp_path / 'isolated')
    stream = io.BytesIO()
    Image.new('RGB', (600, 800), 'green').save(stream, 'JPEG')
    article = normalize_project('pinterest', {'project_url': PIN, 'title': 'Public poster',
        'images': [{'url': 'https://i.pinimg.com/originals/observed.jpg', 'width': 1080, 'height': 1350}]})
    article.update(identity_basis='pin-resource', canonical_status='seo_pin_differs')
    result = CLI._import(store, {'article': article}, stream.getvalue())
    assert result['created'] and not result['replay_created']
    assert (result['width'], result['height']) == (600, 800)
    assert result['status'] == 'pending' and set(result['permissions'].values()) == {'unknown'}
    assert result['identity_basis'] == 'pin-resource'
    assert store.list_assets(status='all')['total'] == 1


def test_main_sanitizes_invalid_input_without_echoing_it(tmp_path, capsys):
    result = CLI.main(['--mode', 'live', '--profile-dir', str(tmp_path / 'profile'),
        '--output-dir', str(tmp_path / 'reports'), '--pin-url', 'https://private-host.example/pin/123/'])
    assert result == 2
    output = capsys.readouterr().out
    assert 'private-host' not in output
    assert json.loads(output)['reason_code'] == 'invalid_config'
