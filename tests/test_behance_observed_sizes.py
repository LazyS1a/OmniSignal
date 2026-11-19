"""Minimal schema fixtures for sizes observed in a saved public Behance page."""
import json

import pytest

from omnisignal.workbench.automatic_sources import SourceFailure, parse_behance


PAGE = 'https://www.behance.net/gallery/123/Example'
CDN = 'https://mir-s3-cdn-cf.behance.net/project_modules/'


def document(module):
    state = {'project': {'project': {'id': 123, 'modules': [module]}}}
    return ('<html><head><link rel="canonical" href="' + PAGE + '"></head><body>'
            '<script id="beconfig-store_state">' + json.dumps(state) + '</script></body></html>')


def image(module):
    return parse_behance(document(module), PAGE)['images'][0]['url']


def test_current_schema_selects_largest_observed_size_without_url_rewriting():
    large = CDN + 'source/actual.jpg?size=original&signature=fixture'
    module = {'projectId': 123, 'src': CDN + 'disp/actual.jpg', 'width': 600,
              'imageSizes': {'size_disp': {'url': CDN + 'disp/actual.jpg', 'width': 600},
                             'size_1400': {'width': 1400, 'height': 2004},
                             'allAvailable': [{'url': CDN + 'hd/actual.jpg', 'width': 1240},
                                              {'url': large, 'width': 1668}]}}
    assert image(module) == large


def test_named_size_url_is_used_but_dimensions_alone_do_not_invent_url():
    module = {'src': CDN + 'disp/actual.jpg', 'width': 600,
              'imageSizes': {'size_1400': {'url': CDN + '1400/actual.jpg', 'width': 1400},
                             'size_source': {'width': 3000}}}
    assert image(module) == CDN + '1400/actual.jpg'


def test_size_max_1200_supported():
    assert image({'src': CDN + 'disp/a.jpg', 'width': 600, 'imageSizes': {
        'size_max_1200': {'url': CDN + 'max_1200/a.jpg', 'width': 1200}}}) == CDN + 'max_1200/a.jpg'


def test_invalid_urls_and_malformed_sizes_cannot_win():
    good = CDN + '1400/good.jpg'
    assert image({'imageSizes': {'allAvailable': [None, 'bad',
        {'url': 'https://attacker.example/x.jpg', 'width': 9000},
        {'url': 'http://mir-s3-cdn-cf.behance.net/project_modules/source/a.jpg', 'width': 9000},
        {'url': 'https://mir-s3-cdn-cf.behance.net/projects/original/cover.jpg', 'width': 9000},
        {'url': CDN + 'disp/a.jpg', 'width': '9000'},
        {'url': good, 'width': 1400}]}}) == good


def test_unknown_dimensions_keep_legacy_source_priority():
    assert image({'imageSizes': {'source': {'jpeg': CDN + 'source/a.jpg'},
                                'fs': {'jpeg': CDN + 'fs/a.jpg'}}}) == CDN + 'source/a.jpg'


def test_module_cannot_claim_another_project():
    with pytest.raises(SourceFailure, match='identity_conflict'):
        image({'projectId': 999, 'src': CDN + 'disp/a.jpg'})


@pytest.mark.parametrize('status', [401, 403, 429])
def test_current_schema_does_not_override_access_failure(status):
    with pytest.raises(SourceFailure, match='access_denied'):
        parse_behance(document({'imageSizes': {'allAvailable': [
            {'url': CDN + 'source/a.jpg', 'width': 1600}]}}), PAGE, status)
