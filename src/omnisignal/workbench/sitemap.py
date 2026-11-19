"""Read project URLs from downloaded sitemap XML in document order."""
from collections.abc import Iterator

from lxml import etree


def sitemap_records(document: bytes | str) -> Iterator[tuple[str, str]]:
    if isinstance(document, str):
        document = document.encode("utf-8")
    root = etree.fromstring(document, etree.XMLParser(resolve_entities=False, no_network=True))
    tag = etree.QName(root)
    entry_name = {"sitemapindex": "sitemap", "urlset": "url"}.get(tag.localname)
    if entry_name is None:
        return
    # Image/video extensions can contain their own loc, with a different meaning.
    namespace = "{%s}" % tag.namespace if tag.namespace else ""
    for entry in root.iterchildren(namespace + entry_name):
        location = (entry.findtext(namespace + "loc") or "").strip()
        if location:
            yield location, (entry.findtext(namespace + "lastmod") or "").strip()
