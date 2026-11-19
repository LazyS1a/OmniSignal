"""Offline browser pacing contracts: fake clocks/robots, no profile or network."""
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import pytest

from omnisignal.knowledge.design_collection import FetchError, USER_AGENT
from omnisignal.workbench.browser_access import BrowserAccessPolicy


PAGE = "https://www.pinterest.com/search/pins/?q=design"
STATIC = "https://s.pinimg.com/webapp/observed.js"
IMAGE = "https://i.pinimg.com/736x/observed.jpg"
PAGE_HOSTS = {"www.pinterest.com", "pinterest.com"}


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class Event:
    def __init__(self, clock):
        self.clock, self.waits = clock, []
        self.stopped = self.interrupt = False

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.waits.append(seconds)
        if self.interrupt:
            self.stopped = True
            return True
        self.clock.value += seconds
        return False


def robots(text="User-agent: *\nAllow: /\n"):
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    return parser


class FakeFetcher:
    def __init__(self, clock, *, rules="User-agent: *\nAllow: /\n", cached=True):
        self.clock, self.rules = clock, rules
        self.hosts = PAGE_HOSTS | {"s.pinimg.com", "i.pinimg.com"}
        self.robots = {host: robots(rules) for host in self.hosts} if cached else {}
        self.delays = {host: 10 for host in self.robots}
        self.last, self.calls = {}, []
        self.robots_budget = self.reserve_calls = 0
        self.failure = None

    def check_access(self, url):
        self.calls.append(url)
        if self.failure:
            raise FetchError(self.failure)
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in self.hosts:
            raise FetchError("outside_host_scope")
        host = parts.hostname
        if host not in self.robots:
            # Match PublicFetcher: its first robots request is budgeted and
            # updates the same host timestamp, not a separate browser clock.
            self.robots_budget += 1
            self.last[host] = self.clock()
            self.robots[host] = robots(self.rules)
            self.delays[host] = 10
        if not self.robots[host].can_fetch(USER_AGENT, url):
            raise FetchError("robots_denied")
        return True

    def reserve_request(self):
        self.reserve_calls += 1
        return True


def policy(fetcher, clock, event=None, **changes):
    return BrowserAccessPolicy(fetcher, page_hosts=PAGE_HOSTS, clock=clock,
                               stop_event=event or Event(clock), **changes)


def assert_code(code, callback):
    with pytest.raises(FetchError) as caught:
        callback()
    assert caught.value.code == code


def test_document_hosts_keep_ten_second_default_and_shared_last():
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    access = policy(fetcher, clock, event)
    assert access(PAGE) is True
    clock.value += 2
    assert access(PAGE) is True
    assert event.waits == [8]
    assert fetcher.last["www.pinterest.com"] == 110
    # HTTP/image-side activity is visible to this same policy instance.
    fetcher.last["www.pinterest.com"] = 115
    clock.value = 116
    access(PAGE)
    assert event.waits == [8, 9]


@pytest.mark.parametrize("url", [STATIC, IMAGE])
def test_parsed_static_hosts_use_quarter_second_not_http_default(url):
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    access = policy(fetcher, clock, event)
    access(url)
    clock.value += 0.1
    access(url)
    assert event.waits == [pytest.approx(0.15)]
    assert fetcher.last[urlsplit(url).hostname] == pytest.approx(100.25)


@pytest.mark.parametrize("rule,expected", [
    ("Crawl-delay: 7", 7),
    ("Crawl-delay: 10", 10),
    ("Crawl-delay: 0", 0.25),
    ("Request-rate: 2/3", 1.5),
    ("Crawl-delay: 2\nRequest-rate: 1/9", 9),
])
def test_explicit_static_robots_delay_and_rate_are_never_lowered(rule, expected):
    clock = Clock(); event = Event(clock)
    fetcher = FakeFetcher(clock, rules="User-agent: *\nAllow: /\n" + rule)
    fetcher.last["s.pinimg.com"] = clock()
    assert policy(fetcher, clock, event)(STATIC)
    assert event.waits == [expected]


def test_selected_user_agent_rules_are_used_instead_of_wildcard():
    clock = Clock(); event = Event(clock)
    fetcher = FakeFetcher(clock, rules=(
        "User-agent: OmniSignal\nAllow: /\nCrawl-delay: 12\n\n"
        "User-agent: *\nAllow: /\nCrawl-delay: 1\n"))
    fetcher.last["s.pinimg.com"] = clock()
    policy(fetcher, clock, event)(STATIC)
    assert event.waits == [12]


@pytest.mark.parametrize("rule,expected", [("Crawl-delay: 20", 20), ("Request-rate: 3/6", 10)])
def test_documents_apply_maximum_of_default_and_declared_interval(rule, expected):
    clock = Clock(); event = Event(clock)
    fetcher = FakeFetcher(clock, rules="User-agent: *\nAllow: /\n" + rule)
    fetcher.last["www.pinterest.com"] = clock()
    policy(fetcher, clock, event)(PAGE)
    assert event.waits == [expected]


def test_robots_denial_precedes_wait_and_does_not_update_last():
    clock = Clock(); event = Event(clock)
    fetcher = FakeFetcher(clock, rules="User-agent: *\nDisallow: /webapp/\n")
    fetcher.last["s.pinimg.com"] = clock()
    assert_code("robots_denied", lambda: policy(fetcher, clock, event)(STATIC))
    assert event.waits == [] and fetcher.last["s.pinimg.com"] == 100
    assert fetcher.calls == [STATIC]


@pytest.mark.parametrize("code", ["outside_host_scope", "non_public_address", "budget_exhausted"])
def test_fetcher_host_dns_and_budget_failures_propagate_before_wait(code):
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    fetcher.failure = code
    assert_code(code, lambda: policy(fetcher, clock, event)(STATIC))
    assert event.waits == [] and fetcher.last == {}


@pytest.mark.parametrize("initially_stopped", [False, True])
def test_pause_interrupts_wait_without_acknowledging_request_time(initially_stopped):
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    fetcher.last["s.pinimg.com"] = clock()
    event.stopped = initially_stopped
    event.interrupt = not initially_stopped
    assert_code("worker_stopped", lambda: policy(fetcher, clock, event)(STATIC))
    assert len(event.waits) == (0 if initially_stopped else 1)
    assert fetcher.calls == [STATIC] and fetcher.last["s.pinimg.com"] == 100


def test_inherits_fetcher_stop_event_when_not_explicitly_supplied():
    clock = Clock(); fetcher = FakeFetcher(clock); fetcher.stop_event = Event(clock)
    fetcher.stop_event.stopped = True
    access = BrowserAccessPolicy(fetcher, page_hosts=PAGE_HOSTS, clock=clock)
    assert_code("worker_stopped", lambda: access(STATIC))


def test_robots_read_is_counted_once_and_policy_does_not_reserve_again():
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock, cached=False)
    access = policy(fetcher, clock, event)
    access(STATIC); access(STATIC)
    assert fetcher.robots_budget == 1 and fetcher.reserve_calls == 0
    assert event.waits == [0.25, 0.25]
    assert len(fetcher.calls) == 2


@pytest.mark.parametrize("parser", [None, RobotFileParser(), SimpleNamespace()])
def test_missing_or_unparsed_robots_metadata_keeps_conservative_pacing(parser):
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    fetcher.check_access = lambda _: True
    fetcher.robots["s.pinimg.com"] = parser
    fetcher.last["s.pinimg.com"] = clock()
    policy(fetcher, clock, event)(STATIC)
    assert event.waits == [10]


def test_stricter_cached_pacing_is_retained():
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    fetcher.delays["s.pinimg.com"] = 15
    fetcher.last["s.pinimg.com"] = clock()
    policy(fetcher, clock, event)(STATIC)
    assert event.waits == [15]


@pytest.mark.parametrize("rule,code", [
    ("Crawl-delay: 301", "crawl_delay_exceeds_budget"),
    ("Request-rate: 1/301", "crawl_delay_exceeds_budget"),
    ("Request-rate: 0/10", "policy_denied"),
    ("Request-rate: 1/0", "policy_denied"),
])
def test_oversized_or_invalid_robot_intervals_stop_without_wait(rule, code):
    clock = Clock(); event = Event(clock)
    fetcher = FakeFetcher(clock, rules="User-agent: *\nAllow: /\n" + rule)
    assert_code(code, lambda: policy(fetcher, clock, event)(STATIC))
    assert event.waits == [] and fetcher.last == {}


@pytest.mark.parametrize("changes", [
    {"page_hosts": "www.pinterest.com"}, {"page_hosts": []},
    {"page_hosts": ["https://www.pinterest.com/"]},
    {"static_interval": 0}, {"static_interval": True}, {"static_interval": float("nan")},
    {"static_interval": 301}, {"static_interval": 10 ** 1000},
    {"document_interval": 1}, {"document_interval": float("inf")},
    {"clock": None}, {"stop_event": object()},
])
def test_invalid_configuration_is_rejected_without_access_check(changes):
    clock = Clock(); fetcher = FakeFetcher(clock)
    arguments = {"page_hosts": PAGE_HOSTS, "clock": clock, **changes}
    with pytest.raises(ValueError, match="invalid_browser_access_policy"):
        BrowserAccessPolicy(fetcher, **arguments)
    assert fetcher.calls == []


@pytest.mark.parametrize("field,value", [("last", float("nan")), ("delay", -1),
                                         ("delay", float("inf")), ("delay", 10 ** 1000)])
def test_invalid_shared_pacing_state_does_not_send_a_request(field, value):
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    target = fetcher.last if field == "last" else fetcher.delays
    target["s.pinimg.com"] = value
    assert_code("policy_denied", lambda: policy(fetcher, clock, event)(STATIC))
    assert event.waits == []


def test_access_checker_false_is_not_treated_as_approval():
    clock = Clock(); event = Event(clock); fetcher = FakeFetcher(clock)
    fetcher.check_access = lambda _: False
    assert_code("policy_denied", lambda: policy(fetcher, clock, event)(STATIC))
    assert event.waits == [] and fetcher.last == {}
