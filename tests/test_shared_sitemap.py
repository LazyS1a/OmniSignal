import pytest
from lxml import etree

from omnisignal.workbench.potw_source import sitemap_entries
from omnisignal.workbench.sitemap import sitemap_records


def test_only_project_entries_and_site_specific_rewrites():
    xml = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:i="urn:image">
      <url><loc> http://example.test/a </loc><lastmod> yesterday </lastmod>
        <i:image><i:loc>https://example.test/cover.png</i:loc></i:image></url>
      <url><loc>https://example.test/b</loc></url><url><loc> </loc></url></urlset>"""
    assert list(sitemap_records(xml)) == [
        ("http://example.test/a", "yesterday"), ("https://example.test/b", "")]
    assert sitemap_entries(xml)[0] == ("https://example.test/a", "yesterday")


def test_index_preserves_order_and_invalid_document_fails():
    xml = b"<sitemapindex><sitemap><loc>b</loc></sitemap><sitemap><loc>a</loc></sitemap></sitemapindex>"
    assert list(sitemap_records(xml)) == [("b", ""), ("a", "")]
    with pytest.raises(etree.XMLSyntaxError):
        list(sitemap_records(xml[:-1]))
