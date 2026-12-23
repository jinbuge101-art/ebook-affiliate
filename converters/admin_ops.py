#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
后台运维能力：数据库备份/恢复、CSV 导出、邮件通知。

设计原则：
- 备份必须能「真恢复」，不是复制个文件就算数 —— 用 SQLite 官方 backup API 保证一致性
- 备份文件带 sha256 校验，恢复前先验完整性
- CSV 导出必须防 Excel 公式注入（= + - @ 开头的单元格会被 Excel 当公式执行）
- 邮件通知失败不能阻断业务（提现该打款还是要打款），只记日志

作者：Hermes（电子书分销项目）
"""
from __future__ import annotations

import csv
import backup_drill as snapshots
from contextlib import ExitStack, closing
import json
from pathlib import Path
import re
import tempfile
import hmac
import io
import os
import shutil
import smtplib
import sqlite3
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from typing import Dict, List, Optional, Tuple


# ============================================================
# 一、数据库备份 / 恢复
# ============================================================

def backup_databases(db_paths: List[str], backup_dir: str,
                     label: str = "", *, key_version: Optional[str] = None) -> Tuple[bool, str, Dict]:
    """暂停库写入后逐库复制。全部快照、分组报告和本地回执成功才发布目录。"""
    try:
        dbs = [Path(src) for src in db_paths]
        if not dbs or len({snapshots.safe_name(src.name) for src in dbs}) != len(dbs):
            raise ValueError("数据库缺失或重名")
        if any(not src.is_file() for src in dbs):
            raise ValueError("源库缺失")
        if label and not re.fullmatch(r"[\w-]{1,32}", label):
            raise ValueError("备份标签仅可使用字母、数字、下划线、汉字和连字符")
        version = key_version if key_version is not None else os.environ.get(
            "EBOOK_BACKUP_KEY_VERSION", "unregistered")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,31}", version):
            raise ValueError("无效密钥版本")
        dest = Path(backup_dir)
        dest.mkdir(mode=0o700, exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=dest) as parent:
            out = Path(parent) / "snapshot"
            out.mkdir(mode=0o700)
            with ExitStack() as locks:
                # 在独立连接上按固定顺序持有所有库的写锁。读取连接不持写事务。
                for src in sorted(dbs, key=lambda x: str(x.resolve())):
                    uri = src.resolve(strict=True).as_uri()
                    lock = locks.enter_context(closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=10)))
                    lock.execute("BEGIN IMMEDIATE")
                start = datetime.now(timezone.utc)
                for src in dbs:
                    uri = src.resolve(strict=True).as_uri()
                    with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source, \
                            closing(sqlite3.connect(out / src.name)) as target:
                        source.backup(target)
                        target.execute("PRAGMA journal_mode=DELETE")
                    os.chmod(out / src.name, 0o600)
            stamp = start.strftime("%Y%m%d_%H%M%S_%f")
            final = dest / ("backup_" + stamp + ("_" + label if label else ""))
            manifest = {
                "format": 2, "created_at": start.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "snapshot_started_utc": start.isoformat(), "app_version": snapshots.APP_VERSION,
                "mapping": snapshots.MAPPING, "mapping_sha256": snapshots.MAPPING_SHA,
                "key_version": version, "label": label, "dir": str(final),
                "files": [{"source": src.name, "backup": src.name, **snapshots.report(out / src.name)}
                          for src in dbs],
            }
            header = out / "manifest.json"
            for path in (header, out / "receipt.json"):
                data = manifest if path == header else snapshots.receipt(manifest, snapshots.digest(header))
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(data, stream, ensure_ascii=False, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
            sha = snapshots.digest(header)
            out.rename(final)
        msg = f"备份完成：{len(dbs)} 个库，密钥版本 {version}，清单 sha256={sha}"
        return True, msg, {**manifest, "receipt_sha256": sha}
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        return False, "备份失败：" + str(exc), {}


def verify_backup(backup_path: str, *, trusted_sha: Optional[str] = None) -> Tuple[bool, str, Dict]:
    """恢复前重算映射、快照 SHA256、外键和金额。线上恢复应独立核验登记摘要。"""
    try:
        manifest = snapshots.verify(backup_path, trusted_sha)
        return True, "备份完好（%d 个库）" % len(manifest["files"]), manifest
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        return False, "备份校验失败：" + str(exc), {}


def restore_backup(backup_path: str, target_paths: Dict[str, str],
                   safety_backup_dir: Optional[str] = None, *,
                   trusted_sha: Optional[str] = None) -> Tuple[bool, str]:
    """恢复备份。target_paths: {备份里的文件名: 目标路径}。

    安全设计：恢复前先把当前库再备份一份（safety_backup_dir），
    恢复错了还能退回去。这个「后悔药」比省一次磁盘写入重要得多。
    """
    ok, msg, manifest = verify_backup(backup_path, trusted_sha=trusted_sha)
    if not ok:
        return False, msg
    if os.path.isfile(backup_path):
        backup_path = os.path.dirname(backup_path)

    # 恢复前先备份现状
    if safety_backup_dir:
        existing = [p for p in target_paths.values() if os.path.isfile(p)]
        if existing:
            bok, bmsg, _ = backup_databases(existing, safety_backup_dir, label="prerestore")
            if not bok:
                return False, "恢复前备份失败，已中止：%s" % bmsg

    if set(target_paths) != {f["source"] for f in manifest["files"]}:
        return False, "必须恢复完整批次"
    restored = []
    for item in manifest.get("files", []):
        if item.get("skipped"):
            continue
        src_name = item["source"]
        if src_name not in target_paths:
            continue
        src = os.path.join(backup_path, item["backup"])
        dst = target_paths[src_name]
        try:
            # 用 backup() 而不是 shutil.copy2：目标库可能正被打开
            uri = Path(src).resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as s, closing(sqlite3.connect(dst)) as d:
                s.backup(d)
                v = (d.execute("PRAGMA integrity_check").fetchone() or ["?"])[0]
                orphan = d.execute("PRAGMA foreign_key_check").fetchone()
            if v != "ok" or orphan:
                return False, "恢复 %s 后完整性校验失败：%s" % (dst, v)
            restored.append(os.path.basename(dst))
        except sqlite3.Error as e:
            return False, "恢复 %s 失败：%s" % (dst, e)

    if not restored:
        return False, "没有匹配的文件被恢复（检查文件名是否对应）"
    return True, "已恢复：%s" % "、".join(restored)


def prune_backups(backup_dir: str, keep: int = 20) -> Tuple[int, str]:
    """只保留最近 keep 份备份。返回 (删除数, 消息)。"""
    if not os.path.isdir(backup_dir):
        return 0, "备份目录不存在"
    dirs = sorted(
        [d for d in os.listdir(backup_dir)
         if d.startswith("backup_") and os.path.isdir(os.path.join(backup_dir, d))],
        reverse=True,
    )
    doomed = dirs[keep:]
    n = 0
    for d in doomed:
        try:
            shutil.rmtree(os.path.join(backup_dir, d), ignore_errors=True)
            n += 1
        except OSError:
            pass
    return n, "清理 %d 份旧备份，保留 %d 份" % (n, min(len(dirs), keep))


# ============================================================
# 二、CSV 导出（防公式注入）
# ============================================================

# Excel / WPS / LibreOffice 会把以这些字符开头的单元格当公式执行。
# 典型攻击：分销员把名字改成 =cmd|'/c calc'!A1 ，管理员导出后用 Excel 打开即中招。
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def sanitize_cell(value) -> str:
    """防 CSV 公式注入：危险前缀加单引号，让 Excel 当文本。"""
    if value is None:
        return ""
    s = str(value)
    if s and s[0] in _FORMULA_PREFIXES:
        return "'" + s
    return s


def export_csv(rows: List[Dict], columns: Optional[List[str]] = None,
               include_bom: bool = True) -> bytes:
    """把字典列表导成 CSV 字节流。

    - 加 UTF-8 BOM：不加的话 Excel 打开中文全是乱码（这是最常见的投诉）
    - 所有单元格过 sanitize_cell
    - 用 \\r\\n 行尾（Excel 兼容性最好）
    """
    if not rows:
        return ("\ufeff" if include_bom else "").encode("utf-8")
    cols = columns or list(rows[0].keys())
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore",
                       lineterminator="\r\n")
    w.writeheader()
    for r in rows:
        w.writerow({c: sanitize_cell(r.get(c)) for c in cols})
    body = buf.getvalue()
    return (("\ufeff" if include_bom else "") + body).encode("utf-8")


def export_csv_file(rows: List[Dict], path: str,
                    columns: Optional[List[str]] = None) -> Tuple[bool, str]:
    try:
        d = os.path.dirname(os.path.abspath(path))
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(path, "wb") as f:
            f.write(export_csv(rows, columns))
        return True, "%d 行 → %s" % (len(rows), path)
    except OSError as e:
        return False, "写文件失败：%s" % e


# ============================================================
# 三、邮件通知
# ============================================================

class MailNotifier:
    """SMTP 通知。配置不全就当禁用，不抛异常。

    支持两种模式：
    - ssl=True：465 端口，SMTP_SSL（推荐）
    - ssl=False：587 端口，STARTTLS
    """

    def __init__(self, host: str = "", port: int = 465, user: str = "",
                 password: str = "", sender: str = "",
                 use_ssl: bool = True, timeout: int = 15):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.sender = sender or user
        self.use_ssl = use_ssl
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.user and self.password and self.sender)

    def send(self, to: List[str], subject: str, body: str,
             html: Optional[str] = None, reply_to: str = "") -> Tuple[bool, str]:
        if not self.enabled:
            return False, "邮件未配置（host/user/password/sender 不全）"
        to = [t.strip() for t in to if t and "@" in t]
        if not to:
            return False, "收件人无效"

        msg = MIMEMultipart("alternative")
        msg["Subject"] = Header(subject, "utf-8")
        msg["From"] = formataddr((str(Header("电子书分销系统", "utf-8")), self.sender))
        msg["To"] = ", ".join(to)
        msg["Date"] = formatdate(localtime=True)
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.attach(MIMEText(body, "plain", "utf-8"))
        if html:
            msg.attach(MIMEText(html, "html", "utf-8"))

        try:
            ctx = ssl.create_default_context()
            if self.use_ssl:
                with smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout,
                                      context=ctx) as s:
                    s.login(self.user, self.password)
                    s.sendmail(self.sender, to, msg.as_string())
            else:
                with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as s:
                    s.ehlo()
                    s.starttls(context=ctx)
                    s.ehlo()
                    s.login(self.user, self.password)
                    s.sendmail(self.sender, to, msg.as_string())
            return True, "已发送给 %d 人" % len(to)
        except smtplib.SMTPAuthenticationError:
            return False, "SMTP 认证失败（检查授权码，不是登录密码）"
        except smtplib.SMTPException as e:
            return False, "SMTP 错误：%s" % e
        except (OSError, ssl.SSLError) as e:
            return False, "网络/TLS 错误：%s" % e

    def test(self) -> Tuple[bool, str]:
        if not self.enabled:
            return False, "邮件未配置"
        try:
            ctx = ssl.create_default_context()
            if self.use_ssl:
                with smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout,
                                      context=ctx) as s:
                    s.login(self.user, self.password)
                    return True, "SMTP 连通且认证成功（%s:%d）" % (self.host, self.port)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as s:
                    s.ehlo()
                    s.starttls(context=ctx)
                    s.login(self.user, self.password)
                    return True, "SMTP+STARTTLS 连通且认证成功（%s:%d）" % (self.host, self.port)
        except smtplib.SMTPAuthenticationError:
            return False, "认证失败（QQ/163 邮箱要用「授权码」不是登录密码）"
        except Exception as e:                                # noqa: BLE001
            return False, "连接失败：%s" % e


# --- 通知模板 -------------------------------------------------

def tpl_payout_requested(code: str, amount_yuan: str, note: str = "") -> Tuple[str, str, str]:
    subject = "【待审核】%s 申请提现 %s 元" % (code, amount_yuan)
    body = (
        "分销员 %s 提交了提现申请。\n\n"
        "金额：%s 元\n"
        "备注：%s\n\n"
        "请登录后台「提现审核」处理。\n" % (code, amount_yuan, note or "（无）")
    )
    html = (
        "<p>分销员 <b>%s</b> 提交了提现申请。</p>"
        "<ul><li>金额：<b>%s 元</b></li><li>备注：%s</li></ul>"
        "<p>请登录后台「提现审核」处理。</p>" % (code, amount_yuan, note or "（无）")
    )
    return subject, body, html


def tpl_payout_result(code: str, amount_yuan: str, approved: bool,
                      reason: str = "", payment_ref: str = "") -> Tuple[str, str, str]:
    if approved:
        subject = "【已打款】提现 %s 元已到账" % amount_yuan
        body = (
            "你好，%s：\n\n"
            "你的提现申请已通过并完成打款。\n\n"
            "金额：%s 元\n"
            "打款凭证：%s\n\n"
            "请注意查收。\n" % (code, amount_yuan, payment_ref or "（见支付渠道记录）")
        )
        html = ("<p>你好，<b>%s</b>：</p><p>你的提现申请已通过并完成打款。</p>"
                "<ul><li>金额：<b>%s 元</b></li><li>打款凭证：%s</li></ul>"
                % (code, amount_yuan, payment_ref or "（见支付渠道记录）"))
    else:
        subject = "【未通过】提现 %s 元申请被驳回" % amount_yuan
        body = (
            "你好，%s：\n\n"
            "你的提现申请未通过审核。\n\n"
            "金额：%s 元\n"
            "原因：%s\n\n"
            "如有疑问请联系客服。\n" % (code, amount_yuan, reason or "（未说明）")
        )
        html = ("<p>你好，<b>%s</b>：</p><p>你的提现申请未通过审核。</p>"
                "<ul><li>金额：%s 元</li><li>原因：%s</li></ul>"
                % (code, amount_yuan, reason or "（未说明）"))
    return subject, body, html


def tpl_backup_done(ok: bool, msg: str) -> Tuple[str, str, str]:
    subject = "【备份%s】%s" % ("成功" if ok else "失败", datetime.now().strftime("%m-%d %H:%M"))
    body = "%s\n\n时间：%s\n" % (msg, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    html = "<p>%s</p><p>时间：%s</p>" % (msg, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return subject, body, html


# ============================================================
# 四、自检
# ============================================================

def selftest() -> bool:
    import tempfile

    passed = failed = 0

    def ok(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print("  [PASS] %s" % name)
        else:
            failed += 1
            print("  [FAIL] %s  %s" % (name, detail))

    print("=" * 60)
    print("admin_ops 自检")
    print("=" * 60)

    tmp = tempfile.mkdtemp(prefix="opstest_")
    try:
        # --- 备份 ---
        db1 = os.path.join(tmp, "a.db")
        c = sqlite3.connect(db1)
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        c.executemany("INSERT INTO t (v) VALUES (?)", [("x%d" % i,) for i in range(50)])
        c.commit()
        c.close()

        bdir = os.path.join(tmp, "backups")
        good, msg, man = backup_databases([db1], bdir)
        ok("1 备份成功", good, msg)
        ok("2 清单含 sha256", bool(man["files"]) and len(man["files"][0].get("sha256", "")) == 64)
        ok("3 清单 integrity=ok", man["files"][0].get("integrity") == "ok")
        bpath = os.path.join(bdir, os.listdir(bdir)[0])

        good, msg, _ = verify_backup(bpath)
        ok("4 备份可校验", good, msg)

        # 篡改文件后必须报错
        victim = os.path.join(bpath, man["files"][0]["backup"])
        with open(victim, "r+b") as f:
            f.seek(200)
            f.write(b"CORRUPT")
        good, msg, _ = verify_backup(bpath)
        ok("5 篡改后校验失败", not good, msg)

        # --- 恢复 ---
        good, msg, _ = backup_databases([db1], bdir, label="good")
        good2, _, man2 = backup_databases([db1], bdir, label="restore_src")
        # 用最新的完整备份恢复
        good_ok, vmsg, vman = verify_backup(bpath)
        ok("6 坏备份被拒（恢复前置检查）", not good_ok, vmsg)

        # 正常恢复路径：再做一个干净备份，删数据，恢复回来
        cdb = os.path.join(tmp, "clean.db")
        c = sqlite3.connect(cdb)
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        c.executemany("INSERT INTO t (v) VALUES (?)", [("y%d" % i,) for i in range(10)])
        c.commit(); c.close()
        _, _, cm = backup_databases([cdb], bdir, label="clean")
        cpath = cm["dir"]

        # 清空
        c = sqlite3.connect(cdb)
        c.execute("DELETE FROM t"); c.commit(); c.close()
        n_before = sqlite3.connect(cdb).execute("SELECT COUNT(*) FROM t").fetchone()[0]
        ok("7 恢复前数据已清空", n_before == 0, str(n_before))

        rok, rmsg = restore_backup(cpath, {"clean.db": cdb},
                                   safety_backup_dir=os.path.join(tmp, "safety"))
        n_after = sqlite3.connect(cdb).execute("SELECT COUNT(*) FROM t").fetchone()[0]
        ok("8 恢复成功", rok, rmsg)
        ok("9 数据回到 10 行", n_after == 10, str(n_after))
        ok("10 恢复前做了安全备份",
           os.path.isdir(os.path.join(tmp, "safety")) and
           len(os.listdir(os.path.join(tmp, "safety"))) > 0)

        # --- 清理 ---
        for i in range(5):
            backup_databases([db1], bdir, label="prune%d" % i)
        n, pmsg = prune_backups(bdir, keep=3)
        remain = len([d for d in os.listdir(bdir) if d.startswith("backup_")])
        ok("11 旧备份被清理", remain <= 3, "%d 剩 %d" % (n, remain))

        # --- CSV ---
        rows = [
            {"name": "=cmd|'/c calc'!A1", "amount": "100"},
            {"name": "+1+1", "amount": "-50"},
            {"name": "@SUM(A1)", "amount": "0"},
            {"name": "正常名字", "amount": "99.00"},
            {"name": None, "amount": "1"},
        ]
        data = export_csv(rows)
        text = data.decode("utf-8-sig")
        ok("12 有 BOM", data[:3] == b"\xef\xbb\xbf")
        ok("13 公式 = 被转义", "'=cmd" in text, text[:60])
        ok("14 公式 + 被转义", "'+1+1" in text)
        ok("15 公式 @ 被转义", "'@SUM" in text)
        ok("16 负数被转义（防公式）", "'-50" in text)
        ok("17 正常值不转义", "正常名字" in text and "'正常" not in text)
        ok("18 None 变空", "None" not in text)
        ok("19 CRLF 行尾", "\r\n" in text)

        csvp = os.path.join(tmp, "out.csv")
        g, m = export_csv_file(rows, csvp, columns=["name", "amount"])
        ok("20 写 CSV 文件", g and os.path.getsize(csvp) > 0, m)

        # --- 邮件（不真发，验配置判断与模板）---
        n = MailNotifier()
        ok("21 未配置即禁用", not n.enabled)
        g, m = n.send(["someone@example.com"], "s", "b")
        ok("22 未配置发送被拒", not g, m)
        g, m = n.test()
        ok("23 未配置测试被拒", not g)

        n2 = MailNotifier(host="smtp.example.com", user="u@example.com",
                          password="p", sender="u@example.com")
        ok("24 配置完整即启用", n2.enabled)

        s, b, h = tpl_payout_requested("carol", "20.00", "急用")
        ok("25 提现模板主题", "待审核" in s and "carol" in s, s)
        ok("26 提现模板含金额", "20.00" in b)
        s, b, h = tpl_payout_result("carol", "20.00", True, payment_ref="TXN1")
        ok("27 打款模板", "已打款" in s and "TXN1" in b)
        s, b, h = tpl_payout_result("carol", "20.00", False, reason="信息不全")
        ok("28 驳回模板", "未通过" in s and "信息不全" in b)
        s, b, h = tpl_backup_done(True, "3 个库")
        ok("29 备份模板", "备份成功" in s)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("=" * 60)
    print("自检完成: %d 通过, %d 失败" % (passed, failed))
    print("=" * 60)
    return failed == 0


if __name__ == "__main__":
    import sys

    sys.exit(0 if selftest() else 1)
