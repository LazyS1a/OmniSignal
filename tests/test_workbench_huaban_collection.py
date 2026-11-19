"""Huaban provider and dispatch contracts against an offline fake browser."""
import io

import pytest
from PIL import Image

from omnisignal.workbench.browser_collection import BrowserCollectionError
from omnisignal.workbench.huaban_collection import HuabanBrowserConfig, HuabanBrowserProvider

FEED = 'https://huaban.com/'
PIN = 'https://huaban.com/pins/5887079674'
THUMB = ('https://gd-hbimg-edge.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-'
         'FFZi6G_fw240webp?auth_key=fixture')
ORIGINAL = 'https://gd-hbimg.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-FFZi6G'

DOCUMENT = (f'<html><body><main><div class="card"><a href="/pins/5887079674">'
            f'<img src="{THUMB.replace("&", "&amp;")}" alt=""/></a></div></main></body></html>')


def make(tmp_path, document=DOCUMENT, image=None, status=200, **kwargs):
    calls = {'reserve': 0, 'policy': [], 'browsers': [], 'images': []}

    def reserve():
        calls['reserve'] += 1
        return True

    def policy(url):
        calls['policy'].append(url)
        return True

    class FakeBrowser:
        def __init__(self, profile, guard, headless):
            calls['browsers'].append(self)
            self.guard, self.closed, self.scrolls, self.navigations = guard, False, 0, []

        def navigate(self, url):
            assert self.guard(url, 'document', 'GET')
            self.navigations.append(url)
            return status

        def snapshot(self):
            return {'url': FEED, 'access_status': None}

        def content(self):
            return document

        def scroll(self):
            self.scrolls += 1

        def close(self):
            self.closed = True

    payload = image if image is not None else _jpeg()
    provider = HuabanBrowserProvider(
        HuabanBrowserConfig(tmp_path / 'profile', FEED, max_scrolls=1),
        kwargs.pop('reserve', reserve), kwargs.pop('access_policy', policy),
        browser_factory=kwargs.pop('factory', FakeBrowser),
        image_fetcher=kwargs.pop('image_fetcher', lambda url: calls['images'].append(url) or payload),
        resolve_host=kwargs.pop('resolve_host', lambda host: ['93.184.216.34']),
        **kwargs)
    return provider, calls


def _jpeg(width=600, height=800):
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), 'blue').save(buffer, 'JPEG')
    return buffer.getvalue()


def fails(code, operation):
    with pytest.raises(BrowserCollectionError) as error:
        operation()
    assert error.value.code == code


def test_discover_pairs_real_anchors_with_thumbnails(tmp_path):
    provider, calls = make(tmp_path)
    result = provider.discover()
    assert result['project_urls'] == [PIN]
    assert result['pagination_state'] == 'pagination_unverified'
    assert calls['browsers'][0].navigations == [FEED]
    provider.close()


def test_detail_offers_observed_and_derived_rendition(tmp_path):
    provider, _ = make(tmp_path)
    provider.discover()
    detail = provider.detail(PIN)
    urls = [image['url'] for image in detail['snapshot']['images']]
    assert urls == [ORIGINAL, THUMB]
    assert detail['article']['project_id']
    assert detail['identity_verified'] is True
    provider.close()


def test_detail_before_discovery_cannot_invent_an_image(tmp_path):
    provider, _ = make(tmp_path)
    fails('image_not_observed', lambda: provider.detail(PIN))
    provider.close()


def test_out_of_scope_image_url_is_rejected_before_transport(tmp_path):
    provider, calls = make(tmp_path)
    provider.discover()
    fails('image_not_observed', lambda: provider.get_image('https://evil.example/x.jpg'))
    assert calls['images'] == []
    provider.close()


def test_undecodable_image_bytes_are_an_image_failure(tmp_path):
    provider, calls = make(tmp_path, image=b'not an image')
    provider.discover()
    fails('image_unavailable', lambda: provider.get_image(ORIGINAL))
    assert calls['images'] == [ORIGINAL]
    provider.close()


def test_access_barrier_stops_without_scroll_or_retry(tmp_path):
    provider, calls = make(tmp_path, status=403)
    fails('access_denied', provider.discover)
    assert calls['browsers'][0].scrolls == 0
    assert len(calls['browsers'][0].navigations) == 1
    provider.close()


def test_structural_failure_is_reported_not_retried(tmp_path):
    provider, _ = make(tmp_path, document='<html><body>no pins</body></html>')
    fails('structure_unavailable', provider.discover)
    provider.close()


def test_unknown_subresource_is_blocked_and_page_assets_are_allowed(tmp_path):
    provider, calls = make(tmp_path)
    provider.open()
    assert provider._request('https://huaban.com/_next/static/chunk.js', 'script') is True
    assert provider._request('https://tracker.example/beacon', 'image') is False
    assert provider.status()['blocked_subresources'] == 1
    provider.close()


def test_login_route_stops_the_run(tmp_path):
    provider, _ = make(tmp_path)
    provider.open()
    fails('login_required', lambda: provider._request('https://huaban.com/login/', 'document'))
    provider.close()
