"""Actual local HTTP/SQLite/task/receipt chain with synthetic image failures."""
import json
import pytest

from test_source_agent_v22 import agent, Client, Reader, enable
from test_project_foundation_integration import env
from omnisignal.workbench import collection_tasks, local_agent
from omnisignal.workbench.automatic_sources import SourceFailure
from omnisignal.workbench.acquisition import progress
from omnisignal.workbench.collector_spool import Spool, confirmed_rejection


class QualityReader(Reader):
    project_count=2
    images_per_project=13
    fail_image=None
    fail_discovery=False
    reason='response_too_large'
    downloads=[]
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.projects_data[1]['images']=self.projects_data[1]['images'][:5]
    def image(self,candidate):
        number=int(candidate['url'].split('test')[1].split('.')[0])
        if number<=8:
            type(self).downloads.append(number)
            raise SourceFailure(self.reason)
        return super().image(candidate)


@pytest.fixture(autouse=True)
def reset_reader():
    QualityReader.downloads=[]
    QualityReader.reason='response_too_large'


def run(client,tmp_path):
    return agent.run_source(Client(client),'behance',mode='v22',spool_path=tmp_path/'spool',
                            max_images=20,reader_factory=QualityReader)


def assert_saved_rejections(store,tmp_path):
    spool=Spool(tmp_path/'spool')
    with spool.db() as db:
        rows=[dict(row) for row in db.execute("SELECT * FROM jobs WHERE state='rejected'")]
    assert len(rows)==8 and all(confirmed_rejection(row) for row in rows)
    assert all(row['error']=='response_too_large' for row in rows)
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM collection_tasks WHERE status='failed'").fetchone()[0]==8
        assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0]==10
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0]==10
        assert db.execute("SELECT count(*) FROM collection_tasks t JOIN collection_task_events e ON e.task_id=t.id WHERE t.status='failed' AND e.action IN ('uploading','reconciling')").fetchone()[0]==0
    assert progress(store)['new_unique_images']==10


def test_eight_bad_images_do_not_starve_good_images_or_next_project(env,tmp_path):
    app,client,_=env
    enable(client)
    result=run(client,tmp_path)
    assert result['status']=='ok'
    assert len(result['terminal_rejected'])==8
    assert len(result['receipts'])==10
    assert result['spool_states']=={'done':10,'rejected':8}
    assert QualityReader.downloads==list(range(1,19))
    assert_saved_rejections(app.state.store,tmp_path)
    with app.state.store.db() as db:
        cursor=json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])['cursor']
    assert len(cursor['seen'])==2 and 'pending_url' not in cursor
    assert not any('reject' in key for key in cursor)  # old server cursor contract
    enable(client)
    again=run(client,tmp_path)
    assert again['status']=='ok' and not again['terminal_rejected']
    assert len(QualityReader.downloads)==18
    assert again['spool_states']['rejected']==8


def test_previous_blocked_batch_isolated_only_after_server_history_upgrade(env,tmp_path,monkeypatch):
    app,client,_=env
    original=collection_tasks.outcome
    def old_server(*args,**kwargs):
        value=original(*args,**kwargs)
        value.pop('ever_upload_started',None)
        return value
    monkeypatch.setattr(collection_tasks,'outcome',old_server)
    enable(client)
    first=run(client,tmp_path)
    assert first['status']=='blocked' and not first['terminal_rejected']
    assert first['spool_states']=={'blocked':8,'done':5}
    assert len(QualityReader.downloads)==13
    monkeypatch.setattr(collection_tasks,'outcome',original)
    enable(client)
    second=run(client,tmp_path)
    assert second['status']=='ok' and len(second['terminal_rejected'])==8
    assert QualityReader.downloads==list(range(1,19))  # no retry of the eight
    assert_saved_rejections(app.state.store,tmp_path)


def test_processed_prefix_can_include_rejected_but_confirmed_remains_receipts_only(env,tmp_path):
    app,client,_=env
    enable(client)
    first=agent.run_source(Client(client),'behance',mode='v22',spool_path=tmp_path/'spool',
                            max_images=5,reader_factory=QualityReader)
    assert first['status']=='ok' and len(first['terminal_rejected'])==5 and not first['receipts']
    with app.state.store.db() as db:
        cursor=json.loads(db.execute("SELECT value FROM meta WHERE key='local-agent.v1:behance'").fetchone()[0])['cursor']
    assert cursor['pending_index']==5 and cursor['pending_confirmed']==[]
    assert cursor['seen']==[] and not any('reject' in key for key in cursor)
    enable(client)
    second=run(client,tmp_path)
    assert second['status']=='ok' and len(second['terminal_rejected'])==3
    assert QualityReader.downloads==list(range(1,19))
    assert_saved_rejections(app.state.store,tmp_path)


@pytest.mark.parametrize('reason',['robots_denied','access_denied','identity_conflict','invalid_image_metadata'])
def test_access_identity_and_ambiguous_metadata_remain_blocking(env,tmp_path,reason):
    app,client,_=env
    QualityReader.reason=reason
    enable(client)
    result=run(client,tmp_path)
    assert result['status']=='blocked'
    assert not result['terminal_rejected']
    assert result['spool_states'].get('rejected',0)==0
    if reason in {'robots_denied', 'access_denied'}:
        assert QualityReader.downloads == [1]
        assert result['spool_states'] == {'blocked': 1, 'pending': 12}
        with app.state.store.db() as db:
            assert db.execute("SELECT count(*) FROM collection_tasks WHERE status='ready' AND generation=0").fetchone()[0] == 12
            assert db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0] == 0
    else:
        assert len(QualityReader.downloads) == 13
