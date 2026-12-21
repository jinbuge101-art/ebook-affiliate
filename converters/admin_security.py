#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
后台安全核心：TOTP 双因素、密码哈希、限流、TLS 自签证书。

设计原则：
- 只用标准库 + cryptography（本机已装），不引入新依赖
- 每个能力都能独立单测，不依赖 HTTP 层
- 失败一律 fail-closed：校验不过就拒绝，绝不「降级放行」

作者：Hermes（电子书分销项目）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import os
import secrets
import struct
import threading
import time
from typing import Dict, List, Optional, Tuple

# ============================================================
# 一、密码哈希（PBKDF2-HMAC-SHA256）
# ============================================================

PBKDF2_ITERATIONS = 200_000
SALT_BYTES = 16


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """返回 `pbkdf2_sha256$迭代数$salt_b64$hash_b64`，可直接存库。

    为什么不存明文：数据库一旦泄露（备份文件外流、误传 GitHub），
    明文密码等于把后台直接送人。
    """
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (
        iterations,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    """校验密码。用 hmac.compare_digest 防时序攻击。

    兼容历史明文密码：如果 stored 不是 pbkdf2 格式，按明文比较。
    这样老库还能登录，登录成功后由调用方升级哈希。
    """
    if not isinstance(stored, str) or not stored:
        return False
    if not stored.startswith("pbkdf2_sha256$"):
        # 历史明文：定长比较也要防时序
        return hmac.compare_digest(password or "", stored)
    try:
        _, iters_s, salt_b64, hash_b64 = stored.split("$")
        iters = int(iters_s)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, iters)
    return hmac.compare_digest(dk, expected)


def needs_rehash(stored: str) -> bool:
    """判断是否该升级哈希（明文，或迭代数低于当前标准）。"""
    if not isinstance(stored, str) or not stored.startswith("pbkdf2_sha256$"):
        return True
    try:
        iters = int(stored.split("$")[1])
    except (ValueError, IndexError):
        return True
    return iters < PBKDF2_ITERATIONS


# ============================================================
# 二、TOTP 双因素（RFC 6238）
# ============================================================

TOTP_STEP = 30          # 秒
TOTP_DIGITS = 6
TOTP_WINDOW = 1         # 允许前后各 1 个窗口（时钟漂移容忍）
TOTP_SECRET_BYTES = 20  # 160 bit，RFC 4226 推荐


def generate_totp_secret() -> str:
    """生成 base32 密钥（Authenticator 能扫的格式，无 padding）。"""
    raw = secrets.token_bytes(TOTP_SECRET_BYTES)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _normalize_secret(secret: str) -> bytes:
    """base32 解码，容忍大小写、空格、缺失的 padding。"""
    s = (secret or "").strip().replace(" ", "").upper()
    pad = (-len(s)) % 8
    return base64.b32decode(s + "=" * pad)


def totp_at(secret: str, timestamp: Optional[float] = None) -> str:
    """算指定时刻的 6 位码。"""
    ts = int(timestamp if timestamp is not None else time.time())
    counter = ts // TOTP_STEP
    key = _normalize_secret(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)


def verify_totp(secret: str, code: str, timestamp: Optional[float] = None,
                window: int = TOTP_WINDOW) -> bool:
    """校验 6 位码，允许 window 个时间步的漂移。

    安全要点：
    - 只接受纯 6 位数字，防止把任意字符串喂进比较
    - 逐个窗口用 compare_digest，不用 ==
    """
    if not secret or not isinstance(code, str):
        return False
    code = code.strip().replace(" ", "")
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return False
    ts = timestamp if timestamp is not None else time.time()
    for delta in range(-window, window + 1):
        if hmac.compare_digest(totp_at(secret, ts + delta * TOTP_STEP), code):
            return True
    return False


def totp_provisioning_uri(secret: str, account: str, issuer: str = "EbookAdmin") -> str:
    """otpauth:// URI，给 Authenticator 扫码用。"""
    from urllib.parse import quote

    label = quote("%s:%s" % (issuer, account), safe="")
    return "otpauth://totp/%s?secret=%s&issuer=%s&algorithm=SHA1&digits=%d&period=%d" % (
        label, secret, quote(issuer, safe=""), TOTP_DIGITS, TOTP_STEP,
    )


def totp_qr_png(secret: str, account: str, issuer: str = "EbookAdmin") -> Optional[bytes]:
    """生成二维码 PNG 字节。qrcode 没装就返回 None（调用方降级显示密钥文本）。"""
    try:
        import qrcode
    except ImportError:
        return None
    img = qrcode.make(totp_provisioning_uri(secret, account, issuer))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_recovery_codes(count: int = 8) -> List[str]:
    """一次性恢复码。手机丢了用它进后台，每个只能用一次。"""
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(5).upper()      # 10 位 hex
        codes.append("%s-%s" % (raw[:5], raw[5:]))
    return codes


def hash_recovery_code(code: str) -> str:
    """恢复码只存哈希，不存明文（和密码同理）。"""
    return hashlib.sha256((code or "").strip().upper().encode("utf-8")).hexdigest()


# ============================================================
# 三、登录限流（滑动窗口 + 账号级锁定）
# ============================================================

class RateLimiter:
    """按 key 限流。线程安全，内存态（重启清零，可接受）。

    两层：
    - IP 层：每分钟最多 `per_minute` 次尝试（防撞库）
    - 账号层：连续失败 `max_fails` 次锁定 `lock_seconds` 秒（防定向爆破）
    """

    def __init__(self, per_minute: int = 20, max_fails: int = 5,
                 lock_seconds: int = 300, window: int = 60):
        self.per_minute = per_minute
        self.max_fails = max_fails
        self.lock_seconds = lock_seconds
        self.window = window
        self._lock = threading.Lock()
        self._hits: Dict[str, List[float]] = {}
        self._fails: Dict[str, Tuple[int, float]] = {}   # key -> (连续失败数, 锁定到)
        self._cleanup_at = time.time() + 300

    def _gc(self, now: float) -> None:
        if now < self._cleanup_at:
            return
        self._cleanup_at = now + 300
        cutoff = now - self.window * 2
        for k in [k for k, v in self._hits.items() if not v or v[-1] < cutoff]:
            self._hits.pop(k, None)
        for k in [k for k, (_, until) in self._fails.items()
                  if until and until < now and now - until > self.lock_seconds]:
            self._fails.pop(k, None)

    def check(self, key: str) -> Tuple[bool, str, int]:
        """返回 (是否放行, 原因, 建议等待秒数)。"""
        now = time.time()
        with self._lock:
            self._gc(now)
            # 账号锁定优先
            fails, until = self._fails.get(key, (0, 0.0))
            if until and now < until:
                return False, "locked", int(until - now) + 1
            # 滑动窗口
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if len(hits) >= self.per_minute:
                wait = int(self.window - (now - hits[0])) + 1
                return False, "rate_limited", max(wait, 1)
            hits.append(now)
            self._hits[key] = hits
            return True, "ok", 0

    def record_failure(self, key: str) -> None:
        now = time.time()
        with self._lock:
            fails, until = self._fails.get(key, (0, 0.0))
            if until and now >= until:
                fails = 0
            fails += 1
            if fails >= self.max_fails:
                self._fails[key] = (fails, now + self.lock_seconds)
            else:
                self._fails[key] = (fails, 0.0)

    def record_success(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)

    def remaining_lock(self, key: str) -> int:
        with self._lock:
            fails, until = self._fails.get(key, (0, 0.0))
            return max(0, int(until - time.time())) if until else 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
            self._fails.pop(key, None)


# ============================================================
# 四、TLS 自签证书
# ============================================================

def generate_self_signed_cert(cert_path: str, key_path: str,
                              common_name: str = "localhost",
                              days: int = 825,
                              san: Optional[List[str]] = None) -> Tuple[bool, str]:
    """生成自签证书。

    自签能解决「令牌明文过网」，但浏览器会警告 —— 生产环境应换 Let's Encrypt
    或商业证书。这里只是让「不裸奔」成为默认，而不是逼用户去配 CA。
    """
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        return False, "未安装 cryptography，无法生成自签证书"

    from datetime import datetime, timedelta, timezone

    try:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "EbookAdmin Self-Signed"),
        ])
        names = san or ["localhost", "127.0.0.1"]
        alt = []
        for n in names:
            try:
                import ipaddress
                alt.append(x509.IPAddress(ipaddress.ip_address(n)))
            except ValueError:
                alt.append(x509.DNSName(n))

        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )

        for path, data in [
            (key_path, key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption())),
            (cert_path, cert.public_bytes(serialization.Encoding.PEM)),
        ]:
            d = os.path.dirname(os.path.abspath(path))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        # 私钥收紧权限（Windows 上 chmod 效果有限，但仍设一下）
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return True, "证书已生成：%s（有效期 %d 天）" % (cert_path, days)
    except Exception as e:                                    # noqa: BLE001
        return False, "生成证书失败：%s" % e


def wrap_socket_tls(server, cert_path: str, key_path: str):
    """给 HTTPServer 套 TLS。返回 (是否成功, 消息)。"""
    import ssl

    if not (os.path.isfile(cert_path) and os.path.isfile(key_path)):
        return False, "证书或私钥文件不存在"
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2      # 禁掉 TLS 1.0/1.1
    try:
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    except (ssl.SSLError, OSError) as e:
        return False, "加载证书失败：%s" % e
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return True, "TLS 已启用（最低 TLS 1.2）"


# ============================================================
# 五、自检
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
    print("admin_security 自检")
    print("=" * 60)

    # --- 密码 ---
    h = hash_password("TestPass123!")
    ok("1 哈希格式", h.startswith("pbkdf2_sha256$"), h[:30])
    ok("2 正确密码通过", verify_password("TestPass123!", h))
    ok("3 错误密码拒绝", not verify_password("wrong", h))
    ok("4 空密码拒绝", not verify_password("", h))
    ok("5 同一密码两次哈希不同（有盐）", hash_password("x") != hash_password("x"))
    ok("6 明文密码兼容", verify_password("legacy123", "legacy123"))
    ok("7 明文错密码拒绝", not verify_password("bad", "legacy123"))
    ok("8 明文需升级", needs_rehash("legacy123"))
    ok("9 新哈希不需升级", not needs_rehash(h))
    ok("10 损坏哈希不崩", not verify_password("x", "pbkdf2_sha256$bad$bad$bad"))

    # --- TOTP ---
    secret = generate_totp_secret()
    ok("11 密钥长度", len(secret) == 32, str(len(secret)))
    code = totp_at(secret, 1700000000)
    ok("12 码格式 6 位", len(code) == 6 and code.isdigit(), code)
    ok("13 同刻同码", totp_at(secret, 1700000000) == code)
    ok("14 校验通过", verify_totp(secret, code, timestamp=1700000000))
    ok("15 错误码拒绝", not verify_totp(secret, "000000", timestamp=1700000000)
       or code == "000000")
    ok("16 前后漂移容忍", verify_totp(secret, code, timestamp=1700000000 + 30))
    ok("17 超出窗口拒绝", not verify_totp(secret, code, timestamp=1700000000 + 300))
    ok("18 非数字拒绝", not verify_totp(secret, "abcdef", timestamp=1700000000))
    ok("19 空码拒绝", not verify_totp(secret, "", timestamp=1700000000))
    ok("20 密钥带空格容忍", verify_totp(" ".join([secret[:4], secret[4:]]), code,
                                    timestamp=1700000000))

    # RFC 6238 标准测试向量（SHA1, 8 位）——用我们自己的实现验一次
    # 密钥 "12345678901234567890" 的 base32
    rfc_secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    # 59 秒时 8 位码应为 94287082，我们取 6 位即后 6 位
    c59 = totp_at(rfc_secret, 59)
    ok("21 RFC6238 向量(6位)", c59 == "287082", c59)

    uri = totp_provisioning_uri(secret, "admin")
    ok("22 otpauth URI", uri.startswith("otpauth://totp/") and secret in uri, uri[:50])

    codes = generate_recovery_codes(8)
    ok("23 恢复码 8 个", len(codes) == 8)
    ok("24 恢复码格式", all("-" in c and len(c) == 11 for c in codes), codes[0])
    ok("25 恢复码哈希可校验",
       hash_recovery_code(codes[0]) == hash_recovery_code(codes[0].lower()))

    # --- 限流 ---
    rl = RateLimiter(per_minute=3, max_fails=2, lock_seconds=2)
    ok("26 首次放行", rl.check("ip1")[0])
    rl.check("ip1"); rl.check("ip1")
    ok("27 超频拒绝", not rl.check("ip1")[0])
    ok("28 拒绝原因是限流", rl.check("ip1")[1] == "rate_limited")

    rl2 = RateLimiter(per_minute=100, max_fails=2, lock_seconds=2)
    rl2.check("acct")
    rl2.record_failure("acct")
    ok("29 一次失败未锁", rl2.check("acct")[0])
    rl2.record_failure("acct")
    ok("30 两次失败锁定", not rl2.check("acct")[0])
    ok("31 锁定原因", rl2.check("acct")[1] == "locked")
    rl2.record_success("acct")
    ok("32 成功解锁", rl2.check("acct")[0])

    # --- TLS ---
    tmpdir = tempfile.mkdtemp(prefix="tlstest_")
    try:
        cp, kp = os.path.join(tmpdir, "c.pem"), os.path.join(tmpdir, "k.pem")
        good, msg = generate_self_signed_cert(cp, kp)
        ok("33 自签证书生成", good and os.path.isfile(cp) and os.path.isfile(kp), msg)

        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            ctx.load_cert_chain(certfile=cp, keyfile=kp)
            loaded = True
        except Exception as e:                                # noqa: BLE001
            loaded = False
            msg = str(e)
        ok("34 证书可被 ssl 加载", loaded, msg if not loaded else "")

        bad, _ = wrap_socket_tls(type("S", (), {"socket": None})(), "/nope.crt", "/nope.key")
        ok("35 缺证书文件被拒", not bad)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("=" * 60)
    print("自检完成: %d 通过, %d 失败" % (passed, failed))
    print("=" * 60)
    return failed == 0


if __name__ == "__main__":
    import sys

    sys.exit(0 if selftest() else 1)
