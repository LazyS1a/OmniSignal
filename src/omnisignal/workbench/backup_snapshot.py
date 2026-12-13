"""Consistent local backup of the workbench and its publication volume.

Copy to a private staging directory and publish only when file identities and
SQLite commit counters still describe the same cut. No model, worker, or source
is started. Spools belonging to other hosts require their own recovery point.
"""
from contextlib import ExitStack, closing
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
from urllib.parse import quote

from .filesystem_paths import filesystem_path, sha256_file

SCHEMA = 2
MAX_FILES = 50000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
SHA = r"[a-f0-9]{64}"
RUN = r"[a-f0-9]{32}"
RELEASE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
LOCAL = re.compile(
    r"workbench\.sqlite3|users\.json|images/[^/]+\.(?i:png|jpe?g|webp)"
    rf"|analysis-journal-v1/{RUN}\.json"
    rf"|collector-spool/{SHA}/(?:spool\.sqlite3|{SHA}\.(?:part|blob))"
    rf"|\.publication-process-v1/{SHA}/(?:status\.json|{RUN}/(?:request|result)\.json)"
    r"|operations/daily-pilot/(?:report|intent)-[0-9]{4}-[0-9]{2}-[0-9]{2}\.json"
)
PUBLIC = re.compile(
    rf"(?:libraries/[a-f0-9]{{24}}/)?(?:latest\.json|withdrawals/[0-9]+\.json"
    rf"|releases/{RELEASE}/(?:manifest\.json|records\.jsonl|images/.+\.(?i:png|jpe?g|webp))"
    rf"|v3/(?:latest\.json|\.history\.sqlite|(?:parts|objects)/{SHA}|releases/{RELEASE}/manifest\.json)"
    rf"|\.workbench/(?:library-target\.json|extensions/[a-f0-9]{{24}}\.json))"
)


def managed(name):
    if name.startswith("published/"):
        return bool(PUBLIC.fullmatch(name.removeprefix("published/")))
    return bool(LOCAL.fullmatch(name))


def _check_path(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("备份不允许链接路径")


def _walk(root):
    _check_path(root)
    if not root.exists():
        return
    if root.is_file():
        yield root
        return
    for path in root.iterdir():
        _check_path(path)
        if path.is_dir():
            if path.name == "staging" and path.parent.name == ".workbench":
                if any(path.iterdir()):
                    raise ValueError("存在发布候选工作区，请在发布完成或对账后备份")
                continue
            yield from _walk(path)
        else:
            yield path


def _inventory(root, published):
    entries = {}
    key_file = os.getenv("OMNISIGNAL_KNOWLEDGE_SIGNING_KEY_FILE")
    key_identity = None
    if key_file and Path(key_file).exists():
        key_stat = Path(key_file).stat()
        key_identity = (key_stat.st_dev, key_stat.st_ino)
    from .image_storage import expected_volume, checked_volume, MOUNT
    expected = expected_volume(root / "images")
    if expected is not None:
        with checked_volume(root / "images", expected):
            pass
    for parent, folders, prefix in (
        (root, ("workbench.sqlite3", "users.json", "images", "analysis-journal-v1",
                "collector-spool", ".publication-process-v1", "operations/daily-pilot"), ""),
        (root, (MOUNT,) if expected is not None else (), ""),
        (published, ("latest.json", "withdrawals", "releases", "v3", "libraries", ".workbench"), "published/"),
    ):
        _check_path(parent)
        for folder in folders:
            _check_path((parent / folder).parent)
            for path in _walk(parent / folder):
                relative = prefix + path.relative_to(parent).as_posix()
                if folder == MOUNT:
                    relative = "images/" + path.relative_to(root / MOUNT).as_posix()
                if managed(relative):
                    if relative in entries:
                        raise ValueError("图片两个目录存在同名文件，请核对后备份")
                    info = path.stat()
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("备份源必须是普通文件")
                    if (info.st_dev, info.st_ino) == key_identity:
                        raise ValueError("签名私钥位于备份数据范围，已停止备份")
                    entries[relative] = (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if "workbench.sqlite3" not in entries or len(entries) > MAX_FILES:
        raise ValueError("工作台数据库或备份文件数量无效")
    return entries


def _sqlite_reader(path):
    # Preserve extended Windows paths as encoded filenames. as_uri() would
    # turn the extended-path prefix into a rejected URI authority.
    uri = "file:" + quote(str(path), safe=":") if os.name == "nt" else path.as_uri()
    return sqlite3.connect(uri + "?mode=ro", uri=True)


def _verify_spool(root, files, name, store_db, expected):
    from .collection_tasks import confirmed_import, outcome
    from .collector_spool import MAX_IMAGE

    folder = name.rsplit("/", 1)[0]
    with closing(_sqlite_reader(root / name)) as spool:
        jobs = spool.execute("""SELECT task_id,source,state,sha,size,error FROM jobs
            WHERE state NOT IN ('done','rejected') AND
            (sha IS NOT NULL OR size IS NOT NULL OR state IN ('staged','uploading','unknown'))""")
        for task_id, source, state, sha, size, error in jobs:
            bound = expected.pop(task_id, None)
            if bound is not None and bound != (source, sha, size):
                raise ValueError("暂存任务与工作台登记的图片摘要或长度不符")
            # A contradictory receipt can also arrive before the first download.
            if state == "unknown" and error == "receipt_mismatch" and sha is None and size is None:
                continue
            if not isinstance(sha, str) or not re.fullmatch(SHA, sha) or type(size) is not int or not 0 < size <= MAX_IMAGE:
                raise ValueError("暂存任务缺少有效的图片摘要或长度")
            key = hashlib.sha256(task_id.encode()).hexdigest()
            for suffix in (".blob", ".part"):
                path = f"{folder}/{key}{suffix}"
                if files.get(path) == sha and (root / path).stat().st_size == size:
                    break
            else:
                # An upload may already have committed just before local cleanup.
                # Only the original task's authoritative receipt can replace its bytes.
                task = store_db.execute(
                    "SELECT owner_kind,source_id,plan_id,run_id,actor,byte_count FROM collection_tasks WHERE id=?", (task_id,)
                ).fetchone()
                if task and task["source_id"] == source and task["byte_count"] == size:
                    owner = {"kind": task["owner_kind"], "source_id": source, "run_id": task["run_id"], "actor": task["actor"]}
                    if owner["kind"] == "plan_run":
                        owner["plan_id"] = task["plan_id"]
                    receipt = confirmed_import(outcome(store_db, task_id, owner), task_id, source, sha)
                    if receipt:
                        asset = store_db.execute("SELECT document FROM assets WHERE id=?", (receipt["asset_id"],)).fetchone()
                        document = json.loads(asset["document"]) if asset else {}
                        if document.get("sha256") == sha and files.get("images/" + document["image_file"]) == sha:
                            continue
                raise ValueError("暂存任务缺少可恢复的图片字节或匹配的已提交回执")
        if expected:
            raise ValueError("未结束的云端图片任务缺少暂存记录")


def verify_spool_references(root, files):
    ledgers = {name for name in files if name.startswith("collector-spool/") and name.endswith("/spool.sqlite3")}
    with closing(_sqlite_reader(root / "workbench.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        expected = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_tasks'").fetchone():
            # External executor spools live on a different host. Only cloud plans
            # bind the server checkpoint to a required ledger in this snapshot.
            tasks = db.execute("""SELECT id,plan_id,source_id,image_sha,byte_count FROM collection_tasks
                WHERE owner_kind='plan_run' AND image_sha IS NOT NULL
                    AND status NOT IN ('committed','duplicate','failed','cancelled')""")
            for row in tasks:
                namespace = hashlib.sha256(row["plan_id"].encode()).hexdigest()
                name = f"collector-spool/{namespace}/spool.sqlite3"
                expected.setdefault(name, {})[row["id"]] = (row["source_id"], row["image_sha"], row["byte_count"])
        if expected.keys() - ledgers:
            raise ValueError("未结束的云端图片任务缺少暂存数据库")
        for name in ledgers:
            _verify_spool(root, files, name, db, expected.get(name, {}))


def verify_references(root, files):
    """Detect incomplete inventories even when all COPIED files hash correctly."""
    def require_hash(name, expected):
        if not isinstance(expected, str) or files.get(name) != expected:
            raise ValueError("备份引用的文件缺失、格式未支持或摘要不符")

    verify_spool_references(root, files)
    with closing(_sqlite_reader(root / "workbench.sqlite3")) as db:
        for raw, in db.execute("SELECT document FROM assets"):
            asset = json.loads(raw)
            require_hash("images/" + asset["image_file"], asset["sha256"])
            if asset.get("thumbnail_file") and "images/" + asset["thumbnail_file"] not in files:
                raise ValueError("备份引用的缩略图缺失或格式未支持")
        from omnisignal.knowledge.scope import recipient_key
        for raw, in db.execute("SELECT document FROM releases"):
            row = json.loads(raw)
            for release in row.get("targets", [row]):
                base = "published/"
                if release.get("recipient") is not None:
                    base += "libraries/" + recipient_key(release["recipient"])[:24] + "/"
                    if base + ".workbench/library-target.json" not in files:
                        raise ValueError("备份缺少接收方的发布目录标记")
                if release.get("manifest_sha256"):
                    if release.get("schema_version") == 3:
                        base += "v3/"
                    require_hash(base + "releases/" + release["version"] + "/manifest.json", release["manifest_sha256"])
                    if base + "latest.json" not in files:
                        raise ValueError("备份缺少已有发布目录的活动指针")
                if release.get("withdrawal_sha256"):
                    require_hash(base + f"withdrawals/{release['sequence']}.json", release["withdrawal_sha256"])

    from omnisignal.knowledge.release import _load
    from omnisignal.knowledge.snapshot_v3 import MAX_PART_BYTES
    for name in files:
        if not name.startswith("published/"):
            continue
        path = root / name
        folder, _, leaf = name.rpartition("/")
        if leaf == "latest.json":
            pointer = _load(path)
            require_hash(folder + "/releases/" + pointer["release_id"] + "/manifest.json", pointer["manifest_sha256"])
        elif leaf == "manifest.json":
            manifest = _load(path)
            if manifest.get("schema_version") == 3:
                base = folder.rsplit("/releases/", 1)[0]
                for part in manifest["parts"]:
                    require_hash(base + "/parts/" + part["sha256"], part["sha256"])
            else:
                for item in manifest["files"]:
                    require_hash(folder + "/" + item["path"], item["sha256"])
        elif "/v3/parts/" in name:
            require_hash(name, leaf)
            base = folder.removesuffix("/parts")
            for obj in _load(path, limit=MAX_PART_BYTES)["objects"]:
                require_hash(base + "/objects/" + obj["sha256"], obj["sha256"])
        elif "/v3/objects/" in name:
            require_hash(name, leaf)


def backup(root, destination):
    root = filesystem_path(root)
    target = filesystem_path(destination)
    published = filesystem_path(os.getenv("OMNISIGNAL_KNOWLEDGE_DIR", str(root / "published")))
    if target.exists() or target.is_relative_to(root) or target.is_relative_to(published):
        raise ValueError("备份目标必须是工作台目录之外的新目录")
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".omni-backup-", dir=target.parent))
    try:
        initial = _inventory(root, published)
        files = {}
        with ExitStack() as stack:
            databases = {}
            for name, (path, *_) in initial.items():
                if name.endswith((".sqlite3", ".history.sqlite")):
                    db = stack.enter_context(closing(_sqlite_reader(path)))
                    databases[name] = (db, db.execute("PRAGMA data_version").fetchone()[0])
            for name, (path, dev, ino, *_) in initial.items():
                out = stage / name
                out.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                with os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as writer:
                    if name not in databases:
                        with path.open("rb") as reader:
                            opened = os.fstat(reader.fileno())
                            if (opened.st_dev, opened.st_ino) != (dev, ino):
                                raise ValueError("备份期间文件身份变化")
                            shutil.copyfileobj(reader, writer, 1024 * 1024)
                if name in databases:
                    with closing(sqlite3.connect(out)) as dest:
                        databases[name][0].backup(dest)
                        dest.execute("PRAGMA journal_mode=DELETE")
                files[name] = sha256_file(out)
            if (_inventory(root, published) != initial or
                    any(db.execute("PRAGMA data_version").fetchone()[0] != version for db, version in databases.values())):
                raise ValueError("备份期间数据变化，请在本机写入稳定后重试")
        verify_references(stage, files)
        manifest = json.dumps({"schema": SCHEMA, "files": files, "publication_directory": "published",
                               "scope": "local_workbench_and_publication_volume"},
                              sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(manifest) > MAX_MANIFEST_BYTES:
            raise ValueError("备份清单超过可恢复上限")
        (stage / "manifest.json").write_bytes(manifest)
        stage.rename(target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return target
