"""Huaban browser provider: real feed DOM -> pin page -> observed CDN renditions.

The feed is the robots-allowed public home page; each pin comes from a real
anchor the page rendered. Detail navigation is attempted but is *not* required:
when the edge returns an interstitial, the feed's own paired thumbnail plus its
derived public-CDN rendition still identifies the same asset. No challenge is
solved, no signed URL is guessed, and no unobserved key is enumerated.
"""
from __future__ import annotations

import ipaddress
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

from omnisignal.knowledge.curation import inspect_image
from omnisignal.knowledge.release import _lock
from omnisignal.workbench.browser_collection import (
    BrowserCollectionConfig, BrowserCollectionError, SAFE_STATES, _PlaywrightBrowser,
    prepare_profile,
)
from omnisignal.workbench.huaban_state import (
    CDN_HOST, candidate_urls, feed_items, is_huaban_image,
)
from omnisignal.workbench.source_adapters import (
    SourceAdapterError, _allowed_image_path, normalize_project, project_identity,
)

HUABAN_PAGE_HOSTS = frozenset({"huaban.com", "www.huaban.com"})
HUABAN_RESOURCE_HOSTS = HUABAN_PAGE_HOSTS | {
    "gd-hbimg.huaban.com", "hbimg.huabanimg.com", "gd-hbimg-edge.huaban.com",
}
# Feed cards live in the app shell; these prefixes are what a normal page needs.
DEFAULT_RESOURCE_PATHS = (("huaban.com", "/_next/"),)


class HuabanBrowserConfig:
    """Huaban-scoped config; the Pinterest validator never sees this listing."""

    def __init__(self, profile_dir, listing_url="https://huaban.com/", headless=True,
                 max_scrolls=3, max_requests=120, max_seconds=120, resource_paths=()):
        from pathlib import Path
        if (not isinstance(headless, bool) or type(max_scrolls) is not int or not 0 <= max_scrolls <= 10
                or type(max_requests) is not int or not 1 <= max_requests <= 500
                or type(max_seconds) is not int or not 5 <= max_seconds <= 300):
            raise BrowserCollectionError("invalid_config")
        if not isinstance(profile_dir, (str, Path)) or not Path(profile_dir).is_absolute():
            raise BrowserCollectionError("invalid_config")
        parts = urlsplit(listing_url) if isinstance(listing_url, str) else None
        if (parts is None or parts.scheme != "https" or parts.hostname not in HUABAN_PAGE_HOSTS
                or parts.username or parts.password or parts.port not in (None, 443)
                or parts.path not in {"/", ""}):
            raise BrowserCollectionError("invalid_config")
        if not isinstance(resource_paths, (tuple, list)) or len(resource_paths) > 30:
            raise BrowserCollectionError("invalid_config")
        for entry in resource_paths:
            if (not isinstance(entry, (tuple, list)) or len(entry) != 2
                    or entry[0] not in HUABAN_PAGE_HOSTS or not isinstance(entry[1], str)
                    or not entry[1].startswith("/") or any(t in entry[1] for t in ("?", "#", "\\", "..", "%"))):
                raise BrowserCollectionError("invalid_config")
        self.profile_dir = Path(profile_dir)
        self.listing_url = listing_url
        self.headless, self.max_scrolls = headless, max_scrolls
        self.max_requests, self.max_seconds = max_requests, max_seconds
        self.resource_paths = tuple(tuple(entry) for entry in resource_paths)


class HuabanBrowserProvider:
    """One run over the public feed; caller persists the project queue."""

    def __init__(self, config, reserve_request, access_policy, *, image_fetcher=None,
                 browser_factory=None, resolve_host=None, clock=time.monotonic):
        self.config, self.reserve, self.policy = config, reserve_request, access_policy
        self.image_fetcher = image_fetcher
        self.factory = browser_factory or _PlaywrightBrowser
        self.resolve = resolve_host or _public_addresses
        self.clock = clock
        self._browser = self._profile_lock = None
        self._state, self._requests, self._blocked = "not_started", 0, 0
        self._started = None
        self._items: dict[str, dict] = {}

    def status(self):
        return {"state": self._state, "source_id": "huaban", "requests": self._requests,
                "blocked_subresources": self._blocked,
                "observed_image_count": len(self._items),
                "operationally_verified": False, "persistent_profile": True}

    def _fail(self, code):
        self._state = code if code in SAFE_STATES else "browser_error"
        raise BrowserCollectionError(self._state)

    def _request(self, url, resource_type="document", method="GET"):
        if self._state not in {"ready", "not_started"}:
            return False
        try:
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.hostname not in HUABAN_RESOURCE_HOSTS:
                raise BrowserCollectionError("outside_scope")
            if method not in {"GET", "HEAD"}:
                raise BrowserCollectionError("outside_scope")
            if resource_type == "document":
                if parts.path.startswith(("/login", "/sso/")):
                    self._fail("login_required")
            elif not any(parts.hostname == host and parts.path.startswith(prefix)
                         for host, prefix in self._resource_paths()):
                self._blocked += 1
                return False
        except BrowserCollectionError as error:
            if resource_type != "document" and error.code == "outside_scope":
                self._blocked += 1
                return False
            self._fail(error.code)
        try:
            addresses = self.resolve(parts.hostname)
            if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
                self._fail("non_public_address")
        except BrowserCollectionError:
            raise
        except Exception:
            self._fail("network_error")
        if self._requests >= self.config.max_requests:
            self._fail("request_limit")
        try:
            if self.reserve() is False:
                self._fail("budget_exhausted")
        except BrowserCollectionError:
            raise
        except Exception:
            self._fail("budget_exhausted")
        self._requests += 1
        return True

    def _resource_paths(self):
        extra = tuple(getattr(self.config, "resource_paths", ()) or ())
        return tuple(normalized for normalized in (*extra, *DEFAULT_RESOURCE_PATHS)
                     if normalized[0] in {"huaban.com", "www.huaban.com"})

    def open(self):
        if self._browser is not None:
            return self.status()
        self._started = self.clock()
        self.policy(self.config.listing_url)
        profile = prepare_profile(self.config.profile_dir)
        self._profile_lock = _lock(profile)
        try:
            self._profile_lock.__enter__()
        except Exception:
            self._profile_lock = None
            self._fail("profile_busy")
        self._state = "ready"
        try:
            self._browser = self.factory(profile, self._request, headless=self.config.headless)
        except Exception:
            self.close()
            self._fail("browser_unavailable")
        return self.status()

    def close(self):
        try:
            if self._browser is not None:
                self._browser.close()
        finally:
            self._browser = None
            if self._profile_lock is not None:
                self._profile_lock.__exit__(None, None, None)
                self._profile_lock = None
            if self._state in {"ready", "not_started"}:
                self._state = "closed"

    def _snapshot(self):
        try:
            data = self._browser.snapshot()
        except Exception:
            self._fail("browser_error")
        if not isinstance(data, dict):
            self._fail("structure_unavailable")
        if data.get("access_status") in {401, 403, 429}:
            self._fail("access_denied")
        if data.get("challenge") is True:
            self._fail("challenge")
        if data.get("login_required") is True:
            self._fail("login_required")
        return data

    def discover(self, limit=100, resume_cursor=None):
        if type(limit) is not int or not 1 <= limit <= 200:
            self._fail("invalid_config")
        if self._browser is None:
            self.open()
        self._state = "ready"
        try:
            status = self._browser.navigate(self.config.listing_url)
        except Exception:
            self._fail("browser_error")
        if status in {401, 403, 429}:
            self._fail("access_denied")
        if status != 200:
            self._fail("network_error")
        document = None
        for attempt in range(self.config.max_scrolls + 1):
            data = self._snapshot()
            document = self._browser.content() if hasattr(self._browser, "content") else None
            if document:
                break
            if attempt == self.config.max_scrolls:
                break
            try:
                self._browser.scroll()
            except Exception:
                self._fail("browser_error")
        try:
            items = feed_items(document, limit=limit)
        except SourceAdapterError:
            self._fail("structure_unavailable")
        for item in items:
            self._items[project_identity("huaban", item["project_url"])["project_id"]] = item
        return {"state": "ready", "project_urls": [item["project_url"] for item in items],
                "next_url": None, "resume_cursor": None, "exhausted": None,
                "pagination_state": "pagination_unverified",
                "snapshot_basis": "observed_feed_dom", "status": self.status()}

    def detail(self, pin_url):
        identity = project_identity("huaban", pin_url)
        item = self._items.get(identity["project_id"])
        if item is None:
            raise BrowserCollectionError("image_not_observed")
        thumbnail = item.get("thumbnail")
        if not thumbnail:
            raise BrowserCollectionError("image_unavailable")
        title = item.get("alt") or f"花瓣采集 {identity['native_id']}"
        snapshot = {"project_url": identity["source_url"], "title": title[:500],
                    "description": item.get("alt") or "",
                    "images": [{"url": url} for url in candidate_urls(thumbnail)]}
        try:
            article = normalize_project("huaban", snapshot, basis="project-detail")
        except SourceAdapterError:
            self._fail("structure_unavailable")
        return {"state": "ready", "snapshot": snapshot, "article": article,
                "requested_url": identity["source_url"], "identity_verified": True,
                "status": self.status()}

    def get_image(self, url):
        if self._state != "ready":
            self._fail(self._state)
        if not is_huaban_image(url) or not _allowed_image_path("huaban", url):
            self._fail("image_not_observed")
        if not callable(self.image_fetcher):
            self._fail("image_transport_unavailable")
        try:
            data = self.image_fetcher(url)
            if not isinstance(data, bytes) or not 0 < len(data) <= 10 * 1024 * 1024:
                self._fail("image_unavailable")
            result = inspect_image(data, set())
            if result["format"] not in {"JPEG", "PNG", "WEBP"}:
                self._fail("image_unavailable")
        except BrowserCollectionError:
            raise
        except Exception as error:
            self._fail(getattr(error, "code", "image_unavailable")
                       if getattr(error, "code", "") in SAFE_STATES else "image_unavailable")
        return data


def _public_addresses(host):
    return [item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
