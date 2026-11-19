"""Pinterest per-plan search: isolated SQLite and fake providers, no network/profile."""
from dataclasses import asdict
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from omnisignal.workbench import browser_jobs
from omnisignal.workbench.browser_collection import BrowserCollectionConfig, BrowserCollectionError
from omnisignal.workbench.browser_jobs import BrowserJobCursor, plan_browser_config, run_browser_job
from omnisignal.workbench.store import Conflict, Store


BASE_LISTING = "https://www.pinterest.com/design/public-posters/"


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    # Avoid reading any configured browser/API credentials or publication store.
    monkeypatch.setattr("omnisignal.workbench.source_readiness.source_readiness",
                        lambda source: {"verified": True, "state": "ready", "reasons": []})
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_DAILY_IMAGES", "0")
    monkeypatch.delenv("OMNISIGNAL_WORKBENCH_COLLECTION_SOURCE_QUOTAS", raising=False)
    monkeypatch.setenv("OMNISIGNAL_WORKBENCH_COLLECTION_PROJECT_LIMIT", "1")
    store = Store(tmp_path / "store", recover_publications=False)
    config = BrowserCollectionConfig(tmp_path / "never-opened-profile", BASE_LISTING,
        headless=False, max_scrolls=4, max_requests=37, max_seconds=90,
        resource_paths=(("s.pinimg.com", "/webapp/"), ("i.pinimg.com", "/")))
    monkeypatch.setattr(browser_jobs, "browser_config", lambda _: config)
    return store, config


def create(store, *, source="pinterest", **fields):
    return store.create_plan({"name": "Offline search plan", "source_id": source,
                              "interval_hours": 3, "request_limit": 43, **fields}, "test")


class ProviderCapture:
    def __init__(self):
        self.configs, self.reserves, self.closed = [], [], []

    def factory(self, config, reserve, access_policy, *, image_fetcher):
        self.configs.append(config)
        self.reserves.append(reserve)
        ordinal = len(self.configs)
        parent = self
        class Provider:
            def open(self):
                assert access_policy(config.listing_url) is True

            def discover(self, *, limit, resume_cursor=None):
                assert limit == 100 and resume_cursor is None
                return {"project_urls": [f"https://www.pinterest.com/pin/{ordinal}/"],
                        "resume_cursor": None, "pagination_state": "pagination_unverified"}

            def detail(self, _url):
                # Stop with the ordinary per-run control code after discovery,
                # leaving the real cursor pending without opening a browser.
                raise BrowserCollectionError("time_limit")

            def close(self):
                parent.closed.append(ordinal)
        return Provider()


def run(store, plan, capture):
    reserve = lambda: True
    result = run_browser_job(store, plan, reserve,
        SimpleNamespace(check_access=lambda _: True), threading.Event(),
        provider_factory=capture.factory)
    assert result["status"] == "stopped" and result["imported"] == 0
    assert capture.reserves[-1] is reserve
    return capture.configs[-1]


def test_optional_query_is_trimmed_persisted_and_remains_paused(prepared):
    store, _ = prepared
    plan = create(store, query="  中文 海报 & lettering?  ")
    assert plan["query"] == "中文 海报 & lettering?" and not plan["enabled"]
    assert plan["request_limit"] == 43 and plan["interval_hours"] == 3
    restarted = Store(store.root, recover_publications=False)
    persisted = next(p for p in restarted.list_plans(raw=True) if p["id"] == plan["id"])
    assert persisted["query"] == plan["query"]
    with store.db() as db:
        audited = json.loads(db.execute("SELECT details FROM audit WHERE entity=? AND action='plan_created'",
                                       (plan["id"],)).fetchone()[0])
    assert audited["query"] == plan["query"]


def test_effective_listing_encodes_chinese_ampersand_question_and_preserves_base_config(prepared):
    store, base = prepared
    original = asdict(base)
    plan = create(store, query="  包装 & 海报? #100%  ")
    capture = ProviderCapture()
    effective = run(store, plan, capture)
    assert effective is not base
    assert effective.listing_url == "https://www.pinterest.com/search/pins/?q=%E5%8C%85%E8%A3%85+%26+%E6%B5%B7%E6%8A%A5%3F+%23100%25"
    assert parse_qs(urlsplit(effective.listing_url).query) == {"q": [plan["query"]]}
    assert urlsplit(effective.listing_url).fragment == ""
    assert asdict(base) == original
    for name in ("profile_dir", "headless", "max_scrolls", "max_requests", "max_seconds", "resource_paths"):
        assert getattr(effective, name) == getattr(base, name)
    assert effective.resource_paths is base.resource_paths
    cursor = BrowserJobCursor(store, plan["id"], "pinterest", effective.listing_url)
    assert cursor.state["listing_url"] == effective.listing_url
    assert cursor.state["pending"] == ["https://www.pinterest.com/pin/1/"]
    assert capture.closed == [1] and not base.profile_dir.exists()


def test_different_plans_keep_distinct_listing_and_cursor(prepared):
    store, base = prepared
    first = create(store, query="海报")
    second = create(store, query="packaging & design?")
    capture = ProviderCapture()
    first_config = run(store, first, capture)
    second_config = run(store, second, capture)
    assert first_config.listing_url != second_config.listing_url
    first_cursor = BrowserJobCursor(store, first["id"], "pinterest", first_config.listing_url)
    second_cursor = BrowserJobCursor(store, second["id"], "pinterest", second_config.listing_url)
    assert first_cursor.key != second_cursor.key
    assert first_cursor.state["pending"] == ["https://www.pinterest.com/pin/1/"]
    assert second_cursor.state["pending"] == ["https://www.pinterest.com/pin/2/"]
    first_cursor.consumed()
    assert BrowserJobCursor(store, second["id"], "pinterest", second_config.listing_url).state == second_cursor.state
    with pytest.raises(ValueError, match="browser_cursor_invalid"):
        BrowserJobCursor(store, first["id"], "pinterest", second_config.listing_url)
    assert base.listing_url == BASE_LISTING


def test_omitted_query_preserves_existing_global_listing_and_config_object(prepared):
    store, base = prepared
    plan = create(store)
    assert "query" not in plan and plan_browser_config(base, plan) is base
    capture = ProviderCapture()
    assert run(store, plan, capture) is base
    cursor = BrowserJobCursor(store, plan["id"], "pinterest", BASE_LISTING)
    assert cursor.state["listing_url"] == BASE_LISTING
    assert not base.profile_dir.exists()


@pytest.mark.parametrize("query", ["字", "中" * 200, " " * 20 + "x" * 200 + " " * 20])
def test_query_length_limits_apply_after_trim(prepared, query):
    store, base = prepared
    plan = create(store, query=query)
    assert plan["query"] == query.strip()
    assert parse_qs(urlsplit(plan_browser_config(base, plan).listing_url).query) == {"q": [query.strip()]}


INVALID_QUERIES = ["", "   ", "x" * 201, None, 0, False, ["design"], {"q": "design"},
                   "before\x00after", "\ttrimmed", "trimmed\n", "before\x7fafter", "before\x85after",
                   "hidden\u202evalue", "zero\u200bwidth", "unpaired\ud800surrogate"]


@pytest.mark.parametrize("query", INVALID_QUERIES)
def test_invalid_query_is_rejected_before_plan_storage(prepared, query):
    store, _ = prepared
    with pytest.raises(Conflict, match="Pinterest 搜索词"):
        create(store, query=query)
    assert store.list_plans(raw=True) == []


@pytest.mark.parametrize("query", INVALID_QUERIES)
def test_malformed_persisted_query_fails_before_provider_or_cursor(prepared, query):
    store, base = prepared
    with pytest.raises(ValueError, match="browser_config_invalid"):
        plan_browser_config(base, {"source_id": "pinterest", "query": query})
    capture = ProviderCapture()
    outcome = run_browser_job(store, {"id": "malformed", "source_id": "pinterest", "query": query},
        lambda: True, SimpleNamespace(check_access=lambda _: True), threading.Event(),
        provider_factory=capture.factory)
    assert outcome["status"] == "failed" and not capture.configs
    with store.db() as db:
        assert db.execute("SELECT value FROM meta WHERE key='collection.browser.v1:malformed'").fetchone() is None
    assert not base.profile_dir.exists()


def test_pexels_required_query_behavior_is_unchanged(prepared):
    store, base = prepared
    with pytest.raises(Conflict, match="Pexels"):
        create(store, source="pexels")
    for query in ("", "   ", None, False, "x" * 201):
        with pytest.raises(Conflict, match="Pexels"):
            create(store, source="pexels", query=query)
    plan = create(store, source="pexels", query="  product photography  ")
    assert plan["query"] == "product photography"
    assert plan_browser_config(base, plan) is base
    # Existing Pexels whitespace trimming stays exactly as it was.
    assert create(store, source="pexels", query="\tstudio\n")["query"] == "studio"
