"""Huaban feed discovery and rendition contracts; real captured fixture, no network."""
import json
from pathlib import Path

import pytest

from omnisignal.workbench.huaban_state import (
    candidate_urls, derive_original, feed_items, is_huaban_image, observed_thumbnail,
)
from omnisignal.workbench.source_adapters import (
    SourceAdapterError, _allowed_image_path, normalize_project, project_identity,
)

FIXTURE = Path(__file__).parent / 'fixtures' / 'huaban_feed_sanitized.html'
PIN = 'https://huaban.com/pins/5887079674'


def feed_document():
    return FIXTURE.read_text(encoding='utf-8')


def test_real_captured_feed_yields_pins_with_paired_thumbnails():
    items = feed_items(feed_document(), limit=40)
    assert len(items) >= 10
    assert items[0]['project_url'].startswith('https://huaban.com/pins/')
    assert all(item['thumbnail'] for item in items)
    assert all(is_huaban_image(item['thumbnail']) for item in items)
    # order follows the page and ids are stable
    ids = [item['native_id'] for item in items]
    assert len(ids) == len(set(ids))
    assert ids[0] == '5887079674'


def test_limit_is_bounded_and_invalid_values_fail():
    with pytest.raises(SourceAdapterError, match='invalid_limit'):
        feed_items(feed_document(), limit=0)
    with pytest.raises(SourceAdapterError, match='invalid_limit'):
        feed_items(feed_document(), limit=True)


def test_feed_without_anchors_is_a_structural_failure():
    with pytest.raises(SourceAdapterError, match='listing_structure_or_access_unavailable'):
        feed_items('<html><body><a href="/about">x</a></body></html>')


def test_observed_thumbnail_is_the_page_declaration_not_a_rewrite():
    item = feed_items(feed_document())[0]
    assert observed_thumbnail(item['thumbnail']) == item['thumbnail']


def test_derived_rendition_uses_public_cdn_key_verbatim():
    signed = ('https://gd-hbimg-edge.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-'
              'FFZi6G_fw240webp?auth_key=fixture')
    derived = derive_original(signed)
    assert derived == 'https://gd-hbimg.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-FFZi6G'
    assert is_huaban_image(derived) and _allowed_image_path('huaban', derived)
    assert candidate_urls(signed) == [derived, signed]


def test_unsuffixed_url_offers_no_invented_larger_rendition():
    url = 'https://gd-hbimg.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-FFZi6G'
    assert derive_original(url) is None
    assert candidate_urls(url) == [url]


def test_full_rendition_is_preferred_over_the_signed_thumbnail():
    """The signed edge URL only serves 240px; ordering it first downgrades every asset."""
    signed = ('https://gd-hbimg-edge.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-'
              'FFZi6G_fw240webp?auth_key=fixture')
    first = candidate_urls(signed)[0]
    assert first.startswith('https://gd-hbimg.huaban.com/')
    assert '_fw240webp' not in first and 'auth_key' not in first


@pytest.mark.parametrize('url', [
    'http://gd-hbimg.huaban.com/abc-123',
    'https://evil.example/b45efb347eb3344cef90024e6959321a77a472e14bfc96-FFZi6G',
    'https://user:pw@gd-hbimg.huaban.com/b45efb347eb3344cef90024e6959321a77a472e14bfc96-FFZi6G',
    'https://gd-hbimg.huaban.com/../../etc/passwd',
    'https://gd-hbimg.huaban.com/short-key',
])
def test_untrusted_image_urls_are_rejected(url):
    assert is_huaban_image(url) is False
    with pytest.raises(SourceAdapterError):
        observed_thumbnail(url)


def test_huaban_images_normalize_despite_extensionless_cdn_key():
    item = feed_items(feed_document())[0]
    derived = derive_original(item['thumbnail'])
    article = normalize_project('huaban', {
        'project_url': item['project_url'], 'title': '花瓣采集',
        'images': [{'url': derived, 'width': 1200, 'height': 4800}]}, basis='project-detail')
    assert article['candidates'][0]['url'] == derived
    assert article['candidates'][0]['declared_width'] == 1200
    assert set(article['usage_permissions'].values()) == {'unknown'}
    assert article['project_id'] == project_identity('huaban', item['project_url'])['project_id']


def test_extension_still_required_for_other_sources():
    assert _allowed_image_path('pinterest', 'https://i.pinimg.com/originals/a.jpg') is True
    assert _allowed_image_path('pinterest', 'https://i.pinimg.com/originals/akey') is False
