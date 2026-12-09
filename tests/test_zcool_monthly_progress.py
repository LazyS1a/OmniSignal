"""Monthly index and project progress across executor restarts (offline fixtures)."""
import json
from types import SimpleNamespace

from test_project_quarantine import GOOD, Reader, enable, env, state
from test_source_agent_v22 import Client, agent
from omnisignal.workbench import collector_spool
from omnisignal.workbench.automatic_sources import PublicReader


def shard(month):
    return f"https://www.zcool.com.cn/sitemap_works_2026_{month:02d}.xml"


def project(month):
    return f"https://www.zcool.com.cn/work/Zproj{month}.html"


def test_legacy_cursor_catches_up_then_continues_archive_across_restarts():
    pages = {shard(month): [project(month)] for month in (9, 10, 11, 12)}
    index = "https://www.zcool.com.cn/sitemap.xml"
    pages[index] = [shard(12), shard(9), shard(10), shard(11)]
    reader = SimpleNamespace(source="zcool", xml=pages.__getitem__)
    cursor = {"version": 1, "seen": [], "shard": shard(10), "anchor": project(10)}
    visited = []
    for _ in range(12):
        for entry in PublicReader._projects(reader, cursor):
            visited.append(entry["source_url"])
            cursor["anchor"] = entry["source_url"]
        cursor = agent.cursor_state(json.loads(json.dumps(agent.compact_cursor(cursor))))

    assert visited == [project(11), project(12), project(9)]
    assert cursor["shard"] == shard(9)


def test_pending_project_finishes_before_new_month_and_no_archive_wrap():
    pages = {"https://www.zcool.com.cn/sitemap.xml": [shard(12), shard(11)],
             shard(12): [project(12)], shard(11): [project(11)]}
    reader = SimpleNamespace(source="zcool", xml=pages.__getitem__)
    cursor = {"shard": shard(11), "anchor": project(11), "pending_url": project(11)}
    assert PublicReader._projects(reader, cursor) == [{"source_url": project(11)}]
    assert cursor["shard"] == shard(11)
    del cursor["pending_url"]
    assert PublicReader._projects(reader, cursor) == []
    assert PublicReader._projects(reader, cursor) == [{"source_url": project(12)}]
    cursor["anchor"] = project(12)
    for _ in range(3):
        assert PublicReader._projects(reader, cursor) == []
        assert cursor["shard"] == shard(12)


def test_known_project_in_new_month_advances_without_new_receipt(env, tmp_path, monkeypatch):
    # Isolate the synthetic spool from whatever free space the test host has.
    from functools import partial
    monkeypatch.setattr(collector_spool, "Spool", partial(collector_spool.Spool, min_free=0))
    index = [shard(11)]
    class MonthlyReader(Reader):
        def projects(self, cursor):
            self.touch()
            pages = {"https://www.zcool.com.cn/sitemap.xml": index,
                     shard(11): [GOOD], shard(12): [GOOD]}
            return PublicReader._projects(SimpleNamespace(source="zcool", xml=pages.__getitem__), cursor)

    def run():
        enable(env[1])
        return agent.run_source(Client(env[1]), "zcool", mode="v22", max_images=5,
                                spool_path=tmp_path / "spool", reader_factory=MonthlyReader)

    assert run()["server_run"]["ingested"] == 1
    index.insert(0, shard(12))
    assert not run()["receipts"]
    assert state(env)["cursor"]["shard"] == shard(12)
    assert not run()["receipts"]
    assert state(env)["cursor"]["anchor"] == GOOD
