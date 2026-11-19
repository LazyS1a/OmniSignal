"""Map a collected article to the workbench import API's allowed field set.

The import endpoint accepts an explicit whitelist. Source identity and
collection evidence must travel inside it, otherwise a collected asset would
silently become a manual import and lose provenance.
"""
from .source_adapters import SourceAdapterError

ALLOWED = frozenset({"title", "brand", "source_url", "description", "purposes",
                     "permissions", "filename", "source_id", "project_id",
                     "source_image_url", "collection_evidence"})


def to_ingest_payload(article, entry):
    """Build exactly what the importer will persist; never grant permissions."""
    if not isinstance(article, dict) or not isinstance(entry, dict):
        raise SourceAdapterError('invalid_ingest_input')
    candidate = (article.get('candidates') or [None])[0]
    if not candidate:
        raise SourceAdapterError('ingest_requires_an_image')
    if candidate['url'] != entry.get('image_url'):
        raise SourceAdapterError('ingest_image_mismatch')
    payload = {
        'title': article['title'],
        'brand': '',
        'source_url': article['source_url'],
        'description': article.get('text', ''),
        'source_id': article['source_id'],
        'project_id': article['project_id'],
        'source_image_url': candidate['url'],
        'collection_evidence': entry.get('evidence') or {},
        # Import can never establish display/analysis/export rights.
        'permissions': {'display': 'unknown', 'analysis': 'unknown', 'export': 'unknown'},
    }
    extra = set(payload) - ALLOWED
    if extra:
        raise SourceAdapterError('unexpected_ingest_field')
    return payload
