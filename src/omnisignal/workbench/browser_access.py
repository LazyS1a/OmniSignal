"""Robots-aware browser pacing without imposing the HTTP default on static assets.

The fetcher remains the access and robots authority, including its budgeted
robots request. This policy never reserves a request itself: the browser guard
reserves the actual browser request after this callable returns. ``fetcher.last``
is shared with HTTP/image requests, so the transports do not have separate rate
clocks. A known RobotFileParser is required to lower a static host's default;
missing/unparsed robots metadata retains the conservative document interval.
"""
from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import math
from numbers import Real
import re
import threading
import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from omnisignal.knowledge.design_collection import FetchError, USER_AGENT


_MAX_INTERVAL = 300.0
_HTTP_DEFAULT_INTERVAL = 10.0
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")


def _number(value):
    if not isinstance(value, Real) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


class BrowserAccessPolicy:
    """Check access first, then apply interruptible, shared per-host pacing.

    ``page_hosts`` keep a default of at least ten seconds. Other allowed hosts
    use ``static_interval`` only when their parsed robots rules are available.
    Explicit Crawl-Delay and Request-rate always increase, never decrease, the
    interval. PublicFetcher.delays already contains a ten-second default, so it
    alone is not evidence of an explicit ten-second robots declaration.
    """

    def __init__(self, fetcher, *, page_hosts, stop_event=None,
                 clock=time.monotonic, static_interval=0.25,
                 document_interval=10.0):
        try:
            if isinstance(page_hosts, (str, bytes)):
                raise ValueError()
            hosts = frozenset(page_hosts)
            if (not hosts or any(not isinstance(host, str) or len(host) > 253
                                 or not _HOST.fullmatch(host) for host in hosts)
                    or not callable(getattr(fetcher, "check_access", None))
                    or not isinstance(getattr(fetcher, "last", None), MutableMapping)
                    or not callable(clock)
                    or not _number(static_interval) or not 0.25 <= static_interval <= _MAX_INTERVAL
                    or not _number(document_interval) or not 10 <= document_interval <= _MAX_INTERVAL):
                raise ValueError()
            event = stop_event if stop_event is not None else getattr(fetcher, "stop_event", None)
            if event is None:
                event = threading.Event()
            if not callable(getattr(event, "wait", None)) or not callable(getattr(event, "is_set", None)):
                raise ValueError()
        except (TypeError, ValueError, OverflowError):
            raise ValueError("invalid_browser_access_policy") from None
        self.fetcher = fetcher
        self.page_hosts = hosts
        self.stop_event = event
        self.clock = clock
        self.static_interval = float(static_interval)
        self.document_interval = float(document_interval)

    @staticmethod
    def _declared_interval(value):
        if not _number(value) or value < 0:
            raise FetchError("policy_denied")
        if value > _MAX_INTERVAL:
            raise FetchError("crawl_delay_exceeds_budget")
        return float(value)

    def _interval(self, host):
        robots = getattr(self.fetcher, "robots", None)
        parser = robots.get(host) if isinstance(robots, Mapping) else None
        delays = getattr(self.fetcher, "delays", None)
        cached = delays.get(host, _HTTP_DEFAULT_INTERVAL) if isinstance(delays, Mapping) else _HTTP_DEFAULT_INTERVAL
        cached = self._declared_interval(cached)
        if not isinstance(parser, RobotFileParser) or not parser.mtime():
            # An opaque access checker may approve a URL, but its missing robots
            # metadata cannot establish that a short static interval is valid.
            return max(self.document_interval, cached)
        base = self.document_interval if host in self.page_hosts else self.static_interval
        # Keep any stricter cached pacing. The ordinary ten-second HTTP default
        # is the only cached value that may be reduced for a parsed static host.
        if cached != _HTTP_DEFAULT_INTERVAL:
            base = max(base, cached)
        try:
            delay = parser.crawl_delay(USER_AGENT)
            rate = parser.request_rate(USER_AGENT)
            if delay is not None:
                base = max(base, self._declared_interval(delay))
            if rate is not None:
                if (not _number(rate.requests) or not _number(rate.seconds)
                        or rate.requests <= 0 or rate.seconds <= 0):
                    raise FetchError("policy_denied")
                base = max(base, self._declared_interval(rate.seconds / rate.requests))
        except FetchError:
            raise
        except Exception:
            raise FetchError("policy_denied") from None
        return base

    def _now(self):
        now = self.clock()
        if not _number(now):
            raise FetchError("policy_denied")
        return float(now)

    def __call__(self, url):
        # Do not bypass the fetcher's host/robots checks or its budgeted robots
        # read, even when a host has already been paced by another transport.
        if self.fetcher.check_access(url) is not True:
            raise FetchError("policy_denied")
        try:
            parts = urlsplit(url)
            if (parts.scheme != "https" or not parts.hostname or parts.username
                    or parts.password or parts.port not in (None, 443)):
                raise ValueError()
            host = parts.hostname
        except (TypeError, ValueError):
            raise FetchError("outside_host_scope") from None
        if self.stop_event.is_set():
            raise FetchError("worker_stopped")
        interval = self._interval(host)
        now = self._now()
        previous = self.fetcher.last.get(host)
        if previous is not None and not _number(previous):
            raise FetchError("policy_denied")
        wait = max(0.0, interval - (now - previous)) if previous is not None else 0.0
        if wait > _MAX_INTERVAL:
            raise FetchError("policy_denied")
        if wait and self.stop_event.wait(wait):
            raise FetchError("worker_stopped")
        if self.stop_event.is_set():
            raise FetchError("worker_stopped")
        self.fetcher.last[host] = self._now()
        return True
