import json
import pytest
from omnisignal.workbench.collector_spool import Spool, rejection_eligible, confirmed_rejection


def proof(task_id='one', **change):
    return {'task_id':task_id,'generation':1,'status':'failed','receipt':None,
            'ever_upload_started':False,**change}


@pytest.mark.parametrize('code',['response_too_large','invalid_image','unsupported_image'])
def test_rejected_retains_evidence_and_releases_only_pending_capacity(tmp_path, code):
    spool=Spool(tmp_path, max_pending=1,min_free=0)
    candidate={'meta':{'project_id':'one'},'image_identity':'identity-one'}
    spool.enqueue('one','behance',candidate)
    spool.update('one',state='blocked',error=code)
    assert spool.reject('one',proof())
    assert not spool.rows() and spool.counts()=={'rejected':1}
    spool.enqueue('two','behance',candidate)
    with spool.db() as db:
        row=dict(db.execute("SELECT * FROM jobs WHERE task_id='one'").fetchone())
    assert row['state']=='rejected' and row['error']==code
    assert json.loads(row['candidate'])==candidate and confirmed_rejection(row)
    assert not spool.enqueue('one','behance',candidate)  # no implicit retry
    assert Spool(tmp_path,max_pending=1,min_free=0).counts()=={'rejected':1,'pending':1}


@pytest.mark.parametrize('change',[
    {'status':'uploading'}, {'status':'reconciling'}, {'status':'cancelled'},
    {'receipt':{'asset_id':'kept'}}, {'ever_upload_started':True},
    {'ever_upload_started':None}, {'generation':True}, {'task_id':'other'},
])
def test_uncertain_or_previously_uploaded_task_cannot_be_rejected(tmp_path, change):
    spool=Spool(tmp_path,min_free=0)
    spool.enqueue('one','behance',{})
    spool.update('one',state='blocked',error='response_too_large')
    assert not spool.reject('one',proof(**change))
    assert spool.counts()=={'blocked':1}


@pytest.mark.parametrize('code',['invalid_spool_or_image','invalid_image_metadata','access_denied',
                                'robots_denied','identity_conflict','source_network_error','browser_timeout'])
def test_non_quality_codes_stay_blocked(tmp_path, code):
    spool=Spool(tmp_path,min_free=0)
    spool.enqueue('one','behance',{})
    spool.update('one',state='blocked',error=code)
    assert not spool.reject('one',proof())


def test_old_server_missing_history_or_receipt_fails_closed():
    row={'task_id':'one','state':'blocked','error':'invalid_image'}
    value=proof();value.pop('ever_upload_started')
    assert not rejection_eligible(row,value)
    value=proof();value.pop('receipt')
    assert not rejection_eligible(row,value)
    assert not confirmed_rejection({**row,'state':'rejected','rejection':None})
