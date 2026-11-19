from test_collection_tasks import env, claimed, uploading, tx, NOW
from omnisignal.workbench import collection_tasks as tasks


def test_failed_preupload_has_explicit_negative_history(env):
    store,owner,_=env
    context=claimed(store,owner)
    with tx(store) as db:
        tasks.checkpoint(db,context,owner,stage='failed',at=NOW)
        value=tasks.outcome(db,context['task_id'],owner)
    assert value['status']=='failed' and value['receipt'] is None
    assert value['ever_upload_started'] is False


def test_upload_history_remains_true_after_current_status_changes(env):
    store,owner,_=env
    context=uploading(store,owner)
    with tx(store) as db:
        assert tasks.outcome(db,context['task_id'],owner)['ever_upload_started'] is True
        # Simulate a future terminal record; old generations still matter.
        db.execute("UPDATE collection_tasks SET status='failed' WHERE id=?",(context['task_id'],))
        assert tasks.outcome(db,context['task_id'],owner)['ever_upload_started'] is True
