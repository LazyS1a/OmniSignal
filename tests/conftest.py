"""Deterministic host observations for offline business tests.

Memory-pressure policy tests replace this observation themselves. Real cgroup
admission is validated separately in the isolated Linux acceptance process;
opening another desktop app must not change a quota or publication unit test.
"""
import pytest


@pytest.fixture(autouse=True)
def synthetic_resource_observation(monkeypatch):
    from omnisignal.knowledge import resource_control
    mib = 1024 * 1024
    monkeypatch.setattr(resource_control, '_memory',
                        lambda: (4096 * mib, 256 * mib, 3840 * mib, 'synthetic_test'))
