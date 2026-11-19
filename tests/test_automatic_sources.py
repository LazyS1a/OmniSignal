import io
import json

import httpx
import pytest
from PIL import Image

from omnisignal.workbench.automatic_sources import (
    PublicReader, SourceFailure, parse_behance, parse_zcool, parse_huaban, evidence,
)

BURL='https://www.behance.net/gallery/123/Example'
BIMAGE='https://mir-s3-cdn-cf.behance.net/project_modules/1400/example.jpg'
ZURL='https://www.zcool.com.cn/work/ABC=.html'


def behance(project=None,extra=None):
    state={'project':{'project':project or {'id':123,'modules':[{'src':BIMAGE}]}}}
    if extra:state.update(extra)
    return '<html><head><meta property="og:url" content="'+BURL+'"><title>Example</title></head><body><script id="beconfig-store_state">'+json.dumps(state)+'</script></body></html>'


def test_behance_exact_observed_image_not_synthesized_source():
    article=parse_behance(behance(),BURL)
    assert article['images'][0]['url']==BIMAGE
    assert article['native_id']=='123'


def test_behance_prefers_observed_source_bucket():
    exact='https://mir-s3-cdn-cf.behance.net/project_modules/source/observed.png'
    article=parse_behance(behance({'id':123,'modules':[{'imageSizes':{'source':{'jpeg':exact},'fs':{'jpeg':BIMAGE}}}]}),BURL)
    assert [i['url'] for i in article['images']]==[exact]


@pytest.mark.parametrize('status',[401,403,429,500])
def test_status_rejection_not_overridden_by_large_complete_document(status):
    with pytest.raises(SourceFailure):parse_behance(behance()+' '*600000,BURL,status)


def test_behance_mismatched_embedded_identity_rejected():
    with pytest.raises(SourceFailure,match='identity_conflict'):
        parse_behance(behance({'id':999,'modules':[{'src':BIMAGE}]}),BURL)


def test_behance_recommendation_images_never_fallback_into_project():
    with pytest.raises(SourceFailure,match='project_images_missing'):
        parse_behance(behance({'id':123,'modules':[]},{'recommended':[{'src':BIMAGE}]}),BURL)


def test_canonical_identity_disagreement_rejected():
    with pytest.raises(SourceFailure,match='identity_conflict'):
        parse_behance(behance().replace('content="'+BURL+'"','content="https://www.behance.net/gallery/999/Other"'),BURL)


def test_zcool_preserves_observed_processing_parameters():
    exact='https://img.zcool.cn/community/example.jpg?x-oss-process=image/resize,w_1600/quality,q_100/format,webp/saveexif'
    document='<html><head><link rel="canonical" href="'+ZURL+'"><title>Example</title></head><body><img data-src="'+exact+'"></body></html>'
    assert parse_zcool(document,ZURL)['images']==[{'url':exact,'basis':'project-detail'}]


def test_zcool_cover_is_not_called_detail():
    document='<html><head><meta property="og:url" content="'+ZURL+'"><meta property="og:image" content="https://img.zcool.cn/community/cover.png"></head></html>'
    assert parse_zcool(document,ZURL)['images'][0]['basis']=='project-cover'


def test_zcool_unbound_detail_page_rejected():
    with pytest.raises(SourceFailure,match='identity_unverified'):
        parse_zcool('<html><img data-src="https://img.zcool.cn/a.jpg?saveexif"></html>',ZURL)


def test_huaban_preserves_observed_signed_edge_and_preview_basis():
    exact='https://gd-hbimg-edge.huaban.com/'+'a'*40+'-ABCD_fw240webp?auth_key=public-fixture'
    document='<html><body><a href="/pins/123/"><img src="'+exact+'"></a></body></html>'
    article=parse_huaban(document)[0]
    assert article['images']==[{'url':exact,'basis':'listing-preview'}]
    proof=evidence(article,article['images'][0],b'fixture')
    assert proof['native_id']=='123' and proof['basis']=='listing-preview'
    assert 'public-fixture' not in json.dumps(proof)


@pytest.mark.parametrize('status,body',[(403,'blocked'),(503,'unavailable'),(200,'<html>Access denied</html>')])
def test_robots_unavailable_fails_closed(monkeypatch,status,body):
    client=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(status,text=body)))
    reader=PublicReader('behance',client=client,render=lambda url:(body,status))
    monkeypatch.setattr(reader,'_before',lambda url:None)
    with pytest.raises(SourceFailure,match='robots_(unavailable|access_challenge)'):reader.check(BURL)


def test_robots_disallow_matches_real_target(monkeypatch):
    client=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,text='User-agent: *\nDisallow: /gallery/\n')))
    reader=PublicReader('behance',client=client)
    monkeypatch.setattr(reader,'_before',lambda url:None)
    with pytest.raises(SourceFailure,match='robots_denied'):reader.check(BURL)


def test_browser_redirect_to_different_project_is_not_used(monkeypatch):
    reader=PublicReader('behance')
    monkeypatch.setattr('omnisignal.workbench.automatic_sources.subprocess.run',lambda *a,**k:type('P',(),{'returncode':0,'stdout':json.dumps({'status':200,'final_url':'https://www.behance.net/gallery/999/Other','html':behance()}).encode()})())
    with pytest.raises(SourceFailure,match='identity_conflict'):reader._moli(BURL)
    reader.close()


def test_download_validates_image_and_does_not_follow_redirects(monkeypatch):
    data=io.BytesIO();Image.new('RGB',(64,64),'blue').save(data,format='PNG')
    client=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=data.getvalue())))
    reader=PublicReader('behance',client=client)
    monkeypatch.setattr(reader,'_before',lambda url:None)
    assert reader.image({'url':BIMAGE})==data.getvalue()


def test_invalid_image_is_a_failure(monkeypatch):
    client=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=b'not an image')))
    reader=PublicReader('behance',client=client)
    monkeypatch.setattr(reader,'_before',lambda url:None)
    with pytest.raises(SourceFailure,match='invalid_image'):reader.image({'url':BIMAGE})
