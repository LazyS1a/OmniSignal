"""browser_config must build the source's own config type, not Pinterest's."""
import json

import pytest

from omnisignal.workbench.browser_jobs import browser_config
from omnisignal.workbench.browser_collection import BrowserCollectionConfig
from omnisignal.workbench.huaban_collection import HuabanBrowserConfig


@pytest.fixture
def configured(tmp_path, monkeypatch):
    path = tmp_path / 'browser.json'
    path.write_text(json.dumps({'version': 1, 'sources': {
        'huaban': {'profile_dir': str(tmp_path / 'huaban'), 'listing_url': 'https://huaban.com/',
                   'resource_paths': [['huaban.com', '/_next/']]},
        'pinterest': {'profile_dir': str(tmp_path / 'pinterest'),
                      'listing_url': 'https://www.pinterest.com/'},
    }}), encoding='utf-8')
    monkeypatch.setenv('OMNISIGNAL_WORKBENCH_BROWSER_CONFIG', str(path))
    return path


def test_huaban_config_builds_huaban_scoped_config(configured, tmp_path):
    config = browser_config('huaban')
    assert isinstance(config, HuabanBrowserConfig)
    assert not isinstance(config, BrowserCollectionConfig)
    assert config.listing_url == 'https://huaban.com/'
    assert config.profile_dir == tmp_path / 'huaban'
    assert config.resource_paths == (('huaban.com', '/_next/'),)


def test_pinterest_still_builds_pinterest_config(configured):
    config = browser_config('pinterest')
    assert isinstance(config, BrowserCollectionConfig)


def test_huaban_listing_outside_its_hosts_is_rejected(configured):
    data = json.loads(configured.read_text(encoding='utf-8'))
    data['sources']['huaban']['listing_url'] = 'https://www.pinterest.com/'
    configured.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(ValueError, match='browser_config_invalid'):
        browser_config('huaban')


def test_unconfigured_source_is_none(configured):
    assert browser_config('zcool') is None
