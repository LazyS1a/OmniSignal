"""Run one existing source worker against a provisioned data-volume ledger."""
import os
from pathlib import Path
import sys

if len(sys.argv) != 2 or sys.argv[1] not in ("huaban", "behance", "zcool"):
    sys.exit("expected one configured source")
source = sys.argv[1]
state = Path("/state")
spool = state / "spool"
marker = state / ".omni-source"
expected = os.environ["OMNI_VOLUME_UUID"] + "/" + source
if (not state.is_mount() or state.stat().st_dev == Path("/").stat().st_dev
        or not marker.is_file() or marker.is_symlink() or marker.read_text().strip() != expected
        or spool.is_symlink() or not (spool / "spool.sqlite3").is_file()
        or (spool / "spool.sqlite3").is_symlink()
        or spool.stat().st_dev != state.stat().st_dev):
    sys.exit("source_volume_or_migrated_ledger_unavailable")
os.umask(0o077)
os.execv(sys.executable, [sys.executable, "-B", "/app/scripts/workbench_source_agent.py",
         "--sources", source, "--mode", "v22", "--continuous-v22", "--max-images", "20",
         "--base", os.environ["OMNI_BASE"], "--credentials", "/run/secrets/workbench-login",
         "--spool", str(spool)])
