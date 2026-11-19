import hashlib
import io

import httpx
import pytest
from PIL import Image
from omnisignal.workbench.automatic_sources import PublicReader, SourceFailure, huaban_discovery_links

HOME = 'https://huaban.com/'
BOARD = 'https://huaban.com/boards/84440953?viewSource=5887079674&source_file_id=706269383'

def feed(pin, links=''):
    return '<html><head><title>Feed</title></head><body><a href="/pins/%s"><img src="https://gd-hbimg.huaban.com/1234567890abcdef-ABCD_fw192webp"></a>%s</body></html>' % (pin, links)

def known(pin):
    return hashlib.sha256(('huaban-detail-v1:https://huaban.com/pins/' + str(pin)).encode()).hexdigest()[:24]

def reader(pages):
    result = PublicReader('huaban', client=object())
    calls = []
    def page(url):
        calls.append(url)
        value = pages[url]
        if isinstance(value, Exception):
            raise value
        return value, 200
    result.page = page
    return result, calls

def test_links_observed_boards_only_and_no_guessed_paging():
    document = '<a href="'+BOARD+'">board</a><a rel="next" href="/?page=2">next</a><a href="https://evil.test/boards/1">bad</a><a href="/login">login</a><a href="/?page=3">unmarked</a>'
    assert huaban_discovery_links(document, HOME) == [HOME + '?page=2', BOARD]

def test_known_home_moves_to_observed_board_and_resumes_without_skipping():
    r, calls = reader({HOME: feed(1, '<a href="'+BOARD+'">board</a>'), BOARD:feed(2)})
    cursor = {'seen':[known(1)]}
    assert r.projects(cursor)[0]['native_id'] == '2'
    assert calls == [HOME, BOARD]
    assert cursor['discovery_page'] == BOARD
    assert r.projects(cursor)[0]['native_id'] == '2'
    assert calls[-1] == BOARD
    cursor['seen'].append(known(2))
    assert r.projects(cursor) == []
    assert r.discovery_exhausted
    assert cursor['discovery_page'] == HOME

def test_failed_discovery_keeps_page_for_next_run():
    r, _ = reader({HOME:feed(1,'<a href="'+BOARD+'">board</a>'), BOARD:SourceFailure('access_denied')})
    cursor = {'seen':[known(1)]}
    with pytest.raises(SourceFailure, match='access_denied'):
        r.projects(cursor)
    assert cursor['discovery_page'] == BOARD
    assert r.timings['discovery_seconds'] >= 0
    assert r.timing_counts['discovery_count'] == 1

def test_three_page_bound_retains_unvisited_fourth_page():
    urls = [HOME] + [HOME+'?page='+str(i) for i in range(2,5)]
    pages = {u:feed(i, '<a rel="next" href="'+urls[i+1]+'">next</a>' if i+1<len(urls) else '') for i,u in enumerate(urls)}
    r,calls=reader(pages)
    cursor={'seen':[known(i) for i in range(4)]}
    assert r.projects(cursor)==[]
    assert len(calls)==3
    assert cursor['discovery_page']==urls[3]
    assert not r.discovery_exhausted

def test_untrusted_persisted_page_rejected_before_request():
    r,calls=reader({})
    with pytest.raises(SourceFailure,match='outside_source_scope'):
        r.projects({'discovery_page':'https://huaban.com/login'})
    assert not calls

def test_download_validation_timed_separately_even_on_invalid_bytes():
    r=PublicReader('zcool',client=object())
    r._get=lambda *a,**k:b'bad'
    with pytest.raises(SourceFailure,match='invalid_image'):
        r.image({'url':'https://img.zcool.cn/community/example.jpg'})
    assert r.timings['download_seconds']>=0
    assert r.timings['validation_seconds']>=0
    assert r.timing_counts=={'download_count':1,'validation_count':1}

def test_render_failure_still_records_timing(monkeypatch):
    r=PublicReader('huaban',client=object(),render=lambda url: (_ for _ in ()).throw(SourceFailure('browser_timeout')))
    r.check=lambda url:None
    r._before=lambda url:None
    with pytest.raises(SourceFailure,match='browser_timeout'):
        r.page(HOME)
    assert r.timings['render_seconds']>=0

def test_actual_agent_round_trip_seen_keys_advance_from_home_to_board():
    import importlib.util
    from pathlib import Path
    from copy import deepcopy
    spec=importlib.util.spec_from_file_location('discovery_source_agent',Path(__file__).parents[1]/'scripts/workbench_source_agent.py')
    agent=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    class Client:
        cursor=None
        uploads=[]
        def post(self,source,action,body):
            if action=='claim':return dict(should_run=True,run_id='fixture',lease_token='fixture',max_images=20,cursor=self.cursor)
            if action=='heartbeat':return dict(remaining=500,should_continue=True)
            if action=='assets':
                self.uploads.append(body['source_url'])
                return {'id':'fixture','created':True}
            if action=='report':self.cursor=deepcopy(body['cursor']);return {}
    pages={HOME:feed(1,'<a href="'+BOARD+'">board</a>'), BOARD:feed(2)}
    calls=[]
    def factory(*args,**kwargs):
        r, fetched=reader(pages)
        r.project=lambda entry:entry
        r.image=lambda image:b'fixture'
        calls.append(fetched)
        return r
    c=Client()
    first=agent.run_source(c,'huaban',reader_factory=factory)
    second=agent.run_source(c,'huaban',reader_factory=factory)
    assert first['status']==second['status']=='ok'
    assert c.uploads==['https://huaban.com/pins/1','https://huaban.com/pins/2']
    assert calls==[[HOME],[HOME,BOARD]]
    third=agent.run_source(c,'huaban',reader_factory=factory)
    assert third['collected']==0


def test_cross_round_board_cycle_terminates_and_next_link_has_priority():
    urls=[HOME]+[HOME+'boards/'+str(i) for i in range(1,5)]
    pages={u:feed(1,'<a href="'+urls[(i+1)%len(urls)]+'">board</a>') for i,u in enumerate(urls)}
    # Home isn't a board and is not an observed next link; add one for the cycle.
    pages[urls[-1]]=feed(1,'<a rel="next" href="'+HOME+'">next</a>')
    r,calls=reader(pages)
    cursor={'seen':[known(1)]}
    r.projects(cursor)
    assert len(calls)==3
    r.projects(cursor)
    assert len(calls)==5
    assert r.discovery_exhausted

def test_new_day_clears_only_completed_page_history_and_retains_unfinished_page():
    r,calls=reader({BOARD:feed(2)})
    cursor={'seen':[known(1)],'discovery_day':'2000-01-01','discovery_seen':['a'*24],
            'discovery_page':BOARD,'discovery_pages':[HOME+'boards/99']}
    entries=r.projects(cursor)
    assert entries[0]['native_id']=='2'
    assert calls==[BOARD]
    assert cursor['discovery_seen']==[]
    assert cursor['discovery_page']==BOARD
    assert cursor['discovery_pages']==[HOME+'boards/99']
