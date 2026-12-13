"""Exercise fault orderings against the authenticated task, receipt and quota endpoints."""
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import example, given, settings, strategies as st
import pytest

from omnisignal.workbench.acquisition import progress
from omnisignal.workbench.collector_pipeline import CollectorPipeline, GatewayError
from omnisignal.workbench.collector_spool import Spool
from test_collector_pipeline import add, setup
from test_project_foundation_integration import local_workbench


@settings(max_examples=16, deadline=None, derandomize=True)
@example(["drop_before_registration", "restart", "drop_after_registration", "drop_upload_ack", "restart", "drain"])
@example(["drop_after_registration", "recovery_only", "restart", "drop_upload_ack", "recovery_only", "drain"])
@given(st.lists(st.sampled_from(("drop_before_registration", "drop_after_registration", "drop_upload_ack",
                                "restart", "recovery_only", "drain")), min_size=1, max_size=8))
def test_restart_order_preserves_one_registration_import_and_charge(events):
    with TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        root = Path(folder)
        with local_workbench(root, patch) as environment:
            app, _, _, _, gateway, spool, downloads, fetch = setup(environment, root)
            real_task, real_upload = gateway.task, gateway.upload
            pipeline = CollectorPipeline(spool, gateway, fetch)
            uploads = []
            def upload(*args):
                uploads.append(1)
                reply = real_upload(*args)
                if event == "drop_upload_ack":
                    raise GatewayError("lost_upload_ack")
                return reply
            def task(source, action, args):
                if action == "register" and event == "drop_before_registration":
                    raise GatewayError("not_sent")
                reply = real_task(source, action, args)
                if action == "register" and event == "drop_after_registration":
                    raise GatewayError("lost_registration_ack")
                return reply
            patch.setattr(gateway, "task", task)
            patch.setattr(gateway, "upload", upload)
            # The final healthy tick is a liveness check even after all previous acknowledgements were lost.
            for event in [*events, "drain"]:
                if event in {"restart", "recovery_only"}:
                    pipeline = CollectorPipeline(Spool(spool.root, min_free=0), gateway, fetch,
                                                 allow_registration=event != "recovery_only")
                    pipeline.run_once()
                else:
                    pipeline = CollectorPipeline(Spool(spool.root, min_free=0), gateway, fetch)
                    try:
                        add(pipeline)
                    except GatewayError:
                        assert event in {"drop_before_registration", "drop_after_registration"}
                    pipeline.run_once()
                assert len(uploads) <= 1 and len(downloads) <= 1
                with app.state.store.db() as db:
                    server_tasks = db.execute("SELECT count(*) FROM collection_tasks").fetchone()[0]
                    assert server_tasks <= sum(spool.counts().values()) <= 1
                    receipts = db.execute("SELECT count(*) FROM collection_task_receipts").fetchone()[0]
                assert progress(app.state.store)["new_unique_images"] == receipts <= 1
            assert spool.counts() == {"done": 1} and len(uploads) == len(downloads) == receipts == 1
