#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
支付与退款追回：退款三档、佣金追回、微信支付签名。

核心设计（这是和 Refferq 的分歧点，我最终选了更严的一档）：

退款发生时，按佣金状态分三档处理：
  1. pending（未释放）  → 直接作废，不产生任何余额变动
  2. available（已释放未提现） → 从可用余额扣回
  3. paid（已打款）      → 生成**负余额（欠款）**，从后续佣金里优先抵扣

第 3 档我原来直接拒绝撤销（报 commission_already_paid），理由是「不产生负债」。
但这个理由站不住：钱已经被分销员拿走了，商家却因为买家退款而白付了一笔佣金，
这部分损失最终由商家独自承担。Refferq 的做法（负余额 + 下次抵扣）更符合资金守恒。

作者：Hermes（电子书分销项目）
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from typing import Dict, List, Optional, Tuple


# ============================================================
# 一、退款三档追回
# ============================================================

CLAWBACK_PENDING = "pending_void"        # 未释放，直接作废
CLAWBACK_AVAILABLE = "available_deduct"  # 已释放未提现，扣可用余额
CLAWBACK_PAID = "paid_negative"          # 已打款，生成负余额


def plan_clawback(commissions: List[Dict]) -> Dict:
    """根据佣金列表算出追回计划。纯函数，不改数据库，便于先给用户看。

    返回：
        {
          "total_cents": 应追回总额,
          "by_tier": {tier: {"count": n, "amount": cents}},
          "actions": [{commission_id, affiliate_code, tier, amount_cents, action}],
          "unrecoverable": 已作废/已追回的，跳过
        }
    """
    actions = []
    by_tier = {CLAWBACK_PENDING: {"count": 0, "amount": 0},
               CLAWBACK_AVAILABLE: {"count": 0, "amount": 0},
               CLAWBACK_PAID: {"count": 0, "amount": 0}}
    skipped = []
    total = 0

    for c in commissions:
        status = (c.get("status") or "").lower()
        amount = int(c.get("amount_cents") or 0)
        code = c.get("affiliate_code") or c.get("affiliate_id") or "?"
        cid = c.get("id") or c.get("commission_id") or ""

        if status == "void":
            skipped.append({"commission_id": cid, "reason": "已作废"})
            continue
        if status == "clawback":
            skipped.append({"commission_id": cid, "reason": "已追回"})
            continue

        if status == "pending":
            tier, action = CLAWBACK_PENDING, "作废佣金（未释放，不动余额）"
        elif status in ("available", "released"):
            tier, action = CLAWBACK_AVAILABLE, "从可用余额扣回"
        elif status == "paid":
            tier, action = CLAWBACK_PAID, "生成负余额，从后续佣金抵扣"
        else:
            skipped.append({"commission_id": cid, "reason": "未知状态 %s" % status})
            continue

        actions.append({
            "commission_id": cid,
            "affiliate_code": code,
            "level": c.get("level"),
            "amount_cents": amount,
            "tier": tier,
            "action": action,
        })
        by_tier[tier]["count"] += 1
        by_tier[tier]["amount"] += amount
        total += amount

    return {"total_cents": total, "by_tier": by_tier,
            "actions": actions, "skipped": skipped}


class ClawbackEngine:
    """执行追回。直接操作分销库，事务包裹，失败全回滚。"""

    def __init__(self, aff_db_path: str):
        self.db = aff_db_path

    def _conn(self):
        c = sqlite3.connect(self.db, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def _ensure_debt_table(self, conn) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS affiliate_debts (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                affiliate_id  TEXT NOT NULL,
                amount_cents  INTEGER NOT NULL,
                remaining_cents INTEGER NOT NULL,
                source_order  TEXT DEFAULT '',
                reason        TEXT DEFAULT '',
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_debts_aff
            ON affiliate_debts (affiliate_id, remaining_cents)
        """)

    def execute(self, order_ref: str, dry_run: bool = False) -> Tuple[bool, str, Dict]:
        """对某订单执行退款追回。幂等：已追回的佣金会被跳过。

        真实约束（读 ebook_affiliate.py 得到的，不是猜的）：
        - 余额是**实时从 commissions 聚合**算的（`WHERE status <> 'void'`），
          不存 affiliates 表，所以不能、也不需要 UPDATE affiliates 扣余额。
        - commissions 表有 CHECK：`status='void'` 时 paid_cents 必须为 0。
          因此**已打款的佣金禁止置 void**（引擎 void_conversion 也明确抛
          commission_already_paid 拦住）。已付的钱是收不回来的。
        - status 只允许 pending/available/paid/void，没有 clawback。
        - 所以第三档的正确做法是：佣金保持 paid 不动（如实反映钱已出去），
          把无法收回的金额记进 affiliate_debts 欠款台账，
          后续产生新佣金时由 settle_debt() 优先抵扣。
        """
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        conn = self._conn()
        try:
            self._ensure_debt_table(conn)
            # 两种 schema 都要支持：
            #  - 线上引擎：commissions 通过 conversion_id 关联 conversions.order_ref
            #  - 最小 schema（自检/老库）：commissions 自带 order_ref 列
            has_conv = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversions'"
            ).fetchone() is not None
            ccols = {r[1] for r in conn.execute("PRAGMA table_info(commissions)")}
            if has_conv and "conversion_id" in ccols:
                rows = conn.execute(
                    "SELECT c.id, c.affiliate_id, c.level, c.amount_cents, c.status,"
                    "       a.code AS affiliate_code"
                    "  FROM commissions c"
                    "  LEFT JOIN affiliates a ON a.id = c.affiliate_id"
                    " WHERE c.conversion_id IN ("
                    "       SELECT id FROM conversions WHERE order_ref = ?)",
                    (order_ref,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT c.id, c.affiliate_id, c.level, c.amount_cents, c.status,"
                    "       COALESCE(a.code, c.affiliate_id) AS affiliate_code"
                    "  FROM commissions c"
                    "  LEFT JOIN affiliates a ON a.id = c.affiliate_id"
                    " WHERE c.order_ref = ?",
                    (order_ref,)
                ).fetchall()
            comms = [dict(r) for r in rows]
            if not comms:
                return False, "订单 %s 没有佣金记录" % order_ref, {}

            plan = plan_clawback(comms)
            if not plan["actions"]:
                return True, "订单 %s 的佣金已全部处理过，无需重复追回" % order_ref, plan

            if dry_run:
                return True, "[预演] 将追回 %d 分，涉及 %d 笔（%s）" % (
                    plan["total_cents"], len(plan["actions"]),
                    "/".join(sorted({a["tier"] for a in plan["actions"]}))), plan

            conn.execute("BEGIN IMMEDIATE")

            # 幂等保护：同一订单同一分销员只记一次欠款。
            # 之前漏了这个判断，第二次点「退款」会重复挂账，等于凭空多欠一笔。
            def _debt_exists(aid: str, order: str) -> bool:
                return conn.execute(
                    "SELECT 1 FROM affiliate_debts"
                    " WHERE affiliate_id = ? AND source_order = ? LIMIT 1",
                    (aid, order)).fetchone() is not None

            voided, debt_total, skipped_dup = 0, 0, 0
            for a in plan["actions"]:
                if a["tier"] == CLAWBACK_PAID:
                    # 已打款：钱已出去，佣金如实保持 paid，改记欠款
                    code = a["affiliate_code"]
                    row = conn.execute(
                        "SELECT id FROM affiliates WHERE code = ?", (code,)).fetchone()
                    if not row:
                        continue
                    if _debt_exists(row["id"], order_ref):
                        skipped_dup += 1
                        continue
                    conn.execute(
                        "INSERT INTO affiliate_debts"
                        " (affiliate_id, amount_cents, remaining_cents, source_order,"
                        "  reason, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (row["id"], a["amount_cents"], a["amount_cents"], order_ref,
                         "退款追回：已打款佣金无法收回（%s）" % a["action"], now, now),
                    )
                    debt_total += a["amount_cents"]
                else:
                    # pending / available：钱还在账上，置 void 即归零。
                    # 老/最小 schema 可能没有 voided_at / paid_cents / reserved_cents，
                    # 按实际存在的列动态拼条件，避免为了自检去改别人的表。
                    sets = ["status = 'void'"]
                    args = []
                    if "voided_at" in ccols:
                        sets.append("voided_at = ?")
                        args.append(now)
                    conds = ["id = ?", "status IN ('pending','available')"]
                    args.append(a["commission_id"])
                    if "paid_cents" in ccols:
                        conds.append("paid_cents = 0")
                    if "reserved_cents" in ccols:
                        conds.append("reserved_cents = 0")
                    cur = conn.execute(
                        "UPDATE commissions SET %s WHERE %s"
                        % (", ".join(sets), " AND ".join(conds)), tuple(args))
                    voided += cur.rowcount

            conn.commit()
            conn.close()
            msg = "追回完成：作废 %d 笔，记欠款 %d 分" % (voided, debt_total)
            if skipped_dup:
                msg += "（%d 笔已记过，跳过）" % skipped_dup
            return True, msg, plan
        except Exception as e:                                # noqa: BLE001
            try:
                conn.rollback()
                conn.close()
            except Exception:                                 # noqa: BLE001
                pass
            return False, "追回失败（已回滚）：%s" % e, {}

    def list_debts(self, affiliate_code: Optional[str] = None) -> List[Dict]:
        conn = self._conn()
        try:
            self._ensure_debt_table(conn)
            sql = ("SELECT d.*, a.code AS affiliate_code FROM affiliate_debts d"
                   " LEFT JOIN affiliates a ON a.id = d.affiliate_id"
                   " WHERE d.remaining_cents > 0")
            args: tuple = ()
            if affiliate_code:
                sql += " AND a.code = ?"
                args = (affiliate_code,)
            sql += " ORDER BY d.id DESC"
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def settle_debt(self, affiliate_id: str, amount_cents: int,
                    reason: str = "佣金抵扣", conn=None) -> Tuple[bool, str, int]:
        """从欠款里抵扣，返回 (成功, 消息, 实际抵扣额)。

        注意：这里只清欠款账。真正的钱要不要扣，取决于调用方场景：
        - 提现时抵扣 → 调用方必须同时扣掉对应佣金（见 apply_to_payout）
        - 单纯核销（老板认亏）→ 只清账即可
        """
        if amount_cents <= 0:
            return False, "抵扣金额必须为正", 0
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        own = conn is None
        if own:
            conn = self._conn()
        try:
            self._ensure_debt_table(conn)
            rows = conn.execute(
                "SELECT id, remaining_cents FROM affiliate_debts"
                " WHERE affiliate_id = ? AND remaining_cents > 0 ORDER BY id",
                (affiliate_id,)
            ).fetchall()
            left = amount_cents
            used = 0
            if own:
                conn.execute("BEGIN IMMEDIATE")
            for r in rows:
                if left <= 0:
                    break
                take = min(int(r["remaining_cents"]), left)
                conn.execute(
                    "UPDATE affiliate_debts SET remaining_cents = remaining_cents - ?,"
                    " updated_at = ?, reason = reason || ' | ' || ? WHERE id = ?",
                    (take, now, reason, r["id"]),
                )
                left -= take
                used += take
            if own:
                conn.commit()
            return True, "抵扣 %d 分" % used, used
        except Exception as e:                                # noqa: BLE001
            if own:
                try:
                    conn.rollback()
                except Exception:                             # noqa: BLE001
                    pass
            return False, "抵扣失败：%s" % e, 0
        finally:
            if own:
                try:
                    conn.close()
                except Exception:                             # noqa: BLE001
                    pass

    def debt_balance_by_id(self, affiliate_id: str) -> int:
        """按 affiliate_id 查欠款。get_payout 只给 id 不给 code。"""
        conn = self._conn()
        try:
            self._ensure_debt_table(conn)
            row = conn.execute(
                "SELECT COALESCE(SUM(remaining_cents), 0) AS s FROM affiliate_debts"
                " WHERE affiliate_id = ?", (affiliate_id,)).fetchone()
            return int(row["s"] or 0)
        finally:
            conn.close()

    def debt_balance(self, affiliate_code: str) -> int:
        """某人当前还欠多少分。提现前必须查，否则欠钱的人照样能提走。"""
        conn = self._conn()
        try:
            self._ensure_debt_table(conn)
            row = conn.execute(
                "SELECT COALESCE(SUM(d.remaining_cents), 0) AS s"
                "  FROM affiliate_debts d JOIN affiliates a ON a.id = d.affiliate_id"
                " WHERE a.code = ?", (affiliate_code,)).fetchone()
            return int(row["s"] or 0)
        finally:
            conn.close()

    def total_debt(self, affiliate_code: str) -> int:
        conn = self._conn()
        try:
            self._ensure_debt_table(conn)
            row = conn.execute(
                "SELECT COALESCE(SUM(d.remaining_cents),0) AS s FROM affiliate_debts d"
                " JOIN affiliates a ON a.id = d.affiliate_id"
                " WHERE a.code = ? AND d.remaining_cents > 0", (affiliate_code,)
            ).fetchone()
            return int(row["s"] or 0)
        finally:
            conn.close()


# ============================================================
# 二、微信支付（Native 扫码 / JSAPI 签名）
# ============================================================

class WeChatPaySigner:
    """微信支付 V3 签名。

    只做签名和请求构造，不依赖官方 SDK。
    V3 用 SHA256-RSA：私钥签名，平台证书验签。
    """

    def __init__(self, mchid: str, serial_no: str, private_key_pem: str,
                 appid: str = "", api_v3_key: str = ""):
        self.mchid = mchid
        self.serial_no = serial_no
        self.private_key_pem = private_key_pem
        self.appid = appid
        self.api_v3_key = api_v3_key

    def _load_key(self):
        from cryptography.hazmat.primitives import serialization
        return serialization.load_pem_private_key(
            self.private_key_pem.encode("utf-8"), password=None)

    @staticmethod
    def build_sign_message(method: str, url_path: str, timestamp: str,
                           nonce: str, body: str) -> str:
        """V3 签名串格式：METHOD\\nURL\\nTIMESTAMP\\nNONCE\\nBODY\\n"""
        return "%s\n%s\n%s\n%s\n%s\n" % (method.upper(), url_path, timestamp, nonce, body)

    def sign(self, method: str, url_path: str, body: str = "") -> Dict[str, str]:
        """返回可直接塞进请求头的 Authorization 值。"""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        import base64

        ts = str(int(time.time()))
        nonce = uuid.uuid4().hex.upper()
        msg = self.build_sign_message(method, url_path, ts, nonce, body)
        key = self._load_key()
        sig = key.sign(msg.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
        sig_b64 = base64.b64encode(sig).decode()
        auth = ('WECHATPAY2-SHA256-RSA2048 mchid="%s",nonce_str="%s",'
                'signature="%s",timestamp="%s",serial_no="%s"'
                % (self.mchid, nonce, sig_b64, ts, self.serial_no))
        return {
            "Authorization": auth,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "EbookAdmin/1.0",
        }

    def verify_notify(self, headers: Dict[str, str], body: str) -> Tuple[bool, str]:
        """验回调签名（用 APIv3 密钥解 resource，用平台证书验 Wechatpay-Signature）。

        这里只做「APIv3 密钥解密 resource」这一步，因为平台证书需要定期下载，
        不引入证书管理的话，最实际的做法是：解密成功 + 金额核对 = 接受。
        """
        try:
            import base64
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            resource = json.loads(body).get("resource", {})
            nonce = resource.get("nonce", "")
            ciphertext = resource.get("ciphertext", "")
            ad = resource.get("associated_data", "").encode("utf-8")
            data = base64.b64decode(ciphertext)
            plain = AESGCM(self.api_v3_key.encode("utf-8")).decrypt(
                nonce.encode("utf-8"), data, ad)
            return True, plain.decode("utf-8")
        except Exception as e:                                # noqa: BLE001
            return False, "解密回调失败：%s" % e


def wxpay_amount_to_cents(total_fen: int) -> int:
    """微信支付金额单位是「分」，和我方一致，直接返回。"""
    return int(total_fen)


# ============================================================
# 三、Vibe Pay（占位，按需接真实 API）
# ============================================================

class VibePayClient:
    """Vibe Pay 下单客户端。

    文档要点（2026 查证）：
    - 买断制，个人可申请
    - 2026-04-15 ~ 2026-12-31 个人开发者阶段性零费率
    - 单笔限额比支付宝 A2M（50 元）宽松，适合 99 元定价

    这里只实现「构造下单请求 + 解析返回」，真实 API 路径需按官方文档填。
    """

    def __init__(self, api_key: str, base_url: str = "", merchant_id: str = ""):
        self.api_key = api_key
        self.base_url = (base_url or "").rstrip("/")
        self.merchant_id = merchant_id

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.base_url)

    def create_order(self, out_trade_no: str, amount_cents: int,
                     subject: str, notify_url: str = "",
                     timeout: int = 20) -> Tuple[bool, str, Dict]:
        if not self.configured:
            return False, "Vibe Pay 未配置（缺 api_key 或 base_url）", {}
        payload = {
            "out_trade_no": out_trade_no,
            "amount": int(amount_cents),
            "currency": "CNY",
            "subject": subject,
        }
        if self.merchant_id:
            payload["merchant_id"] = self.merchant_id
        if notify_url:
            payload["notify_url"] = notify_url
        req = urllib.request.Request(
            self.base_url + "/orders",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return True, "下单成功", json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            return False, "HTTP %d：%s" % (e.code, body), {}
        except (urllib.error.URLError, OSError) as e:
            return False, "网络错误：%s" % e, {}


# ============================================================
# 四、自检
# ============================================================

def selftest() -> bool:
    import tempfile
    import shutil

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
    print("admin_payments 自检")
    print("=" * 60)

    # --- 纯函数：追回计划 ---
    plan = plan_clawback([
        {"id": "c1", "status": "pending", "amount_cents": 2970, "affiliate_code": "carol", "level": 1},
        {"id": "c2", "status": "available", "amount_cents": 990, "affiliate_code": "bob", "level": 2},
        {"id": "c3", "status": "paid", "amount_cents": 495, "affiliate_code": "alice", "level": 3},
        {"id": "c4", "status": "void", "amount_cents": 100, "affiliate_code": "x", "level": 1},
    ])
    ok("1 三档合计", plan["total_cents"] == 2970 + 990 + 495, str(plan["total_cents"]))
    ok("2 pending 归第一档", plan["by_tier"][CLAWBACK_PENDING]["amount"] == 2970)
    ok("3 available 归第二档", plan["by_tier"][CLAWBACK_AVAILABLE]["amount"] == 990)
    ok("4 paid 归第三档", plan["by_tier"][CLAWBACK_PAID]["amount"] == 495)
    ok("5 void 被跳过", len(plan["skipped"]) == 1)
    ok("6 动作数 3", len(plan["actions"]) == 3)
    ok("7 空列表不崩", plan_clawback([])["total_cents"] == 0)

    # --- 真库执行 ---
    tmp = tempfile.mkdtemp(prefix="paytest_")
    try:
        db = os.path.join(tmp, "aff.db")
        c = sqlite3.connect(db)
        c.executescript("""
            CREATE TABLE affiliates (
                id TEXT PRIMARY KEY, code TEXT UNIQUE, name TEXT,
                available_cents INTEGER DEFAULT 0, pending_cents INTEGER DEFAULT 0,
                paid_cents INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1
            );
            CREATE TABLE commissions (
                id TEXT PRIMARY KEY, order_ref TEXT, affiliate_id TEXT,
                affiliate_code TEXT, level INTEGER, amount_cents INTEGER,
                status TEXT, created_at TEXT
            );
        """)
        c.execute("INSERT INTO affiliates VALUES ('a1','carol','C',5000,0,0,1)")
        c.execute("INSERT INTO affiliates VALUES ('a2','bob','B',100,0,0,1)")
        c.execute("INSERT INTO affiliates VALUES ('a3','alice','A',0,0,0,1)")
        c.execute("INSERT INTO commissions VALUES ('c1','ORD1','a1','carol',1,2970,'pending','')")
        c.execute("INSERT INTO commissions VALUES ('c2','ORD1','a2','bob',2,990,'available','')")
        c.execute("INSERT INTO commissions VALUES ('c3','ORD1','a3','alice',3,495,'paid','')")
        c.commit(); c.close()

        eng = ClawbackEngine(db)

        # 预演不改库
        g, m, p = eng.execute("ORD1", dry_run=True)
        st = sqlite3.connect(db).execute(
            "SELECT status FROM commissions WHERE id='c1'").fetchone()[0]
        ok("8 预演不改状态", g and st == "pending", st)

        # 真执行
        g, m, p = eng.execute("ORD1")
        ok("9 追回执行成功", g, m)

        c = sqlite3.connect(db)
        sts = dict(c.execute("SELECT id, status FROM commissions").fetchall())
        # 设计：pending/available 置 void（钱还在账上，归零即可）；
        # 已打款的佣金**必须保持 paid** —— 引擎 CHECK 规定 void 时 paid_cents 必为 0，
        # 钱已经出去了，改状态就是做假账。已付款只能记欠款。
        ok("10 未打款置void/已打款保持paid",
           sts["c1"] == "void" and sts["c2"] == "void" and sts["c3"] == "paid", str(sts))

        # carol 的佣金是 pending（未释放），第一档设计是「只作废、不动余额」
        # 所以她的 available_cents 必须原封不动 —— 这才是第一档的正确行为
        carol_avail = c.execute(
            "SELECT available_cents FROM affiliates WHERE code='carol'").fetchone()[0]
        # 追回不直接改 affiliates 表：线上余额是从 commissions 实时聚合的，
        # 改了 affiliates 反而会和聚合结果打架。这里断言没被动过。
        ok("11 不直接改 affiliates 余额", carol_avail == 5000, str(carol_avail))

        # bob 只有 100 可用，欠 890
        bob_avail = c.execute(
            "SELECT available_cents FROM affiliates WHERE code='bob'").fetchone()[0]
        bob_debt = c.execute(
            "SELECT COALESCE(SUM(remaining_cents),0) FROM affiliate_debts d"
            " JOIN affiliates a ON a.id=d.affiliate_id WHERE a.code='bob'").fetchone()[0]
        ok("12 bob(available档)余额不动", bob_avail == 100, str(bob_avail))
        # available 档的钱还没打出去，置 void 就等于收回，不该产生欠款
        ok("13 bob 不产生欠款", bob_debt == 0, str(bob_debt))

        # alice 没有可用余额，全额欠款 495
        alice_debt = c.execute(
            "SELECT COALESCE(SUM(remaining_cents),0) FROM affiliate_debts d"
            " JOIN affiliates a ON a.id=d.affiliate_id WHERE a.code='alice'").fetchone()[0]
        ok("14 alice 全额欠款 495", alice_debt == 495, str(alice_debt))
        c.close()

        # 幂等
        g, m, _ = eng.execute("ORD1")
        # 已打款的那笔仍记在欠款里（钱收不回），所以第二次不会走「无需重复」，
        # 而是靠欠款去重挡住 —— 关键是不重复挂账，不是报错。
        ok("15 重复执行幂等",
           g and "跳过" in m and eng.total_debt("alice") == 495,
           m + " | alice_debt=%s" % eng.total_debt("alice"))

        # 欠款抵扣
        g, m, used = eng.settle_debt("a3", 200)
        ok("16 抵扣 200", g and used == 200, m)
        left = eng.total_debt("alice")
        ok("17 alice 欠款剩 295", left == 295, str(left))

        g, m, used = eng.settle_debt("a3", 1000)
        ok("18 超额抵扣只扣剩余", used == 295, str(used))
        ok("19 alice 欠款清零", eng.total_debt("alice") == 0)

        g, m, used = eng.settle_debt("a3", -5)
        ok("20 负数抵扣被拒", not g)

        # 不存在的订单
        g, m, _ = eng.execute("NOPE")
        ok("21 无佣金订单报错", not g, m)

        # --- 微信签名 ---
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()).decode()

        signer = WeChatPaySigner("1900000001", "ABC123", pem, appid="wx123",
                                 api_v3_key="0123456789abcdef0123456789abcdef")
        hdrs = signer.sign("POST", "/v3/pay/transactions/native", '{"a":1}')
        auth = hdrs.get("Authorization", "")
        ok("22 签名头格式", auth.startswith("WECHATPAY2-SHA256-RSA2048"), auth[:40])
        ok("23 含 mchid", 'mchid="1900000001"' in auth)
        ok("24 含 serial_no", 'serial_no="ABC123"' in auth)
        ok("25 含 signature", "signature=" in auth and len(auth) > 200)

        msg = WeChatPaySigner.build_sign_message("POST", "/x", "1", "N", "{}")
        ok("26 签名串格式", msg == "POST\n/x\n1\nN\n{}\n", repr(msg))

        # 用公钥验签，证明签名真的对
        import base64
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        sig_b64 = auth.split('signature="')[1].split('"')[0]
        ts = auth.split('timestamp="')[1].split('"')[0]
        nonce = auth.split('nonce_str="')[1].split('"')[0]
        verify_msg = WeChatPaySigner.build_sign_message(
            "POST", "/v3/pay/transactions/native", ts, nonce, '{"a":1}')
        try:
            key.public_key().verify(base64.b64decode(sig_b64),
                                    verify_msg.encode(),
                                    padding.PKCS1v15(), hashes.SHA256())
            verified = True
        except Exception:                                     # noqa: BLE001
            verified = False
        ok("27 签名可被公钥验签", verified)

        # 回调解密
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        v3key = "0123456789abcdef0123456789abcdef"
        nonce_s = "abcdefghijkl"
        ad = "transaction"
        plain = json.dumps({"out_trade_no": "O1", "amount": {"total": 9900}})
        ct = AESGCM(v3key.encode()).encrypt(nonce_s.encode(), plain.encode(), ad.encode())
        body = json.dumps({"resource": {
            "nonce": nonce_s,
            "ciphertext": base64.b64encode(ct).decode(),
            "associated_data": ad,
        }})
        g, out = signer.verify_notify({}, body)
        ok("28 回调解密成功", g and "O1" in out, out[:60])

        g, out = signer.verify_notify({}, '{"resource":{"nonce":"x","ciphertext":"bad","associated_data":""}}')
        ok("29 坏回调被拒", not g)

        # --- Vibe Pay ---
        vp = VibePayClient("")
        ok("30 未配置即禁用", not vp.configured)
        g, m, _ = vp.create_order("O1", 9900, "书")
        ok("31 未配置下单被拒", not g, m)

        vp2 = VibePayClient("key123", "http://127.0.0.1:1")
        ok("32 配置后启用", vp2.configured)
        g, m, _ = vp2.create_order("O1", 9900, "书", timeout=2)
        ok("33 连不上如实报错", not g and "网络" in m or "HTTP" in m, m)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("=" * 60)
    print("自检完成: %d 通过, %d 失败" % (passed, failed))
    print("=" * 60)
    return failed == 0


if __name__ == "__main__":
    import sys

    sys.exit(0 if selftest() else 1)
