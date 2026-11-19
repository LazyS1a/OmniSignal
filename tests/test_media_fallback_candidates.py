"""DOM-bound media fallback exclusion; ordinary article images stay eligible."""
import pytest
from html.parser import HTMLParser
from omnisignal.knowledge.curation import image_candidates


def parse(body):
    return image_candidates('<article>'+body+'</article>','https://bpando.org/',allowed_hosts=['bpando.org'])


@pytest.mark.parametrize('tag', ['video','audio','iframe','object'])
def test_media_container_fallback_is_not_a_standalone_image(tag):
    markup=f'<{tag}><div><img src="/fallback.jpg"></div></{tag}><img src="/real.jpg">'
    result=parse(markup)
    assert [x['url'] for x in result['candidates']]==['https://bpando.org/real.jpg']
    # Patched Python parsers treat iframe contents as raw text. Do not require
    # an image-level rejection when no image start-tag was emitted, and never
    # reparse that raw text as markup to manufacture a rejected candidate.
    class ElementProbe(HTMLParser):
        fallback_element=False
        def handle_starttag(self, node, attrs):
            if node=='img' and dict(attrs).get('src')=='/fallback.jpg':
                self.fallback_element=True
    probe=ElementProbe();probe.feed('<article>'+markup+'</article>');probe.close()
    expected=[{'url':'https://bpando.org/fallback.jpg','reason':'embedded_media_fallback'}] if probe.fallback_element else []
    assert result['rejected']==expected


def test_video_source_poster_and_iframe_are_not_image_candidates():
    result=parse('<video poster="/poster.jpg"><source src="/clip.mp4"></video><iframe src="https://video.test/embed"></iframe><img src="/clip.mp4">')
    assert not result['candidates']
    assert result['rejected'][0]['reason']=='unsupported_static_format'


def test_void_embed_does_not_swallow_following_sibling_image():
    result=parse('<embed src="/movie.mp4"><img src="/real.jpg">')
    assert [x['url'] for x in result['candidates']]==['https://bpando.org/real.jpg']
    assert not result['rejected']


def test_picture_and_ordinary_images_keep_document_order():
    result=parse('<img src="/one.jpg"><video><img src="/poster.jpg"></video><picture><source srcset="/two.webp"><img src="/two.png"></picture><img src="/three.webp">')
    assert [x['url'] for x in result['candidates']]==['https://bpando.org/one.jpg','https://bpando.org/two.png','https://bpando.org/three.webp']
