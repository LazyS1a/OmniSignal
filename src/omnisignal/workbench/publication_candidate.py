"""Private signed candidates; no public pointer is changed during preparation."""
from contextlib import contextmanager, ExitStack, closing
from pathlib import Path
import os
import shutil
import sqlite3
import tempfile
from omnisignal.knowledge.release import _lock, _require, _file
from omnisignal.knowledge import snapshot_v3


def _inventory(root):
    result = {}
    if not root.exists(): return result
    for directory, children, files in os.walk(root, topdown=True, followlinks=False):
        parent = Path(directory)
        children[:] = [name for name in children if not name.startswith('.')
                       and not (parent == root and name == 'libraries')]
        for name in children:
            _require(not (parent / name).is_symlink(), 'publication root contains symlink')
        for name in files:
            if name.startswith('.'):
                continue
            path = parent / name
            _require(not path.is_symlink(), 'publication root contains symlink')
            stat = path.stat()
            result[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return result


@contextmanager
def publication_locks(root):
    # The nonblocking protocol locks preserve compatibility with CLI publishers.
    with ExitStack() as stack:
        stack.enter_context(_lock(root / '.workbench'))
        stack.enter_context(_lock(root))
        stack.enter_context(_lock(snapshot_v3.storage(root)))
        yield


@contextmanager
def candidate_root(root):
    root = Path(root)
    staging = _file(root, '.workbench/staging')
    staging.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt' and not str(staging).startswith('\\\\?\\'):
        staging = Path('\\\\?\\' + str(staging.resolve()))
    with tempfile.TemporaryDirectory(prefix='candidate-', dir=staging) as temporary:
        shadow = Path(temporary) / 'root'
        shadow.mkdir()
        with publication_locks(root):
            baseline = _inventory(root)
            for name in baseline:
                source, target = root / name, shadow / name
                target.parent.mkdir(parents=True, exist_ok=True)
                # Immutable content can share disk blocks. Mutable pointers and
                # target metadata must be independent of the live namespace.
                if name.endswith('latest.json') or name.endswith('library.json'):
                    shutil.copy2(source, target)
                else:
                    try: os.link(source, target)
                    except OSError: shutil.copy2(source, target)
            history = _file(snapshot_v3.storage(root), '.history.sqlite')
            if history.exists():
                destination = _file(snapshot_v3.storage(shadow), '.history.sqlite')
                destination.parent.mkdir(parents=True, exist_ok=True)
                # A coherent SQLite backup, never a raw copy/hardlink of a live
                # database. Existing manifest hashes are still checked by v3.
                with closing(sqlite3.connect(history.as_uri() + '?mode=ro', uri=True)) as source_db:
                    with closing(sqlite3.connect(destination)) as destination_db:
                        source_db.backup(destination_db)
        yield shadow, baseline


class CandidateActivation:
    def __init__(self, root, shadow, baseline):
        self.root, self.shadow, self.baseline = Path(root), Path(shadow), baseline
        candidate = _inventory(self.shadow)
        self.new_files = sorted((name for name in candidate if name not in baseline), key=lambda name: name.endswith('manifest.json'))
        self.pointers = [name for name in ('latest.json', 'v3/latest.json') if name in candidate and (name not in baseline or (self.shadow / name).read_bytes() != (self.root / name).read_bytes())]
        self.previous = {name: (self.root / name).read_bytes() if (self.root / name).exists() else None for name in self.pointers}
        self.wanted = {name: (self.shadow / name).read_bytes() for name in self.pointers}
        self.changed = []

    def validate(self):
        _require(_inventory(self.root) == self.baseline, 'publication baseline changed; prepare again')

    def activate(self):
        # Prepared immutable bytes move on the same volume, never recopied while
        # the editorial database writer is held. Pointer changes happen last.
        releases = set()
        for name in self.new_files:
            parts = Path(name).parts
            offset = 1 if parts[0] == 'v3' else 0
            if len(parts) > offset + 2 and parts[offset] == 'releases':
                releases.add('/'.join(parts[:offset + 2]))
        for name in self.new_files:
            if name in self.pointers or any(name.startswith(directory + '/') for directory in releases):
                continue
            destination = _file(self.root, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            _require(not destination.exists(), 'publication target appeared')
            os.replace(self.shadow / name, destination)
        # A legacy release contains many images: expose the entire prepared
        # directory atomically, never an incomplete manifest/image inventory.
        for directory in sorted(releases):
            destination = _file(self.root, directory)
            destination.parent.mkdir(parents=True, exist_ok=True)
            _require(not destination.exists(), 'publication target appeared')
            os.replace(self.shadow / directory, destination)
        history = _file(snapshot_v3.storage(self.shadow), '.history.sqlite')
        if history.exists():
            destination = _file(snapshot_v3.storage(self.root), '.history.sqlite')
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Cache follows complete immutable manifests. Keeping it after a
            # pointer rollback is valid: signed-but-uncommitted releases exist.
            os.replace(history, destination)
        for name in self.pointers:
            destination = _file(self.root, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.shadow / name, destination)
            self.changed.append(name)

    def rollback_pointers(self):
        # Immutable signatures retain the established crash-recovery contract.
        # They are never presented as the active catalog after a failed commit.
        for name in reversed(self.changed):
            target = self.root / name
            if not target.exists() or target.read_bytes() != self.wanted[name]:
                continue  # Never roll back a pointer another publisher advanced.
            previous = self.previous[name]
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                fd, temporary = tempfile.mkstemp(prefix='.pointer-', dir=target.parent)
                with os.fdopen(fd, 'wb') as out: out.write(previous)
                os.replace(temporary, target)
