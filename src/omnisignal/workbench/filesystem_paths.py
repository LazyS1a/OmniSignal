"""Local filesystem paths for readers and writers with deep directory trees."""
import hashlib
import os
from pathlib import Path


def sha256_file(path: Path) -> str:
    """Hash file bytes without allocating a buffer the size of the file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def filesystem_path(value):
    """Resolve a local I/O root; keep generated child paths usable on Windows."""
    path = os.path.abspath(os.fspath(value))
    if os.name == "nt" and not path.startswith("\\\\?\\"):
        if path.startswith("\\\\.\\"):
            raise ValueError("unsupported filesystem device path")
        path = "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
    return Path(path).resolve()
