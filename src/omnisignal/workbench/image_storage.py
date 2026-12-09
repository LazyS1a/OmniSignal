"""Resolve the original and thumbnail without changing stored filenames or URLs."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import uuid

from omnisignal.knowledge.resource_control import ResourceBlocked

VOLUME_ENV = "OMNISIGNAL_WORKBENCH_IMAGE_VOLUME_UUID"
MOUNT = "images-data"
MARKER = ".omnisignal-image-volume"


def _unavailable():
    return ResourceBlocked("image_data_volume_unavailable")


def expected_volume(legacy):
    value = os.getenv(VOLUME_ENV)
    policy = legacy.parent / "operations" / "image-volume-uuid"
    try:
        if policy.exists():
            saved = policy.read_text("ascii").strip()
            if value is not None and value != saved:
                raise _unavailable()
            value = saved
        if value is not None and str(uuid.UUID(value)) != value:
            raise _unavailable()
    except (ValueError, OSError) as error:
        raise _unavailable() from error
    return value


@contextmanager
def checked_volume(legacy, expected):
    # Pin the directory through the write and verify the mount and the device
    # of the opened fd. A concurrent detach must never redirect a write.
    path = legacy.parent / MOUNT
    if not Path("/proc/self/mountinfo").is_file():
        raise _unavailable()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise _unavailable() from error
    try:
        pinned = Path("/proc/self/fd") / str(fd)
        device = os.fstat(fd).st_dev
        identity = f"{os.major(device)}:{os.minor(device)}"
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
        if device == legacy.stat().st_dev or not any(
            row[2] == identity and row[4] == str(path) for row in map(str.split, lines)
        ):
            raise _unavailable()
        marker = pinned / MARKER
        if marker.is_symlink() or marker.read_text("ascii").strip() != expected:
            raise _unavailable()
        yield pinned
    except OSError as error:
        raise _unavailable() from error
    finally:
        os.close(fd)


def _file_at(directory, name):
    from .store import Conflict
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name or "\\" in name:
        raise Conflict("素材图片路径无效")
    path = directory / name
    if path.is_symlink() or path.is_junction():
        raise Conflict("素材图片路径无效")
    return path


def image_path(legacy, name):
    if legacy.is_symlink() or legacy.is_junction():
        from .store import Conflict
        raise Conflict("素材图片目录无效")
    path = _file_at(legacy, name)
    if path.is_file():
        return path
    expected = expected_volume(legacy)
    if expected is not None:
        with checked_volume(legacy, expected) as volume:
            _file_at(volume, name)
        return legacy.parent / MOUNT / name
    return path


def verify_original(path, expected_sha, expected_size):
    """A successful import must refer to the bytes that readers will open."""
    from .store import Conflict
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_size == expected_size
                    and hashlib.file_digest(stream, "sha256").hexdigest() == expected_sha):
                return
    except OSError as exc:
        raise Conflict("stored_original_unreadable") from exc
    raise Conflict("stored_original_sha_mismatch")


def _put(directory, name, content, expected_sha=None):
    path = _file_at(directory, name)
    if path.is_file():
        if expected_sha is not None:
            verify_original(path, expected_sha, len(content))
        return
    temporary = path.with_name(uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_pair(legacy, original, content, thumb, thumbnail):
    # The caller names originals from the SHA of the verified incoming bytes.
    sha = Path(original).stem
    expected = expected_volume(legacy)
    if expected is None:
        _put(legacy, original, content, sha)
        _put(legacy, thumb, thumbnail)
        return
    with checked_volume(legacy, expected) as volume:
        legacy_original = _file_at(legacy, original)
        if legacy_original.is_file():
            verify_original(legacy_original, sha, len(content))
        else:
            _put(volume, original, content, sha)
        if not _file_at(legacy, thumb).is_file():
            _put(volume, thumb, thumbnail)
        _sync_directory(volume)
