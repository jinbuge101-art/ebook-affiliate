"""离线恢复演练。只读收据和备份，绝不接受业务库作为恢复目标。"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile

APP_VERSION = "1.0.3"
# 仅固定的业务列允许分组或求和，其他表只统计行数，不导出身份、密钥或审计内容。
# 每个分组依次为状态、行数和列出的各金额列合计，金额单位为分。
MAPPING = {
    "orders": ["status", "amount_cents"],
    "order_events": ["kind", "amount_cents"],
    "conversions": ["status", "amount_cents"],
    "commissions": ["status", "amount_cents", "reserved_cents", "paid_cents"],
    "payouts": ["status", "amount_cents"],
    "payout_allocations": [None, "amount_cents"],
    "payout_dispatch": ["status"],
    "pay_confirm": [None, "amount_cents"],
    "refund_events": ["status", "amount_cents"],
    "refund_receivable": ["status", "due_cents"],
}
MAPPING_SHA = hashlib.sha256(json.dumps(MAPPING, sort_keys=True).encode()).hexdigest()


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(262144), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_name(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]*", name)
            or name in {"manifest.json", "receipt.json"} or name.endswith(("-wal", "-shm", "-journal"))):
        raise ValueError("无效的数据库文件名")
    return name


def report(path):
    """仅核验已关库的独立快照。immutable 不读取目录中残留的 WAL。"""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size < 512:
        raise ValueError("缺失或无效快照")
    uri = path.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
    groups = {}
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("integrity_check 失败")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("foreign_key_check 失败")
        schema_version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = db.execute("""SELECT name FROM sqlite_schema WHERE type='table'
                               AND name NOT GLOB 'sqlite_*' ORDER BY name""").fetchall()
        for name, in tables:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("无效的表名")
            state, *amounts = MAPPING.get(name, [None])
            cols = {r[0] for r in db.execute("SELECT name FROM pragma_table_info(?)", (name,))}
            if not (set(amounts + [state]) - {None}) <= cols:
                raise ValueError("字段映射不完整")
            if "currency" in cols and amounts and db.execute(
                    f"""SELECT 1 FROM "{name}" WHERE currency IS NOT 'CNY' LIMIT 1""").fetchone():
                raise ValueError("不支持混合币种")
            for col in amounts:
                if db.execute(f"""SELECT 1 FROM "{name}" WHERE typeof({col})!='integer' LIMIT 1""").fetchone():
                    raise ValueError("金额须为整数分")
            sums = "".join(f",sum({col})" for col in amounts)
            sql = f"""SELECT {state or 'NULL'},count(*){sums} FROM "{name}" GROUP BY 1 ORDER BY 1"""
            groups[name] = [list(r) for r in db.execute(sql)]
            if state and any(not isinstance(r[0], str) or not re.fullmatch("[a-z_]{1,32}", r[0])
                             for r in groups[name]):
                raise ValueError("状态值不符合枚举格式")
    return {"sha256": digest(path), "size": path.stat().st_size, "integrity": "ok",
            "foreign_keys": "ok", "user_version": schema_version, "groups": groups}


def receipt(manifest, sha):
    return {**{k: manifest[k] for k in ("snapshot_started_utc", "app_version", "mapping_sha256",
                                       "key_version")}, "receipt_sha256": sha}


def verify(path, trusted_sha=None):
    """本地校验可用同目录回执，正式演练必须从独立登记簿提供摘要。"""
    root = Path(path)
    if root.is_file():
        root = root.parent
    header = root / "manifest.json"
    proof = root / "receipt.json"
    if header.is_symlink() or proof.is_symlink():
        raise ValueError("禁止链接清单")
    raw = header.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if trusted_sha is not None and sha != trusted_sha:
        raise ValueError("独立登记摘要不符")
    manifest = json.loads(raw)
    if (manifest["format"] != 2 or manifest["mapping"] != MAPPING
            or manifest["mapping_sha256"] != MAPPING_SHA or manifest["app_version"] != APP_VERSION
            or not manifest["files"] or not isinstance(manifest["files"], list)
            or json.loads(proof.read_bytes()) != receipt(manifest, sha)):
        raise ValueError("映射、版本或本地回执不符")
    seen = {"manifest.json", "receipt.json"}
    for item in manifest["files"]:
        name = safe_name(item["backup"])
        if name != item["source"] or name in seen:
            raise ValueError("重复或不一致的数据库名")
        seen.add(name)
        if item != {"source": name, "backup": name, **report(root / name)}:
            raise ValueError("快照摘要、行数或金额不符")
    if seen != {p.name for p in root.iterdir()}:
        raise ValueError("存在未登记的文件或数据库旁文件")
    return {**manifest, "receipt_sha256": sha}


def drill(root, trusted_sha):
    """同一批所有数据库分别恢复至全新私有目录，重新计算行数和金额。"""
    manifest = verify(root, trusted_sha)
    result = {}
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        for item in manifest["files"]:
            name = item["backup"]
            dst = Path(tmp) / name
            shutil.copyfile(Path(root) / name, dst)
            restored = report(dst)
            if any(item[k] != v for k, v in restored.items()):
                raise ValueError("恢复内容不符")
            result[name] = restored["groups"]
    return result


def _is_mount(path):
    """Windows 未实现 Path.is_mount，退回 os.path.ismount。"""
    try:
        return Path(path).is_mount()
    except NotImplementedError:
        return os.path.ismount(str(path))


def _require_recipients(path):
    """age 的接收方文件内容写错时，age 会立刻退出，Python 侧只看到管道断裂抛
    BrokenPipeError，运维根本不知道是文件内容不对——最常见的错法是直接把
    age-keygen 的 stderr 存成 recipients 文件（里面是 "Public key: age1..."
    这种带前缀的行，age 认不了）。

    只在「文件读得到」时判内容。**文件不存在要放过去**，让 age 自己报
    ——seal 的调用方里有测试专门用假 age 二进制跑闭环（不读该文件），
    也有测试断言 age 缺失时抛 FileNotFoundError，抢在这里改异常类型是倒退。
    """
    try:
        text = Path(path).read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    ok = lambda ln: (ln.startswith(("age1", "ssh-rsa ", "ssh-ed25519 ", "<", "->"))
                     or ln.startswith("-----"))
    if not lines or not all(ok(ln) for ln in lines):
        raise ValueError("接收方文件不是 age 公钥。正确生成法："
                         "age-keygen -o identity.txt; "
                         "age-keygen -y identity.txt > recipients.txt")


def seal(root, trusted_sha, recipients, remote):
    """age CLI 接口。密文挂载点回读比对后才返回可供独立登记的摘要。"""
    if not _is_mount(remote):
        raise ValueError("异地挂载点不存在")
    _require_recipients(recipients)
    manifest = verify(root, trusted_sha)
    if manifest["key_version"] == "unregistered":
        raise ValueError("请先登记密钥版本")
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        encrypted = Path(tmp) / "copy.age"
        staged = Path(tmp) / "copy.zip"
        # Windows 的匿名管道不可 seek，zipfile 无法安全写中央目录；先落临时盘再喂管道。
        with zipfile.ZipFile(staged, "w") as archive:
            for name in ["manifest.json", "receipt.json"] + [i["backup"] for i in manifest["files"]]:
                archive.write(root / name, name)
        with subprocess.Popen(["age", "-R", str(recipients), "-o", str(encrypted)],
                              stdin=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                with staged.open("rb") as src, proc.stdin:
                    shutil.copyfileobj(src, proc.stdin)
            except BrokenPipeError:
                # age 收到数据前就退了；真实原因在它的 stderr 里，别拿管道异常交差
                why = (proc.stderr.read().decode("utf-8", "replace") if proc.stderr else "")[:200]
                proc.wait()
                raise ValueError("age 加密失败：%s" % (why or "接收方文件或 age 二进制有问题")) from None
        if proc.returncode:
            raise ValueError("age 加密失败")
        sha = digest(encrypted)
        target = remote / (sha + ".age")
        with encrypted.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        if digest(target) != sha:
            raise ValueError("异地回读摘要不符")
        return {**receipt(manifest, trusted_sha), "age_sha256": sha}


def drill_age(path, trusted_sha, identity, age_sha):
    if digest(path) != age_sha:
        raise ValueError("密文回执不符")
    if identity.is_symlink() or not identity.is_file():
        raise ValueError("解密身份文件须为普通文件")
    if os.name == "posix" and identity.stat().st_mode & 0o777 != 0o600:
        raise ValueError("解密身份文件须为 0600")
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        out = Path(tmp) / "archive.zip"
        subprocess.run(["age", "-d", "-i", str(identity), "-o", str(out), str(path)], check=True)
        dbs = Path(tmp) / "dbs"
        dbs.mkdir(mode=0o700)
        with zipfile.ZipFile(out) as archive:
            for entry in archive.infolist():
                if entry.filename not in {"manifest.json", "receipt.json"}:
                    safe_name(entry.filename)
                with archive.open(entry) as src, (dbs / entry.filename).open("xb") as dst:
                    shutil.copyfileobj(src, dst)
        return drill(dbs, trusted_sha)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("--dest", required=True, type=Path)
    backup.add_argument("--key-version", required=True)
    backup.add_argument("databases", nargs="+")
    for command in ("drill", "seal", "drill-age"):
        sub = commands.add_parser(command)
        sub.add_argument("path", type=Path)
        sub.add_argument("--sha256", required=True)
        if command == "seal":
            sub.add_argument("--recipients", type=Path, required=True)
            sub.add_argument("--remote", type=Path, required=True)
        elif command == "drill-age":
            sub.add_argument("--identity", type=Path, required=True)
            sub.add_argument("--age-sha256", required=True)
    args = p.parse_args()
    try:
        if args.command == "backup":
            from admin_ops import backup_databases
            ok, message, man = backup_databases(args.databases, args.dest, key_version=args.key_version)
            if not ok:
                raise ValueError(message)
            result = {**receipt(man, man["receipt_sha256"]), "dir": man["dir"]}
        elif args.command == "seal":
            result = seal(args.path, args.sha256, args.recipients, args.remote)
        elif args.command == "drill-age":
            result = drill_age(args.path, args.sha256, args.identity, args.age_sha256)
        else:
            result = drill(args.path, args.sha256)
        print(json.dumps({"ok": True, "result": result}, sort_keys=True))
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, zipfile.BadZipFile,
            KeyError, TypeError) as exc:
        p.error("操作失败：" + type(exc).__name__)


if __name__ == "__main__":
    main()
