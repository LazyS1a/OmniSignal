"""Project identity at each collection entry point; all documents are synthetic."""
import json

import pytest

from omnisignal.workbench import collection
from omnisignal.workbench.collection import _extract
from omnisignal.workbench.automatic_sources import SourceFailure, parse_zcool
from omnisignal.workbench.source_adapters import SourceAdapterError, extract_project_metadata
from test_cloud_concurrency import setup
from test_plan_pipeline import URLS
from test_workbench_potw_source import PROJECT, project_page


@pytest.mark.parametrize(("source", "requested"), [
    ("bpando", "https://bpando.org/2026/12/09/item/"),
    ("itsnicethat", "https://www.itsnicethat.com/articles/item"),
    ("potw", PROJECT),
    ("adsofbrands", "https://adsofbrands.net/en/ads/item/123"),
])
def test_cloud_project_rejects_contradictory_declaration_before_image_selection(source, requested):
    doc = (f'<head><meta property="og:url" content="{requested}">'
           '<link rel="alternate CANONICAL" href="/different-project/"></head>')
    with pytest.raises(ValueError, match="^identity_conflict$"):
        collection._extract(source, doc, requested)


@pytest.mark.parametrize("declaration", [
    '<meta name="OG:URL" content="/2026/12/09/other/">',
    '<link rel="canonical" href="">',
    '<link rel="canonical" href="#content">',
    '<meta property="og:url" content="https://foreign.example/2026/12/09/item/">',
    '<link rel="canonical" href="https://bpando.org:99999/2026/12/09/item/">',
])
def test_bpando_inspects_every_declaration(declaration):
    requested = "https://bpando.org/2026/12/09/item/"
    doc = f'<head><link rel="canonical" href="{requested}">{declaration}</head>'
    with pytest.raises(ValueError, match="^identity_conflict$"):
        collection._extract("bpando", doc, requested)


def test_potw_accepts_observed_www_alias_and_default_https_port():
    canonical = PROJECT.replace("://", "://www.").replace(".com/", ".com:443/") + "?ref=fixture"
    doc = project_page().replace(b"<head>", f'<head><link rel="canonical" href="{canonical}">'.encode())
    assert collection._extract("potw", doc, PROJECT)["candidates"]


def test_native_and_fallback_zcool_readers_reject_conflicting_later_canonical():
    requested = "https://www.zcool.com.cn/work/Zworks1.html"
    doc = (f'<html><head><meta property="og:url" content="{requested}">'
           '<link rel="CANONICAL" href="/work/Zworks2.html"></head><body>fixture</body></html>')
    with pytest.raises(SourceFailure, match="^identity_conflict$"):
        parse_zcool(doc, requested)
    with pytest.raises(SourceAdapterError, match="^project_metadata_mismatch$"):
        extract_project_metadata("zcool", doc, requested)


def test_bpando_identity_conflict_reaches_real_plan_without_asset_or_task(setup, monkeypatch):
    store, collector, dispatcher, plans, _, _ = setup
    requested = URLS["bpando"]
    # The setup fixture isolates network discovery. Restore the production parser.
    raw = ('<html><head><link rel="canonical" href="https://bpando.org/2026/12/09/different/"></head>'
           '<body><div class="article-content"><h1>Different article</h1><div class="wysiwyg--post">'
           '<p>' + 'Detailed visual design evidence. ' * 5 + '</p></div>'
           '<img src="https://bpando.org/wp-content/uploads/2026/12/sample.jpg" width="1000" height="800">'
           '</div></body></html>').encode()
    monkeypatch.setattr(collection, "_extract", _extract)
    def fixture_fetcher(hosts, reserve):
        class Fetcher:
            def get(self, url, *, image=False):
                assert not image and url == requested and reserve()
                return raw
        return Fetcher()
    monkeypatch.setattr(collector, "factory", fixture_fetcher)
    session = dispatcher.submit(plans["bpando"]["id"])
    assert session.done.wait(10)
    assert session.result["imported"] == 0
    assert session.discovery_counts["identity_conflict"] == 1
    with store.db() as db:
        for table in ("collection_tasks", "assets"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        row = db.execute("SELECT value FROM meta WHERE key=?",
                         ("collection.project-retry.v1:" + collection.project_id("bpando", requested),)).fetchone()
        assert json.loads(row[0])["reason_code"] == "article_parse"
