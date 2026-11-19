"""Opt-in, bounded Linux publication decoding; no network or durable state.

This bounds each decoder, not all analysis allocations in the application.
The headroom check is conservative but is not a container-wide reservation.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock

ENV = 'OMNISIGNAL_ISOLATED_PUBLICATION_DECODE'
ADDRESS_LIMIT = 256 * 1024 * 1024
HEADROOM_MARGIN = 128 * 1024 * 1024
_DECODE_LOCK = Lock()

WORKER = r'''
import resource,sys
resource.setrlimit(resource.RLIMIT_AS,(int(sys.argv[1]),int(sys.argv[1])))
resource.setrlimit(resource.RLIMIT_CPU,(10,10))
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
import io,json,warnings
from PIL import Image,ImageFile
ImageFile.LOAD_TRUNCATED_IMAGES=False
try:
 data=sys.stdin.buffer.read(int(sys.argv[2])+1)
 if not 0<len(data)<=int(sys.argv[2]):raise ValueError()
 with warnings.catch_warnings():
  warnings.simplefilter('error',Image.DecompressionBombWarning)
  with Image.open(io.BytesIO(data)) as im:
   if im.format not in ('PNG','JPEG','WEBP') or im.width*im.height>int(sys.argv[3]):raise ValueError()
   result={'mime':{'PNG':'image/png','JPEG':'image/jpeg','WEBP':'image/webp'}[im.format],'width':im.width,'height':im.height,'frames':getattr(im,'n_frames',1)}
   im.verify()
  with Image.open(io.BytesIO(data)) as im:im.load()
 print(json.dumps(result))
except MemoryError:
 sys.exit(71)
except Exception:
 sys.exit(72)
'''


def enabled():
    return os.getenv(ENV, 'false').lower() in ('true', '1')


def _headroom():
    """Fail closed when a finite cgroup-v2 budget cannot be established."""
    root = Path('/sys/fs/cgroup')
    try:
        maximum = int((root/'memory.max').read_text().strip())
        current = int((root/'memory.current').read_text().strip())
        return maximum-current >= ADDRESS_LIMIT+HEADROOM_MARGIN
    except (OSError, ValueError):
        return False


def descriptor(data, max_bytes, max_pixels, *, root=None):
    # Callers with a workbench root share admission with import and analysis.
    # Legacy standalone callers retain the existing opt-in decoder boundary.
    from .resource_control import image_slot, ResourceBlocked, current_root
    root = root if root is not None else current_root()
    if root is not None:
        from .release import KnowledgeError
        try:
            with image_slot(root, 'release'):
                return _local_descriptor(data, max_bytes, max_pixels)
        except ResourceBlocked:
            raise KnowledgeError('image validation resource_blocked') from None
    return _local_descriptor(data, max_bytes, max_pixels)


def _local_descriptor(data, max_bytes, max_pixels):
    # At most one publication decoder per process; this does not reserve memory
    # for analysis workers, hence the feature remains explicitly opt-in.
    from .release import KnowledgeError
    if not _DECODE_LOCK.acquire(blocking=False):
        raise KnowledgeError('image validation resource_blocked')
    try:
        return _descriptor(data, max_bytes, max_pixels)
    finally:
        _DECODE_LOCK.release()


def _descriptor(data, max_bytes, max_pixels):
    from .release import KnowledgeError
    if sys.platform != 'linux' or not _headroom():
        raise KnowledgeError('image validation resource_blocked')
    if not 0 < len(data) <= max_bytes:
        raise KnowledgeError('image size limit')
    # Child receives no provider configuration or credentials. No image payload
    # on argv, no temp files, no unbounded process lifetime, no stderr leakage.
    env = {key: os.environ[key] for key in ('PATH','PYTHONPATH','LANG') if key in os.environ}
    try:
        proc = subprocess.run([sys.executable, '-c', WORKER, str(ADDRESS_LIMIT), str(max_bytes), str(max_pixels)],
                              input=data, capture_output=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise KnowledgeError('image validation resource_blocked') from None
    if proc.returncode != 0:
        if proc.returncode == 72:
            raise KnowledgeError('image decode failed')
        raise KnowledgeError('image validation resource_blocked')
    try:
        result = json.loads(proc.stdout)
        assert set(result) == {'mime','width','height','frames'}
        assert result['mime'] in ('image/png','image/jpeg','image/webp')
        assert all(type(result[k]) is int and result[k] > 0 for k in ('width','height','frames'))
        assert result['width']*result['height'] <= max_pixels
        return result
    except (ValueError, TypeError, AssertionError):
        raise KnowledgeError('image decode failed') from None
