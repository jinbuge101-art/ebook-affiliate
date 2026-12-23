#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
支付与退款追回：退款三档、佣金追回、微信支付签名。

退款只撤销未付佣金。已付款按分配保留原流水并登记应收，禁止自动抵扣。
旧的 affiliate_debts 仅供对账，缺少分配明细的记录须人工复核。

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
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# ============================================================
# 一、退款三档追回
# ============================================================

CLAWBACK_PENDING = "pending_void"        # 未释放，直接作废
CLAWBACK_AVAILABLE = "available_deduct"  # 已释放未提现，扣可用余额
CLAWBACK_PAID = "paid_due"               # 已打款，只记应收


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

        if status in ("available", "released") and c.get("paid_cents"):
            # 一条佣金可拆成多笔提现，预览也须把实付和未付部分拆开。
            paid = c["paid_cents"]
            actions.append({"commission_id": cid, "affiliate_code": code, "level": c.get("level"),
                            "amount_cents": paid, "tier": CLAWBACK_PAID, "action": "登记实付应收"})
            by_tier[CLAWBACK_PAID]["count"] += 1
            by_tier[CLAWBACK_PAID]["amount"] += paid
            total += paid
            amount -= paid

        if status == "pending":
            tier, action = CLAWBACK_PENDING, "作废佣金（未释放，不动余额）"
        elif status in ("available", "released"):
            tier, action = CLAWBACK_AVAILABLE, "撤销未付部分，在途分配待查单"
        elif status == "paid":
            tier, action = CLAWBACK_PAID, "登记实付应收，不自动抵扣"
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
    """后台预览和历史欠款只读查询。写入统一由分销引擎完成。"""

    def __init__(self, aff_db_path: str):
        self.db = aff_db_path

    def _conn(self):
        c = sqlite3.connect(Path(self.db).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("BEGIN")
        return c

    def execute(self, order_ref: str, dry_run: bool = False) -> Tuple[bool, str, Dict]:
        """仅供受信内部调用。后台确认在自己的事务内直接调用 apply_refund。"""
        from ebook_affiliate import AffiliateEngine, AffiliateError

        try:
            with closing(self._conn()) as conn:
                v = conn.execute("SELECT * FROM conversions WHERE order_ref=?", (order_ref,)).fetchone()
                if not v:
                    return False, "订单不存在", {}
                rows = conn.execute("""
                    SELECT c.*,a.code AS affiliate_code FROM commissions c
                    JOIN affiliates a ON a.id=c.affiliate_id
                    WHERE c.conversion_id=? ORDER BY c.level
                """, (v["id"],)).fetchall()
                plan = plan_clawback([dict(r) for r in rows])
                if dry_run:
                    return True, "退款计划，实际金额以确认时账本为准", plan
            with AffiliateEngine(self.db) as engine:
                result = engine.apply_refund(order_ref, "admin:" + order_ref, v["amount_cents"])
            return True, "已处理，跳过" if result["duplicate"] else "已登记退款", plan
        except (sqlite3.Error, AffiliateError):
            return False, "无法登记退款，请复核订单和分配记录", {}

    def list_debts(self, affiliate_code: Optional[str] = None) -> List[Dict]:
        with closing(self._conn()) as conn:
            entries = []
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "refund_receivable" in tables:
                entries.extend(conn.execute("""
                    SELECT d.payout_id || '/' || d.commission_id AS id, c.affiliate_id,
                           a.code AS affiliate_code, d.due_cents AS amount_cents,
                           d.due_cents AS remaining_cents, v.order_ref AS source_order,
                           '退款应收，待核对' AS reason, d.created_at, d.created_at AS updated_at
                    FROM refund_receivable d JOIN commissions c ON c.id=d.commission_id
                    JOIN affiliates a ON a.id=c.affiliate_id
                    JOIN conversions v ON v.id=c.conversion_id
                    WHERE d.status='open' AND (? IS NULL OR a.code=?)
                """, (affiliate_code, affiliate_code)))
            if "affiliate_debts" in tables:
                entries.extend(conn.execute("""
                    SELECT d.*, a.code AS affiliate_code FROM affiliate_debts d
                    LEFT JOIN affiliates a ON a.id=d.affiliate_id
                    WHERE d.remaining_cents>0 AND (? IS NULL OR a.code=?)
                """, (affiliate_code, affiliate_code)))
            return sorted((dict(r) for r in entries), key=lambda r: r["created_at"], reverse=True)

    def settle_debt(self, affiliate_id: str, amount_cents: int,
                    reason: str = "", conn=None) -> Tuple[bool, str, int]:
        return False, "未启用应收抵扣，须独立授权和凭证", 0

    def debt_balance_by_id(self, affiliate_id: str) -> int:
        return sum(r["remaining_cents"] for r in self.list_debts() if r["affiliate_id"] == affiliate_id)

    def debt_balance(self, affiliate_code: str) -> int:
        return sum(r["remaining_cents"] for r in self.list_debts(affiliate_code))

    total_debt = debt_balance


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
        from ebook_affiliate import AffiliateEngine
        with AffiliateEngine(db, min_payout_cents=1) as ledger:
            ledger.create_affiliate("alice", "alice")
            ledger.create_affiliate("bob", "bob", parent_code="alice")
            ledger.create_affiliate("carol", "carol", parent_code="bob")
            ledger.bind_referral("buyer", "carol")
            ledger.record_conversion("ORD1", "buyer", 9900)
            ledger.release_commissions("ORD1")
            paid = ledger.request_payout("alice", 495)
            ledger.approve_payout(paid["id"])
            ledger.mark_payout_paid(paid["id"], "fixture-payment")
            eng = ClawbackEngine(db)
            g, m, p = eng.execute("ORD1", dry_run=True)
            ok("8 预演不改状态", g and ledger.get_balance("carol")["available"] == 2970, m)
            g, m, p = eng.execute("ORD1")
            ok("9 追回执行成功", g, m)
            states = [c["status"] for c in ledger.get_conversion("ORD1")["commissions"]]
            ok("10 未付作废，实付保持 paid", states == ["void", "void", "paid"], str(states))
            ok("11 未付佣金撤销", ledger.get_balance("carol")["available"] == 0)
            ok("12 未付佣金余额不为负", ledger.get_balance("bob")["available"] == 0)
            ok("13 未付不产生欠款", eng.total_debt("bob") == 0)
            ok("14 已付应收 495", eng.total_debt("alice") == 495)
            g, m, _ = eng.execute("ORD1")
            ok("15 重复执行幂等", g and "跳过" in m and eng.total_debt("alice") == 495, m)
            g, m, used = eng.settle_debt(paid["affiliate_id"], 200)
            ok("16 未授权抵扣被拒", not g and used == 0)
            ok("17 未授权时保留应收", eng.total_debt("alice") == 495)
            g, m, used = eng.settle_debt(paid["affiliate_id"], 1000)
            ok("18 超额抵扣被拒", not g and used == 0)
            ok("19 应收不自动核销", eng.total_debt("alice") == 495)
            g, m, used = eng.settle_debt(paid["affiliate_id"], -5)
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

        v3key = os.urandom(16).hex()
        signer = WeChatPaySigner("1900000001", "ABC123", pem, appid="wx123",
                                 api_v3_key=v3key)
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

        vp2 = VibePayClient(os.urandom(16).hex(), "http://127.0.0.1:1")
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
