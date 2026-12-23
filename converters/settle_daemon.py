#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电子书分销 · 自动结算守护进程

观察期结束后，把 pending 佣金自动转为 available，让分销员可以提现。

为什么需要它：
    ebook_affiliate.py 的 release_commissions() 是显式调用的，
    设计上故意不自动执行（资金安全）。但没有调度器，佣金永远停在 pending，
    分销员看到的可用余额永远是 0 —— 这就是「佣金提不出来」的真实原因。

用法：
    # 跑一次（适合外部 cron，推荐）
    python settle_daemon.py --aff-db aff.db --settings-db admin_settings.db --once

    # 常驻循环（内部定时，每 10 分钟一次）
    python settle_daemon.py --aff-db aff.db --settings-db admin_settings.db --loop

    # 只看会释放什么，不实际执行
    python settle_daemon.py --aff-db aff.db --settings-db admin_settings.db --once --dry-run

    # 自检
    python settle_daemon.py --selftest

设计要点：
    1. 观察期天数从 admin_settings.db 的 hold_days 读，没配就用 7 天
    2. 只释放 conversion.status='active' 的订单（已 void 的绝不释放）
    3. 逐单调用 release_commissions()，复用它的事务和审计，不自己写 SQL 改状态
    4. 单笔失败不影响其他单，最后汇总报告
    5. 幂等：重复跑不会重复加余额（引擎层已保证）
"""

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

try:  # POSIX 咨询锁
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:  # Windows 咨询锁
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

# 引擎在同目录
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ebook_affiliate import (  # noqa: E402
    AffiliateEngine,
    AffiliateError,
    now_beijing,
    BEIJING_TZ,
    TIME_FORMAT,
)

DEFAULT_HOLD_DAYS = 7
MIN_HOLD_DAYS = 0
MAX_HOLD_DAYS = 90


# ============ 配置读取 ============

def read_hold_days(settings_db: str | None) -> tuple[int, str]:
    """
    从后台 settings 库读观察期天数。

    返回 (天数, 来源说明)。读不到就用默认 7 天，不抛异常 ——
    结算任务不应该因为配置文件缺失就整体停摆。
    """
    if not settings_db or not os.path.exists(settings_db):
        return DEFAULT_HOLD_DAYS, "default(settings 库不存在)"

    try:
        conn = sqlite3.connect(f"file:{settings_db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'hold_days'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return DEFAULT_HOLD_DAYS, f"default(读取失败: {exc})"

    if row is None:
        return DEFAULT_HOLD_DAYS, "default(未配置 hold_days)"

    try:
        days = int(str(row["value"]).strip())
    except (TypeError, ValueError):
        return DEFAULT_HOLD_DAYS, f"default(值非法: {row['value']!r})"

    if days < MIN_HOLD_DAYS or days > MAX_HOLD_DAYS:
        return DEFAULT_HOLD_DAYS, f"default(超出 {MIN_HOLD_DAYS}-{MAX_HOLD_DAYS}: {days})"

    return days, "settings"


def effective_hold_days(settings_db: str | None,
                        env_days: int | None = None) -> tuple[int, str]:
    """观察期取 env 与 settings 两套来源的较长者。

    观察期只能变长不能变短：后台把 hold_days 调大是“多观察几天”的
    风险控制，env 里写个小值不能把它压回去；反过来 env 写大值也不能被
    后台的小值覆盖。两侧撞车时以更保守（更长）的一侧为准，避免两个调度器
    各自按不同观察期释放佣金。
    """
    settings_days, settings_source = read_hold_days(settings_db)
    raw = str(env_days) if env_days is not None else os.environ.get("EBOOK_HOLD_DAYS")
    if raw is None or not str(raw).strip():
        return settings_days, settings_source
    try:
        env_days = int(str(raw).strip())
    except (TypeError, ValueError):
        return settings_days, settings_source + "+env(非法已忽略)"
    if env_days < MIN_HOLD_DAYS or env_days > MAX_HOLD_DAYS:
        return settings_days, settings_source + f"+env(越界{env_days}已忽略)"
    if env_days > settings_days:
        return env_days, f"env({env_days})"
    return settings_days, settings_source


# ============ 跨进程互斥 ============

class SettleLocked(Exception):
    """另一个结算进程持有锁。"""


def settle_lock_path(db_path: str) -> str:
    """两侧（orders 服务与 settle_daemon）必须落在同一个锁文件上。

    默认放库所在目录的 settle.lock；两个库不在同一目录、或需要跨机共享时，
    用 EBOOK_SETTLE_LOCK 显式指定同一个路径。
    """
    explicit = os.environ.get("EBOOK_SETTLE_LOCK")
    if explicit:
        return explicit
    folder = os.path.dirname(os.path.abspath(db_path)) or os.curdir
    return os.path.join(folder, "settle.lock")


@contextlib.contextmanager
def settle_lock(aff_db: str):
    """跨进程互斥。cron / --loop / 管理后台三处同时跑会互相干扰。"""
    path = settle_lock_path(aff_db)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise SettleLocked(path) from exc
        elif msvcrt is not None:  # pragma: no cover - Windows
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise SettleLocked(path) from exc
        else:  # pragma: no cover
            locked = True
        yield path
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


# ============ 到期扫描 ============

def find_due_orders(engine: AffiliateEngine, cutoff: str) -> list[dict]:
    """
    找出所有「有 pending 佣金 且 最早佣金创建时间 <= cutoff」的活跃订单。

    cutoff 是北京时间字符串 YYYY-MM-DD HH:MM:SS，同格式可直接字符串比较。
    """
    rows = engine._conn.execute(
        """
        SELECT
            c.order_ref              AS order_ref,
            MIN(cm.created_at)       AS first_pending_at,
            COUNT(*)                 AS pending_count,
            SUM(cm.amount_cents)     AS pending_cents
        FROM conversions AS c
        JOIN commissions AS cm ON cm.conversion_id = c.id
        WHERE c.status = 'active'
          AND cm.status = 'pending'
          AND cm.created_at <= ?
        GROUP BY c.order_ref
        ORDER BY first_pending_at
        """,
        (cutoff,),
    ).fetchall()

    return [
        {
            "order_ref": r["order_ref"],
            "first_pending_at": r["first_pending_at"],
            "pending_count": r["pending_count"],
            "pending_cents": r["pending_cents"],
        }
        for r in rows
    ]


def compute_cutoff(hold_days: int, now: datetime | None = None) -> str:
    """观察期截止时间 = 当前时间 - hold_days 天。"""
    base = now if now is not None else datetime.now(BEIJING_TZ)
    return (base - timedelta(days=hold_days)).strftime(TIME_FORMAT)


# ============ 主流程 ============

def settle_once(
    aff_db: str,
    settings_db: str | None,
    *,
    dry_run: bool = False,
    verbose: bool = True,
) -> dict:
    """执行一轮结算，返回结构化结果。已有进程在跑时直接跳过。"""
    try:
        with settle_lock(aff_db):
            return _settle_once_locked(
                aff_db, settings_db, dry_run=dry_run, verbose=verbose
            )
    except SettleLocked:
        if verbose:
            print("[settle_daemon] 另一个结算进程正在运行，本轮跳过")
        return {
            "ok": True,
            "skipped": "settle_locked",
            "hold_days": None,
            "hold_source": "skipped",
            "cutoff": None,
            "dry_run": dry_run,
            "scanned": 0,
            "released_orders": [],
            "released_count": 0,
            "released_cents": 0,
            "failed": [],
        }


def _settle_once_locked(
    aff_db: str,
    settings_db: str | None,
    *,
    dry_run: bool = False,
    verbose: bool = True,
) -> dict:
    hold_days, hold_source = effective_hold_days(settings_db)
    cutoff = compute_cutoff(hold_days)

    result = {
        "ok": True,
        "ran_at": now_beijing(),
        "hold_days": hold_days,
        "hold_source": hold_source,
        "cutoff": cutoff,
        "dry_run": dry_run,
        "scanned": 0,
        "released_orders": [],
        "released_count": 0,
        "released_cents": 0,
        "failed": [],
    }

    engine = AffiliateEngine(aff_db)
    try:
        due = find_due_orders(engine, cutoff)
        result["scanned"] = len(due)

        if verbose:
            print(
                f"[{result['ran_at']}] 观察期 {hold_days} 天（来源: {hold_source}），"
                f"截止 {cutoff}，到期订单 {len(due)} 笔"
                + ("（dry-run，不执行）" if dry_run else "")
            )

        if dry_run:
            for item in due:
                result["released_orders"].append(item)
                result["released_count"] += item["pending_count"]
                result["released_cents"] += item["pending_cents"]
                if verbose:
                    print(
                        f"  [would release] {item['order_ref']}  "
                        f"{item['pending_count']} 笔 / {item['pending_cents']} 分  "
                        f"（最早 {item['first_pending_at']}）"
                    )
            return result

        for item in due:
            order_ref = item["order_ref"]
            try:
                released = engine.release_commissions(order_ref)
            except AffiliateError as exc:
                result["failed"].append(
                    {
                        "order_ref": order_ref,
                        "code": getattr(exc, "code", "affiliate_error"),
                        "message": str(exc),
                    }
                )
                if verbose:
                    print(f"  [FAIL] {order_ref}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 结算不能因单笔异常整体崩
                result["failed"].append(
                    {
                        "order_ref": order_ref,
                        "code": type(exc).__name__,
                        "message": str(exc)[:300],
                    }
                )
                if verbose:
                    print(f"  [FAIL] {order_ref}: {type(exc).__name__}: {exc}")
                continue

            if released.get("released_count", 0) > 0:
                result["released_orders"].append(
                    {
                        "order_ref": order_ref,
                        "released_count": released["released_count"],
                        "released_cents": released["released_cents"],
                    }
                )
                result["released_count"] += released["released_count"]
                result["released_cents"] += released["released_cents"]
                if verbose:
                    print(
                        f"  [released] {order_ref}  "
                        f"{released['released_count']} 笔 / {released['released_cents']} 分"
                    )

    finally:
        engine.close()

    result["ok"] = not result["failed"]

    if verbose:
        print(
            f"  小结: 释放 {result['released_count']} 笔 / "
            f"{result['released_cents']} 分，失败 {len(result['failed'])} 笔"
        )

    return result


def run_loop(aff_db: str, settings_db: str | None, interval: int, max_rounds: int = 0) -> int:
    """常驻循环。interval 秒一轮，max_rounds=0 表示无限。"""
    rounds = 0
    failures = 0

    print(f"[settle_daemon] 启动，每 {interval} 秒一轮" + (f"，最多 {max_rounds} 轮" if max_rounds else ""))

    while True:
        rounds += 1
        try:
            res = settle_once(aff_db, settings_db, verbose=True)
            if not res["ok"]:
                failures += 1
        except Exception:  # noqa: BLE001 守护进程不能死
            failures += 1
            print(f"[settle_daemon] 第 {rounds} 轮异常:")
            traceback.print_exc()

        if max_rounds and rounds >= max_rounds:
            break

        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[settle_daemon] 收到中断，退出")
            break

    print(f"[settle_daemon] 结束，共 {rounds} 轮，{failures} 轮有失败")
    return 0 if failures == 0 else 1


# ============ 自检 ============

def _selftest() -> int:
    import shutil
    import tempfile

    passed = 0
    failed = 0

    def check(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  PASS  {name}")
        else:
            failed += 1
            print(f"  FAIL  {name}  {detail}")

    tmpdir = tempfile.mkdtemp(prefix="settle_test_")
    try:
        aff_db = os.path.join(tmpdir, "aff.db")
        set_db = os.path.join(tmpdir, "settings.db")

        # 1. 无 settings 库 → 默认 7 天
        days, src = read_hold_days(None)
        check("1_无settings库用默认7天", days == 7 and "default" in src, f"{days}/{src}")

        # 2. 造 settings 库，hold_days=0
        conn = sqlite3.connect(set_db)
        conn.execute(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
            "updated_at TEXT NOT NULL, updated_by TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO settings VALUES ('hold_days','0',?, 'test')", (now_beijing(),)
        )
        conn.commit()
        conn.close()
        days, src = read_hold_days(set_db)
        check("2_读到配置的hold_days=0", days == 0 and src == "settings", f"{days}/{src}")

        # 3. 非法值回退默认
        conn = sqlite3.connect(set_db)
        conn.execute("UPDATE settings SET value='999' WHERE key='hold_days'")
        conn.commit()
        conn.close()
        days, src = read_hold_days(set_db)
        check("3_超范围回退默认", days == 7 and "default" in src, f"{days}/{src}")

        # 4. 造三级链 + 一笔订单
        # 真实签名: create_affiliate(code, name, user_id='', parent_code=None)
        engine = AffiliateEngine(aff_db)
        engine.init()
        engine.create_affiliate("alice", "爱丽丝")
        engine.create_affiliate("bob", "鲍勃", parent_code="alice")
        engine.create_affiliate("carol", "卡罗尔", parent_code="bob")
        engine.bind_referral("u_dave", "carol")
        engine.record_conversion("ORD001", "u_dave", 9900)
        engine.close()

        # 5. hold_days=0 → 立即到期
        conn = sqlite3.connect(set_db)
        conn.execute("UPDATE settings SET value='0' WHERE key='hold_days'")
        conn.commit()
        conn.close()

        # 6. dry-run 不改变状态
        res = settle_once(aff_db, set_db, dry_run=True, verbose=False)
        check("6_dry-run扫到1单", res["scanned"] == 1, str(res["scanned"]))
        engine = AffiliateEngine(aff_db)
        bal = engine.get_balance("carol")
        engine.close()
        # get_balance 的 total = pending + available + paid，dry-run 后佣金仍在 pending，
        # 所以 total 不是 0 是正常的；关键是 available 必须还是 0。
        check("7_dry-run未改可用余额", bal["available"] == 0 and bal["pending"] == 2970, str(bal))

        # 8. 真跑 → 释放
        res = settle_once(aff_db, set_db, verbose=False)
        check("8_真跑释放成功", res["ok"] and res["released_count"] == 3, json.dumps(res["released_orders"], ensure_ascii=False))
        check("9_释放金额正确", res["released_cents"] == 4455, str(res["released_cents"]))

        engine = AffiliateEngine(aff_db)
        bal = engine.get_balance("carol")
        engine.close()
        check("10_carol余额2970", bal["total"] == 2970, str(bal))

        # 11. 幂等：再跑一次不重复加
        res2 = settle_once(aff_db, set_db, verbose=False)
        engine = AffiliateEngine(aff_db)
        bal2 = engine.get_balance("carol")
        engine.close()
        check("11_重复跑不重复加", res2["released_count"] == 0 and bal2["total"] == 2970,
              f"count={res2['released_count']} bal={bal2['total']}")

        # 12. void 的订单不释放
        engine = AffiliateEngine(aff_db)
        engine.record_conversion("ORD002", "u_dave", 9900)
        engine.void_conversion("ORD002", "用户退款")
        engine.close()
        res3 = settle_once(aff_db, set_db, verbose=False)
        check("12_void订单不释放", "ORD002" not in [x["order_ref"] for x in res3["released_orders"]],
              str(res3["released_orders"]))

        # 13. 观察期未到不释放
        engine = AffiliateEngine(aff_db)
        engine.record_conversion("ORD003", "u_dave", 9900)
        engine.close()
        conn = sqlite3.connect(set_db)
        conn.execute("UPDATE settings SET value='7' WHERE key='hold_days'")
        conn.commit()
        conn.close()
        res4 = settle_once(aff_db, set_db, verbose=False)
        check("13_观察期未到不释放", "ORD003" not in [x["order_ref"] for x in res4["released_orders"]],
              str(res4["released_orders"]))

        # 14. compute_cutoff 正确
        from datetime import datetime as _dt
        base = _dt(2026, 12, 21, 12, 0, 0, tzinfo=BEIJING_TZ)
        check("14_cutoff计算正确", compute_cutoff(7, base) == "2026-12-14 12:00:00",
              compute_cutoff(7, base))

    finally:
        gc_import = __import__("gc")
        gc_import.collect()
        shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n结果: {passed}/{passed + failed}")
    return 0 if failed == 0 else 1


# ============ CLI ============

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="电子书分销 · 自动结算守护进程（观察期满自动释放 pending 佣金）",
    )
    p.add_argument("--aff-db", default="aff.db", help="分销数据库路径")
    p.add_argument("--settings-db", default="admin_settings.db",
                   help="后台 settings 库路径（读 hold_days）")
    p.add_argument("--once", action="store_true", help="只跑一轮（适合外部 cron）")
    p.add_argument("--loop", action="store_true", help="常驻循环")
    p.add_argument("--interval", type=int, default=600, help="循环间隔秒数，默认 600")
    p.add_argument("--max-rounds", type=int, default=0, help="最多跑几轮，0=无限")
    p.add_argument("--dry-run", action="store_true", help="只看会释放什么，不实际执行")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--selftest", action="store_true", help="运行自检")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.selftest:
        return _selftest()

    if not os.path.exists(args.aff_db):
        print(f"错误：分销库不存在 {args.aff_db}", file=sys.stderr)
        return 2

    if args.loop:
        return run_loop(args.aff_db, args.settings_db, args.interval, args.max_rounds)

    # 默认就是跑一轮（cron 友好）
    try:
        res = settle_once(args.aff_db, args.settings_db, dry_run=args.dry_run,
                          verbose=not args.json)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))

    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
