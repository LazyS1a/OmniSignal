"""Ephemeral loopback server for the desktop integration test; never use an existing database."""

from dataclasses import replace
import json
import os
from pathlib import Path
import socket

import uvicorn

from omnisignal.workbench.app import create_app
from omnisignal.workbench.auth import password_hash
from omnisignal.workbench.emergence.model import Config
from test_emergence import fixture_system, generate

root = Path(os.environ["SMOKE_ROOT"])
assert not list(root.iterdir())
os.environ.update(
    OMNISIGNAL_WORKBENCH_MODEL_API_KEY="",
    OMNISIGNAL_WORKBENCH_WORKER="false",
    OMNISIGNAL_WORKBENCH_MODEL_DAILY_REQUEST_LIMIT="20",
    OMNISIGNAL_EMERGENCE_MODE="off",
    OMNISIGNAL_EMERGENCE_DESKTOP_READ="true",
    OMNISIGNAL_EMERGENCE_AGENT_READ="false",
    OMNISIGNAL_WORKBENCH_USERS_FILE=str(root / "users.json"),
    OMNISIGNAL_WORKBENCH_SECURE_COOKIE="false",
)
(root / "users.json").write_text(
    json.dumps(
        [
            {
                "username": "designer",
                "password_hash": password_hash(os.environ["SMOKE_PASSWORD"]),
                "role": "operator",
            }
        ]
    )
)
# Same synthetic host observation as tests/conftest.py, including on macOS.
from omnisignal.knowledge import resource_control

mib = 1024 * 1024
resource_control._memory = lambda: (4096 * mib, 256 * mib, 3840 * mib, "synthetic_test")
app = create_app(root, start_worker=False, frontend=os.environ["SMOKE_FRONTEND"])
system = fixture_system(app.state.store, replace(Config.load(), lane="live", daily=1))
system[2].batch["question"] = {
    "ref": "o1.1", "text": "遮住主色以后还能分辨口味吗？", "missing": "只露出容器轮廓的货架图",
}
generate(system)
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1], flush=True)
uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])
