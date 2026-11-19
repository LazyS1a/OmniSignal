"""Bounded extraction of a requested Pin's first-party SSR resource.

Pinterest SEO canonical metadata can name a different repin. This parser never
merges those identities: the request-key id AND PinResource.data.id must match
our requested Pin. Recommendation feeds and arbitrary nested objects are never
searched. URLs are consumed as declared; no /originals/ URL is constructed.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from lxml import html

from .source_adapters import MAX_HTML_BYTES, SourceAdapterError, normalize_project, project_identity

MAX_STATE_BYTES = 2 * 1024 * 1024
MAX_RESOURCES = 200
MAX_VARIANTS = 30
SCRIPT_ID = "__PWS_INITIAL_PROPS__"


def _error(code="pin_resource_state_invalid"):
    raise SourceAdapterError(code)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _error()
        result[key] = value
    return result


def _json(value):
    try:
        return json.loads(value, object_pairs_hook=_unique_pairs)
    except (ValueError, TypeError, RecursionError):
        _error()


def _request_id(key):
    if not isinstance(key, str) or len(key) > 8192:
        _error()
    pairs = _json(key)
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= 64:
        _error()
    params = {}
    for pair in pairs:
        if (not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
                or not pair[0] or len(pair[0]) > 100 or pair[0] in params
                or isinstance(pair[1], (dict, list))):
            _error()
        params[pair[0]] = pair[1]
    value = params.get("id")
    return str(value) if type(value) in (str, int) else None


def _images(pin):
    variants = pin.get("images")
    if not isinstance(variants, dict) or not 1 <= len(variants) <= MAX_VARIANTS:
        _error("pin_resource_images_missing")
    result = []
    for item in variants.values():
        if not isinstance(item, dict):
            continue
        url, width, height = item.get("url"), item.get("width"), item.get("height")
        if (not isinstance(url, str) or len(url) > 4096 or "\\" in url
                or any(ord(c) < 32 for c in url)
                or type(width) is not int or type(height) is not int
                or not 1 <= width <= 100000 or not 1 <= height <= 100000):
            continue
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname != "i.pinimg.com" or parsed.username
                    or parsed.password or parsed.port not in (None, 443) or parsed.fragment
                    or not re.search(r"\.(?:jpe?g|png|webp)$", parsed.path, re.I)):
                continue
        except ValueError:
            continue
        alt = pin.get("alt_text") if isinstance(pin.get("alt_text"), str) else pin.get("title")
        result.append({"url": url, "width": width, "height": height,
                       "alt": alt[:1000] if isinstance(alt, str) else ""})
    if not result:
        _error("pin_resource_images_missing")
    return result


def _image_identity(images):
    # Compare only observed path names; this does not synthesize a new URL and
    # is not a content hash. Decoded bytes remain the eventual quality authority.
    return {urlsplit(image["url"]).path.rsplit("/", 1)[-1] for image in images}


def _consistent(first, other):
    if not isinstance(other, dict) or other.get("type") != "pin" or str(other.get("id")) != str(first.get("id")):
        _error("pin_resource_identity_conflict")
    left, right = first.get("image_signature"), other.get("image_signature")
    if left and right and left != right:
        _error("pin_resource_identity_conflict")
    if not (_image_identity(_images(first)) & _image_identity(_images(other))):
        _error("pin_resource_identity_conflict")


def extract_pin_resource(document, project_url):
    """Return a narrow, request-bound snapshot, or None for a missing resource.

    Evidence basis is ``pin-resource`` (a page declaration), not proof of original
    authorship, best possible resolution, or usage permission. Foreign SEO Pins
    are retained as metadata; they never replace the requested source URL/id.
    """
    identity = project_identity("pinterest", project_url)
    native_id = identity["native_id"]
    if not isinstance(document, (str, bytes)):
        _error()
    if len(document.encode("utf-8") if isinstance(document, str) else document) > MAX_HTML_BYTES:
        _error("document_too_large")
    try:
        root = html.fromstring(document)
    except (ValueError, TypeError, html.etree.ParserError):
        _error()
    scripts = root.xpath('//script[@id=$id]', id=SCRIPT_ID)
    if not scripts:
        return None
    if len(scripts) != 1 or scripts[0].get("type") != "application/json":
        _error()
    text = scripts[0].text or ""
    if len(text.encode("utf-8")) > MAX_STATE_BYTES:
        _error("document_too_large")
    state = _json(text)
    if not isinstance(state, dict):
        _error()
    redux = state.get("initialReduxState")
    if redux is None:
        return None
    if not isinstance(redux, dict):
        _error()
    resources = redux.get("resources", {})
    if not isinstance(resources, dict):
        _error()
    pins = resources.get("PinResource")
    if pins is None:
        return None
    if not isinstance(pins, dict) or len(pins) > MAX_RESOURCES:
        _error()
    matched = []
    for key, wrapper in pins.items():
        data = wrapper.get("data") if isinstance(wrapper, dict) else None
        try:
            request_id = _request_id(key)
        except SourceAdapterError:
            if isinstance(data, dict) and str(data.get("id")) == native_id:
                raise
            continue
        if request_id != native_id:
            if isinstance(data, dict) and str(data.get("id")) == native_id:
                _error("pin_resource_identity_conflict")
            continue
        if not isinstance(data, dict) or data.get("type") != "pin" or str(data.get("id")) != native_id:
            _error("pin_resource_identity_conflict")
        matched.append(data)
    if not matched:
        return None
    pin = matched[0]
    for other in matched[1:]:
        _consistent(pin, other)
    index = redux.get("pins", {})
    if not isinstance(index, dict):
        _error()
    if native_id in index:
        _consistent(pin, index[native_id])
    images = _images(pin)
    selected = max(images, key=lambda item: (item["width"] * item["height"], item["width"], item["height"]))
    title = next((pin[key][:500] for key in ("title", "grid_title")
                  if isinstance(pin.get(key), str) and pin[key].strip()), f"Pinterest Pin {native_id}")
    description = pin.get("description")
    snapshot = {"project_url": identity["source_url"], "native_id": native_id,
                "resource_query_pin_id": native_id, "resource_data_pin_id": native_id,
                "identity_basis": "pin-resource", "title": title,
                "description": description[:20000] if isinstance(description, str) else "", "images": [selected]}
    # Enforce the same URL/image contract as every other source boundary.
    normalize_project("pinterest", snapshot, basis="project-detail")
    snapshot["canonical_urls"] = root.xpath('//meta[@property="og:url"]/@content|//link[@rel="canonical"]/@href')[:4]
    return snapshot
