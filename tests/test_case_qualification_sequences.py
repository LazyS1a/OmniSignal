"""Crash, replay and role changes using the real isolated qualification ledger."""
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings, strategies as st

from omnisignal.workbench import case_qualification, project_cases
from test_case_qualification import AT, events, link, publish, setup


@given(st.lists(st.sampled_from(["remove", "restore", "recheck", "rollback"]), max_size=8))
@settings(max_examples=8, deadline=None)
def test_qualification_event_sequences(actions):
    with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patch:
        fixture = setup.__wrapped__(Path(directory), patch)
        store, asset, root, _ = fixture
        case = link(store, asset)
        def tick():
            case_qualification.recheck_next(store, publication_root=root)
        tick()
        assert not events(store, case).count("first_qualified")
        publish(fixture)
        tick()
        role = "hero"
        for action in ["remove", "rollback", "restore", *actions, "recheck"]:
            if action != "recheck":
                new_role = "unknown" if action == "remove" else "hero"
                with store.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    revision = project_cases.get_case(db, case["id"])["revision"]
                    project_cases.set_roles(db, case["id"], revision, {asset["id"]: new_role}, at=AT)
                    if action == "rollback":
                        db.rollback()
                    else:
                        role = new_role
            tick()
            with store.db() as db:
                current = case_qualification.state(db, case["id"], store=store, publication_root=root)
            assert current["qualified"] == (role == "hero")
            assert events(store, case).count("first_qualified") == 1
