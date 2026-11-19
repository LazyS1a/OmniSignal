import json
from copy import deepcopy

import pytest
from omnisignal.workbench.automatic_sources import parse_behance, SourceFailure

PAGE = 'https://www.behance.net/gallery/123/Example'
CDN = 'https://mir-s3-cdn-cf.behance.net/project_modules/source/'


def module(n=1):
    return {'id': n, 'projectId': 123, '__typename': 'ImageModule', 'src': CDN + str(n) + '.jpg', 'width': 1600}


def wrapper(modules=None):
    modules = modules if modules is not None else [module()]
    return {'isDoneFetching': True, 'isFullPage': True, 'isIframe': False,
            'project': {'id': 123, 'modules': modules, 'allModules': deepcopy(modules)}}


def document(value):
    return '<html><head><link rel="canonical" href="'+PAGE+'"></head><body><script id="beconfig-store_state">'+json.dumps({'project': value})+'</script></body></html>'


def parse(value):
    return parse_behance(document(value), PAGE)


def test_image_collection_is_discovered_and_cover_not_in_complete_manifest():
    w=wrapper([module(), {'id':2,'__typename':'MediaCollectionModule','components':[module(3),module(4)]}, {'id':5,'__typename':'TextModule','text':'fixture'}])
    w['project']['covers']={'allAvailable':[{'url':'https://mir-s3-cdn-cf.behance.net/projects/original/cover.jpg'}]}
    p=parse(w)
    assert len(p['images'])==4
    assert p['completeness']['discovery_state']=='snapshot_complete'
    assert p['completeness']['expected_count']==3
    assert len(p['completeness']['image_url_hashes'])==3


@pytest.mark.parametrize('change,reason',[
    (lambda w:w.pop('isDoneFetching'),'page_completion_unproven'),
    (lambda w:w.update(isFullPage=False),'page_completion_unproven'),
    (lambda w:w.update(isIframe=True),'page_completion_unproven'),
    (lambda w:w['project'].pop('allModules'),'module_inventory_mismatch'),
    (lambda w:w['project']['allModules'].append(module(2)),'module_inventory_mismatch'),
    (lambda w:w['project'].update(hasMore=True),'continuation_present'),
    (lambda w:w.update(nextCursor='next'),'continuation_present'),
    (lambda w:w.update(pageInfo={'hasNextPage':True}),'continuation_unproven'),
])
def test_counts_do_not_override_missing_end_proof(change,reason):
    w=wrapper();change(w);c=parse(w)['completeness']
    assert c['discovery_state']=='partial' and c['expected_count'] is None
    assert reason in c['issues']


@pytest.mark.parametrize('extra',[
    {'id':2,'__typename':'VideoModule'}, {'id':2,'__typename':'NewUnknownModule'},
    {'id':2,'__typename':'MediaCollectionModule','components':[]},
    {'id':2,'__typename':'ImageModule','src':'https://untrusted.example/x.png'},
    {'id':1,'__typename':'TextModule'},
])
def test_unhandled_modules_are_partial(extra):
    assert parse(wrapper([module(),extra]))['completeness']['discovery_state']=='partial'


def test_component_project_mismatch_fails_closed():
    bad=module(2);bad['projectId']=999
    with pytest.raises(SourceFailure,match='identity_conflict'):
        parse(wrapper([module(),{'id':2,'__typename':'MediaCollectionModule','components':[bad]}]))


def test_limit_is_explicit_and_exactly_100_can_be_complete():
    assert parse(wrapper([module(i) for i in range(100)]))['completeness']['discovery_state']=='snapshot_complete'
    result=parse(wrapper([module(i) for i in range(101)]))
    assert len(result['images'])==100
    assert result['completeness']['discovery_state']=='truncated'


def test_same_length_different_inventory_does_not_pass():
    w=wrapper();w['project']['allModules']=[module(2)]
    assert parse(w)['completeness']['discovery_state']=='partial'


def test_snapshot_hash_changes_with_source_content_and_is_deterministic():
    w=wrapper();a=parse(w)['completeness']['snapshot_hash']
    assert parse(w)['completeness']['snapshot_hash']==a
    assert parse(wrapper([module(),module(2)]))['completeness']['snapshot_hash']!=a
