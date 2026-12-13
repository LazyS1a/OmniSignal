"""Local setup and backup tools; secret values are written only to private files."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile

from .auth import password_hash
from . import backup_snapshot
from .backup_snapshot import backup
from .filesystem_paths import filesystem_path as _filesystem_path, sha256_file
from .store import Store


def _copy_private_file(source, destination):
    """Copy new files with private permissions without replacing existing paths."""
    source, destination = _filesystem_path(source), _filesystem_path(destination)
    with Path(source).open("rb") as reader:
        fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as writer:
            shutil.copyfileobj(reader,writer,1024*1024)
    return str(destination)


def initialize(root, username, role):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",username):
        raise ValueError("账号需由英文、数字、点、横线或下划线组成")
    store=Store(root)
    path=store.root/"users.json"
    users=json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    if any(user["username"]==username for user in users):
        raise ValueError("账号已存在；初始化不会覆盖已有账号")
    password=secrets.token_urlsafe(24)
    users.append({"username":username,"role":role,"password_hash":password_hash(password)})
    credential=store.root/("login-"+username+".txt")
    temporary=path.with_suffix(".tmp")
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump(users,f,ensure_ascii=False)
    temporary.replace(path)
    fd=os.open(credential,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        f.write("Omni Ad Workbench local login\nusername: "+username+"\npassword: "+password+"\n")
    return credential


RESTORED_REASON = "备份恢复后暂停新任务，保留原请求和结果供对账"


def restore(source, destination):
    source=_filesystem_path(source)
    destination=_filesystem_path(destination)
    if destination.exists():
        raise ValueError("恢复目标必须是新目录；不会覆盖运行中的数据")
    manifest_path=source/"manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size>backup_snapshot.MAX_MANIFEST_BYTES:
        raise ValueError("备份清单无效")
    def pairs(items):
        result={}
        for key,value in items:
            if key in result:
                raise ValueError("备份清单包含重复路径")
            result[key]=value
        return result
    manifest=json.loads(manifest_path.read_text(encoding="utf-8"),object_pairs_hook=pairs)
    if (not isinstance(manifest,dict) or manifest.get("schema") not in (1, backup_snapshot.SCHEMA) or not isinstance(manifest.get("files"),dict)
            or "workbench.sqlite3" not in manifest["files"] or len(manifest["files"])>backup_snapshot.MAX_FILES):
        raise ValueError("备份清单无效")
    files={}
    for name,expected in manifest["files"].items():
        if (not isinstance(name,str) or "\\" in name or ":" in name or not name
                or any(part in {"", ".", ".."} for part in name.split("/"))
                or (manifest["schema"] == backup_snapshot.SCHEMA and not backup_snapshot.managed(name))
                or not isinstance(expected,str) or not re.fullmatch(r"[0-9a-f]{64}",expected)):
            raise ValueError("备份路径或哈希无效")
        path=source.joinpath(*name.split("/"))
        for parent in (path,*path.parents):
            if parent==source.parent:
                break
            if parent.is_symlink() or (hasattr(parent,"is_junction") and parent.is_junction()):
                raise ValueError("备份不允许链接路径")
        if not path.resolve().is_relative_to(source) or not path.is_file():
            raise ValueError("备份完整性校验失败")
        if sha256_file(path)!=expected:
            raise ValueError("备份完整性校验失败")
        files[name]=expected
    destination.parent.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix=".omni-restore-",dir=destination.parent))
    try:
        for name,expected in files.items():
            path=stage.joinpath(*name.split("/"))
            if not path.resolve().is_relative_to(stage):
                raise ValueError("恢复路径越界")
            path.parent.mkdir(parents=True,exist_ok=True)
            _copy_private_file(source.joinpath(*name.split("/")),path)
            if sha256_file(path)!=expected:
                raise ValueError("备份内容在恢复过程中发生变化")
        if manifest["schema"] == backup_snapshot.SCHEMA:
            backup_snapshot.verify_references(stage, files)
        else:
            backup_snapshot.verify_spool_references(stage, files)
        store=Store(stage,recover_publications=False)
        store.recover_withdrawals(stage/"published")
        with store.db() as db:
            db.execute("DELETE FROM sessions")
            db.execute("UPDATE plans SET enabled=0,active_run=NULL,revision=revision+1")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='analysis_jobs'").fetchone():
                # A staged paid result must remain eligible for the existing Journal
                # writer. Never turn it into a terminal interruption on restore.
                db.execute("CREATE TEMP TABLE restored_journals(id TEXT PRIMARY KEY)")
                journal = stage / "analysis-journal-v1"
                db.executemany("INSERT INTO restored_journals VALUES(?)",
                               ((path.stem,) for path in journal.glob("*.json")))
                columns = {row[1] for row in db.execute("PRAGMA table_info(analysis_jobs)")}
                if {"remote_request_id", "remote_job_id"} <= columns:
                    db.execute("UPDATE analysis_jobs SET status='waiting_remote',reason=? "
                               "WHERE status='running' AND (remote_request_id IS NOT NULL OR remote_job_id IS NOT NULL) "
                               "AND id NOT IN (SELECT id FROM restored_journals)", (RESTORED_REASON,))
                db.execute("UPDATE analysis_jobs SET status='interrupted',reason=? "
                           "WHERE status IN ('queued','running') AND id NOT IN (SELECT id FROM restored_journals)",
                           (RESTORED_REASON,))
                db.execute("UPDATE assets SET document=json_set(document,'$.analysis_status','not_analyzed') "
                           "WHERE json_extract(document,'$.analysis_status')='analyzing' "
                           "AND NOT EXISTS(SELECT 1 FROM analysis_jobs j WHERE j.asset_id=assets.id "
                           "AND j.status IN ('running','waiting_remote'))")
        from .pipeline_control import PipelineControl, STAGES, read_config
        with store.db() as db:
            revision = read_config(db)['revision']
        PipelineControl(store).update(dict.fromkeys(STAGES, True), revision, "backup-restore", RESTORED_REASON)
        store.recover_runs()
        stage.rename(destination)
    finally:
        if stage.exists():
            if stage.resolve().parent!=destination.parent or not stage.name.startswith(".omni-restore-"):
                raise ValueError("恢复临时目录位置异常，未执行清理")
            shutil.rmtree(stage)
    return destination


def main():
    parser=argparse.ArgumentParser(description="Omni advertising workbench setup")
    parser.add_argument("command",choices=["init","backup","restore"])
    parser.add_argument("--root",default="data/ad-workbench")
    parser.add_argument("--username",default="admin")
    parser.add_argument("--role",choices=["viewer","operator","admin"],default="admin")
    parser.add_argument("--destination")
    args=parser.parse_args()
    if args.command=="init":
        print("账号已创建，登录信息仅保存在本机私有文件：",initialize(args.root,args.username,args.role))
    elif args.command=="backup":
        if not args.destination:
            parser.error("backup requires --destination")
        print("备份完成：",backup(args.root,args.destination))
    else:
        if not args.destination:
            parser.error("restore requires --destination")
        print("已恢复到新目录，计划全部暂停、旧会话失效：",restore(args.root,args.destination))


if __name__=="__main__":
    main()
