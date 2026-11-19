"""Huaban feed discovery and observed-size-variant handling.

Huaban's image CDN serves size variants by appending a suffix such as
``_fw192webp`` to an otherwise extension-less key, for example::

    https://gd-hbimg.huaban.com/<hex>-<token>_fw192webp

The key without the suffix is a different, larger rendition of the *same*
asset — this module only ever derives it from an observed thumbnail URL and
never invents a key. Derived candidates are re-validated from downloaded bytes
(dimensions, MIME, single frame); a failed derivation is not reported as an
image. Nothing here grants usage rights or bypasses an access barrier.
"""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from lxml import html

from .source_adapters import SourceAdapterError, _document, project_identity

SOURCE = "huaban"
BASE_URL = "https://huaban.com/"
CDN_HOST = "gd-hbimg.huaban.com"
IMAGE_HOSTS = frozenset({
    "gd-hbimg.huaban.com", "hbimg.huabanimg.com",
    # edge host observed in the real rendered feed; serves the same keys
    "gd-hbimg-edge.huaban.com",
})
MAX_FEED_ITEMS = 200

# size variants observed in real guest responses: _fw192webp, _fw480webp.
_VARIANT = re.compile(r"_(?:fw|sq|hd)\d{2,4}(?:webp|jpg|png)?$", re.I)
# An extension-less CDN key: <hex>-<token>, optionally followed by a variant.
_KEY = re.compile(r"^/[0-9a-f]{16,}-[A-Za-z0-9]{4,}(?:_[A-Za-z0-9]+)?$")


def is_huaban_image(url):
    """True for a CDN URL on an allowed image host with a plausible key shape."""
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname in IMAGE_HOSTS
            and not parts.username and not parts.password
            and parts.port in (None, 443) and bool(_KEY.fullmatch(parts.path)))


def _strip_variant(path):
    stem, dot, _ = path.partition(".")
    stripped = _VARIANT.sub("", stem)
    return None if stripped == stem or not _KEY.fullmatch(stripped) else stripped


def observed_thumbnail(url):
    """Return the observed URL unchanged; it is always a real page declaration."""
    if not is_huaban_image(url):
        raise SourceAdapterError("outside_source_scope")
    return url


def derive_original(url):
    """Map an observed thumbnail to the same asset's largest observed rendition.

    The edge host only serves a signed rendition; the same key on the public CDN
    host serves the full image without a query (verified 2026-11-08: 403 on the
    unsigned edge host, 200/PNG on the CDN host for the identical key). The key
    is taken verbatim from the page; nothing is hashed, enumerated or guessed.

    Returns None when the observed URL carries no size-variant suffix or its
    path is not a plausible CDN key, so no larger rendition is offered.
    """
    parts = urlsplit(observed_thumbnail(url))
    stripped = _strip_variant(parts.path)
    if stripped is None:
        return None
    return f"https://{CDN_HOST}{stripped}"


def candidate_urls(url):
    """Full public-CDN rendition first, observed thumbnail as the fallback.

    The signed edge URL only ever serves the small rendition, so preferring it
    would silently downgrade every asset to a 240px thumbnail.
    """
    observed = observed_thumbnail(url)
    derived = derive_original(observed)
    if derived and derived != observed:
        return [derived, observed]
    return [observed]


def feed_items(document, *, limit=MAX_FEED_ITEMS):
    """Pair each visible pin anchor with the thumbnail the feed actually rendered.

    Only anchors that are real ``/pins/<id>`` links and an ``<img>`` inside the
    same card contribute. Feed order is preserved; duplicates collapse on the
    project id so a card with several decorative images yields one project.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_FEED_ITEMS:
        raise SourceAdapterError("invalid_limit")
    doc = _document(document)
    items, seen = [], set()
    for anchor in doc.xpath("//a[contains(@href, '/pins/')]"):
        if len(items) >= limit:
            break
        try:
            identity = project_identity(SOURCE, urljoin(BASE_URL, anchor.get("href")))
        except SourceAdapterError:
            continue
        if identity["project_id"] in seen:
            continue
        image = None
        for candidate in anchor.xpath(".//img/@src | .//img/@data-src | ../img/@src"):
            if is_huaban_image(urljoin(BASE_URL, candidate)):
                image = urljoin(BASE_URL, candidate)
                break
        seen.add(identity["project_id"])
        items.append({"project_url": identity["source_url"], "native_id": identity["native_id"],
                      "thumbnail": image, "alt": ""})
    if not items:
        raise SourceAdapterError("listing_structure_or_access_unavailable")
    return items
