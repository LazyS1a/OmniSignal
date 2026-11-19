"""Real signed publication and dual-worker SQLite integration, offline fixtures."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from omnisignal.knowledge.release import read_latest, verify_release
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench import publishing
from omnisignal.workbench.store import Conflict
from test_analysis_concurrency_review import Calls, IsolatedProvider, execute, queue
from test_workbench_auto_editorial import asset
from test_workbench_reviewed_analysis import setup, approve_reference


@pytest.mark.parametrize("mutate_after_sign", [False, True])
def test_signed_preparation_does_not_block_analysis_commits_or_lose_results(setup, monkeypatch, mutate_after_sign):
    store, publication_asset, signing_key = setup
    approved = approve_reference(store, publication_asset, allow_export=True)
    calls = Calls(hold=True)
    analysis = AnalysisService(store, IsolatedProvider(calls), worker_count=2)
    jobs = queue(analysis, [asset(store, n, analysis="allowed") for n in (10, 11)])
    prepared = threading.Event()
    release_publication = threading.Event()
    original = publishing.publish_assets

    def hold_prepared(*args, **kwargs):
        result = original(*args, **kwargs)  # Real image staging and Ed25519 signature.
        prepared.set()
        assert release_publication.wait(20), "fixture publication not released"
        return result

    monkeypatch.setattr(publishing, "publish_assets", hold_prepared)
    with ThreadPoolExecutor(max_workers=3) as pool:
        publication_future = pool.submit(publishing.publish_store_assets, store, [approved["id"]], "fixture-publisher")
        try:
            assert prepared.wait(8)
            assert read_latest(store.root / "published") is None
            futures = [pool.submit(execute, analysis) for _ in range(2)]
            try:
                assert calls.two.wait(5), "publication preparation blocked model overlap"
            finally:
                calls.release.set()
            results = [future.result(timeout=10) for future in futures]
            assert all(result["status"] == "completed" for result in results)
            assert {result["id"] for result in results} == {job["id"] for job in jobs}
            assert len(set(calls.calls)) == len(calls.calls) == 2
            assert calls.peak == 2
            assert analysis.configuration()["used"] == 2
            assert analysis.journal.pending() == []
            assert not publication_future.done(), "publication was not held during commits"
            with store.db() as db:
                for job in jobs:
                    for action in ("analysis_completed", "analysis_runtime"):
                        entries = [json.loads(row[0]) for row in db.execute(
                            "SELECT details FROM audit WHERE action=?", (action,))]
                        assert sum(entry.get("job_id") == job["id"] for entry in entries) == 1
            if mutate_after_sign:
                store.review(approved["id"], {"expected_revision": approved["revision"],
                             "description": "Fixture editorial change after signing"}, "fixture-reviewer", "operator")
        finally:
            calls.release.set()
            release_publication.set()
        if mutate_after_sign:
            with pytest.raises(Conflict):
                publication_future.result(timeout=10)
            assert read_latest(store.root / "published") is None
        else:
            publication = publication_future.result(timeout=10)
            assert publication["status"] == "published"
            manifest, records = verify_release(store.root / "published" / "releases" / publication["version"],
                                               {"synthetic-key": signing_key.public_key()})
            assert len(records) == 1 and records[0]["case"]["case_id"] == approved["id"]
    for job in jobs:
        saved = next(result for result in analysis.jobs() if result["id"] == job["id"])
        assert saved["status"] == "completed" and saved["suggestion"] is not None
    assert analysis.configuration()["used"] == 2
    assert analysis.journal.pending() == []
