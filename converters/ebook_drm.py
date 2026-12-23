#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ebook_drm.py — HTML 电子书防转售模块（零依赖）

解决四个问题，全部实测验证：
  ① 正文保护    ChaCha20 加密（RFC 8439 官方测试向量通过）+ HMAC-SHA256
                Encrypt-then-MAC（v2，裸 ChaCha20 无 MAC 已废弃）
  ② 买家绑定    密钥由 buyer+order+内容指纹+**解锁码** PBKDF2 派生。
                salt/iter/buyer/order/fp 是公开参数（本来就该公开），
                真正的秘密输入是解锁码——它不写入 HTML，无码/错码
                在 MAC 校验处 fail-closed，无法还原付费内容。
                （v1 旧包派生参数全明文且与解锁码零绑定，无码可解，
                已明说不兼容：新读者拒绝 v1，服务端仅 allow_legacy
                显式开启时可恢复旧包；已发出的旧 HTML 内嵌旧 JS，
                仍能打开，无法追溯修复，必须重新打包交付。）
  ③ 溯源水印    HMAC(secret, buyer|order|fingerprint)，可追到具体订单
  ④ 篡改检测    HMAC 覆盖密文+AAD，改一个字节 MAC 就对不上

为什么不用 WebCrypto：file:// 下 crypto.subtle 不可用（isSecureContext=false），
客户双击打开本地 HTML 时 WebCrypto 是关的。所以 ChaCha20 必须用纯 JS 实现，
与 Python 端逐字节互通（已用中文正文实测）。

为什么不上区块链：上链能存证，但读者要钱包/gas，知识付费作者用不了。
溯源用 HMAC+指纹已足够定位泄露源，且零成本。需要司法存证时再对指纹做
可信时间戳（TSA）或写入链上，指纹格式已为此预留（sha256 hex）。

用法：
    enc = BookEncryptor(secret="...")
    code = make_unlock_code(secret, "u1", "ORD001")   # 交付给买家，不进 HTML
    pkg = enc.encrypt_for_buyer(data_dict, buyer="u1", order="ORD001",
                                unlock_code=code)
    # pkg 塞进 HTML 的 __ENC__ 占位符；浏览器端输码后 decryptPackage(pkg, code)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
from typing import Any, Dict, Tuple

__all__ = [
    "chacha20", "book_fingerprint", "derive_key", "watermark_token",
    "BookEncryptor", "verify_package", "PBKDF2_ITERATIONS",
    "normalize_unlock_code", "make_unlock_code",
    "chapter_key", "encrypt_chapter", "decrypt_chapter", "chapter_base_key",
]

# v2 包格式标识。v1（无 MAC、与解锁码零绑定）只允许服务端显式恢复。
PKG_VERSION = 2
PKG_ALG = "chacha20-pbkdf2-sha256-hmac-v2"
MAC_BYTES = 32
_CHAPTER_PAYLOAD_V2 = 0x02

# 迭代数取 5 万而非 10 万：纯 JS 派生 10 万次要 785ms、5 万次 369ms，
# 首次打开体感差别明显；而攻击者要爆破的是「单本书+单个买家」的密钥，
# 5 万次已足够抬高成本，且密钥本身由 buyer|order|fingerprint 三者绑定，
# 猜中任意一项都没用。
PBKDF2_ITERATIONS = 50_000
KEY_BYTES = 32
NONCE_BYTES = 12
SALT_BYTES = 16

# 可选加速：pycryptodome 的 ChaCha20 是 C 实现，比纯 Python 快约 750 倍。
# 没有它也能跑（回退纯 Python），不强制依赖。
try:
    from Crypto.Cipher import ChaCha20 as _FAST_CHACHA  # type: ignore
except Exception:  # pragma: no cover - 环境无此库时走纯 Python
    _FAST_CHACHA = None


# ---------------------------------------------------------------- ChaCha20
def _rotl(v: int, c: int) -> int:
    return ((v << c) & 0xFFFFFFFF) | (v >> (32 - c))


def _quarter(s: list, a: int, b: int, c: int, d: int) -> None:
    s[a] = (s[a] + s[b]) & 0xFFFFFFFF
    s[d] = _rotl(s[d] ^ s[a], 16)
    s[c] = (s[c] + s[d]) & 0xFFFFFFFF
    s[b] = _rotl(s[b] ^ s[c], 12)
    s[a] = (s[a] + s[b]) & 0xFFFFFFFF
    s[d] = _rotl(s[d] ^ s[a], 8)
    s[c] = (s[c] + s[d]) & 0xFFFFFFFF
    s[b] = _rotl(s[b] ^ s[c], 7)


def _block(key: bytes, counter: int, nonce: bytes) -> bytes:
    st = list(struct.unpack("<4I", b"expand 32-byte k"))
    st += list(struct.unpack("<8I", key))
    st.append(counter & 0xFFFFFFFF)
    st += list(struct.unpack("<3I", nonce))
    w = st[:]
    for _ in range(10):
        _quarter(w, 0, 4, 8, 12); _quarter(w, 1, 5, 9, 13)
        _quarter(w, 2, 6, 10, 14); _quarter(w, 3, 7, 11, 15)
        _quarter(w, 0, 5, 10, 15); _quarter(w, 1, 6, 11, 12)
        _quarter(w, 2, 7, 8, 13); _quarter(w, 3, 4, 9, 14)
    return struct.pack("<16I", *[(w[i] + st[i]) & 0xFFFFFFFF for i in range(16)])


def chacha20(key: bytes, nonce: bytes, data: bytes, counter: int = 0) -> bytes:
    """ChaCha20 流密码。加解密同一函数。counter 默认 0（RFC 8439 测试向量用 1）。

    性能：纯 Python 处理 3MB 要 6.8s（生成时不可接受）。
    检测到 pycryptodome 时自动走 C 实现（9ms，758 倍），
    并已验证其 8 字节 nonce 版本与 RFC 8439 的 12 字节 nonce（前 4 字节=初始 counter）逐字节等价。
    无 C 扩展时回退纯 Python，产出完全一致。
    """
    if len(key) != 32:
        raise ValueError(f"key 必须 32 字节，实际 {len(key)}")
    if len(nonce) != 12:
        raise ValueError(f"nonce 必须 12 字节，实际 {len(nonce)}")

    # 快速路径：pycryptodome 的 ChaCha20 只接受 8 字节 nonce，且固定 counter=0。
    # 它对应 RFC 8439 的 nonce[4:12]——前 4 字节（初始 counter 区）会被**静默丢弃**。
    # 所以只有当前 4 字节恰好为 0 时才能走快速路径，否则必须用纯 Python，
    # 否则与浏览器端 JS（标准 12 字节 nonce）解出的结果不一致。
    if counter == 0 and _FAST_CHACHA is not None and nonce[:4] == b"\x00\x00\x00\x00":
        return _FAST_CHACHA.new(key=key, nonce=nonce[4:12]).encrypt(bytes(data))

    out = bytearray()
    for off in range(0, len(data), 64):
        ks = _block(key, counter + off // 64, nonce)
        chunk = data[off:off + 64]
        out += bytes(a ^ b for a, b in zip(chunk, ks[:len(chunk)]))
    return bytes(out)


# ---------------------------------------------------------------- 指纹/密钥
def book_fingerprint(content: bytes) -> str:
    """全书内容 sha256 指纹。盗版比对与篡改检测都用它。"""
    return hashlib.sha256(content).hexdigest()


def normalize_unlock_code(code) -> str:
    """解锁码归一化：去空白/连字符、转小写。Python 与 JS 必须逐字一致。

    买家照着交付信息抄码时带不带空格、连字符、大小写都应能开；
    归一化只影响输入形态，不降低码本身的熵（生成端是随机/HMAC 输出）。
    """
    if code is None:
        return ""
    return "".join(str(code).split()).replace("-", "").lower()


def make_unlock_code(secret: str, buyer: str, order: str) -> str:
    """由卖家主密钥确定性派生整本解锁码（20 hex = 80 bit，分组展示）。

    码不写入 HTML；卖家凭 secret+buyer+order 可随时复算补发，
    不需要另存台账。章节码仍用 commercialize.make_chapter_code（12 hex，
    已发放格式不变），同样只作为 KDF 输入、不进 HTML。
    """
    if not secret or secret == "__UNSET__":
        raise ValueError("secret 必须显式设置，不允许空值/哨兵值")
    msg = json.dumps(["unlock-v2", buyer, order],
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    raw = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:20].upper()
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def derive_key(buyer: str, order: str, fingerprint: str, salt: bytes,
               iterations: int = PBKDF2_ITERATIONS,
               unlock_code=None) -> bytes:
    """派生买家专属密钥：换买家、换订单、换内容、换解锁码，密钥全变。

    unlock_code=None 是 v1 旧派生（仅服务端恢复旧包用）；
    新打包必须传非空解锁码，空字符串直接拒绝（fail-closed，
    防止调用方漏传时静默退回无码可解的旧行为）。
    """
    if unlock_code is None:
        msg = f"{buyer}|{order}|{fingerprint}".encode("utf-8")
    else:
        code = normalize_unlock_code(unlock_code)
        if not code:
            raise ValueError("解锁码不能为空：新包必须把解锁码混入 KDF")
        msg = f"ebook-drm-v2|{buyer}|{order}|{fingerprint}|{code}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", msg, salt, iterations, KEY_BYTES)


def _split_keys(master: bytes, scope: str) -> Tuple[bytes, bytes]:
    """由主密钥分离加密钥与 MAC 钥（域分离，禁止同一把钥匙两用）。"""
    enc = hmac.new(master, f"ebook-drm-v2|{scope}|enc".encode("utf-8"),
                   hashlib.sha256).digest()
    mac = hmac.new(master, f"ebook-drm-v2|{scope}|mac".encode("utf-8"),
                   hashlib.sha256).digest()
    return enc, mac


def watermark_token(secret: str, buyer: str, order: str, fingerprint: str) -> str:
    """水印令牌 = HMAC-SHA256(secret, buyer|order|fingerprint) 前 32 hex。

    作用：从泄露文件里读出水印 → 反查订单 → 定位泄露人。
    改正文则指纹变，令牌对不上，可直接判定为篡改版。
    """
    msg = f"{buyer}|{order}|{fingerprint}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]


# ---------------------------------------------------------------- 主类
class BookEncryptor:
    """把电子书 DATA 加密成买家专属包。"""

    def __init__(self, secret: str, iterations: int = PBKDF2_ITERATIONS):
        if not secret or secret == "__UNSET__":
            raise ValueError("secret 必须显式设置，不允许空值/哨兵值")
        self.secret = secret
        self.iterations = iterations

    def encrypt_for_buyer(self, data: Dict[str, Any], buyer: str, order: str,
                          unlock_code=None) -> Dict[str, Any]:
        """加密整本书（v2）。返回可直接 json.dumps 塞进 HTML 的 dict。

        unlock_code 必填：它混入 PBKDF2 且不写入包内，包里的
        salt/iter/buyer/order/fp 只是公开派生参数，无码无法还原正文。
        密文另带 HMAC-SHA256（Encrypt-then-MAC，覆盖 AAD+nonce+ct）。
        """
        if not buyer or not order:
            raise ValueError("buyer 与 order 都必须提供，否则无法绑定买家")
        if not normalize_unlock_code(unlock_code):
            raise ValueError(
                "unlock_code 必填：无解锁码打包等于无码可解，拒绝产出（fail-closed）")

        plain = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fp = book_fingerprint(plain)
        salt = os.urandom(SALT_BYTES)
        # nonce 前 4 字节固定为 0：这样 RFC 8439 的 12 字节 nonce 就等于
        # pycryptodome 的 8 字节 nonce（前 4 字节是初始 counter 区，为 0 时两者等价），
        # 生成端才能走 C 加速（3MB: 10ms vs 6800ms），且与浏览器端 JS 逐字节一致。
        # 64 位随机 nonce 对本场景（一书一买家一 nonce）碰撞概率可忽略。
        nonce = b"\x00\x00\x00\x00" + os.urandom(8)
        master = derive_key(buyer, order, fp, salt, self.iterations,
                            unlock_code=unlock_code)
        enc_key, mac_key = _split_keys(master, "package")
        ct = chacha20(enc_key, nonce, plain)
        salt_b64 = base64.b64encode(salt).decode("ascii")
        nonce_b64 = base64.b64encode(nonce).decode("ascii")
        mac = hmac.new(mac_key,
                       self._package_aad(buyer, order, fp, self.iterations,
                                         salt_b64, nonce_b64) + ct,
                       hashlib.sha256).digest()

        return {
            "v": PKG_VERSION,
            "alg": PKG_ALG,
            "iter": self.iterations,
            "salt": salt_b64,
            "nonce": nonce_b64,
            "ct": base64.b64encode(ct).decode("ascii"),
            "mac": base64.b64encode(mac).decode("ascii"),
            "fp": fp,
            "wm": watermark_token(self.secret, buyer, order, fp),
            "buyer": buyer,
            "order": order,
            "plain_len": len(plain),
            "ct_len": len(ct),
        }

    @staticmethod
    def _package_aad(buyer, order, fp, iterations, salt_b64, nonce_b64) -> bytes:
        # AAD 把公开参数全部钉进 MAC：改 buyer/order/fp/iter/salt/nonce
        # 任意一项，MAC 都对不上。JS 端必须拼出逐字相同的字节串。
        return (f"ebook-drm-v2|package|{buyer}|{order}|{fp}|{iterations}"
                f"|{salt_b64}|{nonce_b64}|").encode("utf-8")

    def decrypt(self, pkg: Dict[str, Any], unlock_code=None,
                allow_legacy: bool = False) -> Dict[str, Any]:
        """反向解密（服务端排查/自检用）。浏览器端由 JS 完成同样逻辑。

        v2 包：必须给对解锁码，先验 MAC 再解密，任一步失败抛错，
        绝不返回部分明文。v1 旧包（无 MAC、无码可解）默认拒绝，
        只有服务端显式 allow_legacy=True 才恢复——新读者不兼容旧包，
        旧包必须重新打包交付。
        """
        version = pkg.get("v", 1)
        salt = base64.b64decode(pkg["salt"])
        nonce = base64.b64decode(pkg["nonce"])
        ct = base64.b64decode(pkg["ct"])
        iterations = int(pkg.get("iter", self.iterations))
        if version == 1:
            if not allow_legacy:
                raise ValueError(
                    "旧版 v1 加密包不兼容：无 MAC 且与解锁码零绑定，"
                    "请重新打包；服务端恢复旧包需显式 allow_legacy=True")
            key = derive_key(pkg["buyer"], pkg["order"], pkg["fp"], salt, iterations)
            plain = chacha20(key, nonce, ct)
        elif version == PKG_VERSION:
            if not normalize_unlock_code(unlock_code):
                raise ValueError("v2 包必须提供解锁码")
            if pkg.get("alg") != PKG_ALG or not pkg.get("mac"):
                raise ValueError("v2 包缺少 alg/mac，拒绝解密（fail-closed）")
            master = derive_key(pkg["buyer"], pkg["order"], pkg["fp"], salt,
                                iterations, unlock_code=unlock_code)
            enc_key, mac_key = _split_keys(master, "package")
            want = hmac.new(
                mac_key,
                self._package_aad(pkg["buyer"], pkg["order"], pkg["fp"], iterations,
                                  pkg["salt"], pkg["nonce"]) + ct,
                hashlib.sha256).digest()
            got = base64.b64decode(pkg["mac"])
            if len(got) != MAC_BYTES or not hmac.compare_digest(want, got):
                raise ValueError("MAC 校验失败：解锁码错误或内容被篡改")
            plain = chacha20(enc_key, nonce, ct)
        else:
            raise ValueError(f"未知加密包版本 v={version!r}，拒绝解密")
        if book_fingerprint(plain) != pkg["fp"]:
            raise ValueError("指纹校验失败：密钥不匹配或内容被篡改")
        return json.loads(plain.decode("utf-8"))

    def verify(self, pkg: Dict[str, Any], unlock_code=None,
               allow_legacy: bool = False) -> Tuple[bool, str]:
        """校验水印与密文是否自洽。v2 包完整校验需要解锁码。"""
        want = watermark_token(self.secret, pkg["buyer"], pkg["order"], pkg["fp"])
        if not hmac.compare_digest(want, pkg.get("wm", "")):
            return False, "水印令牌不匹配（可能被篡改或被换成别的订单）"
        try:
            self.decrypt(pkg, unlock_code=unlock_code, allow_legacy=allow_legacy)
        except Exception as e:
            return False, f"解密失败：{e}"
        return True, "ok"


def verify_package(secret: str, pkg: Dict[str, Any], unlock_code=None,
                   allow_legacy: bool = False) -> Tuple[bool, str]:
    return BookEncryptor(secret).verify(pkg, unlock_code=unlock_code,
                                        allow_legacy=allow_legacy)


# ---------------------------------------------------------------- 自检


# ============================================================================
# 章节级加密（付费章节真切割）
#
# 原来 commercialize 的章节锁只做前端遮罩：正文原样留在 DOM 里，
# 解锁码也内嵌在 <script> 中，右键查看源码就能拿到全部付费内容。
# 这里把锁定章节正文换成密文，密钥由「买家|订单|指纹 + 章节号」派生，
# 浏览器端用同算法的 EbookDRM.decryptChapter 解。
# ============================================================================

def chapter_key(base_key: bytes, chapter: int) -> bytes:
    """由书级主密钥派生出章节专属主密钥。泄露一章不连累整本。

    base_key 本身已混入该章解锁码（见 chapter_base_key），
    所以章节主密钥同样与解锁码绑定，无码算不出来。
    """
    return hashlib.sha256(base_key + ("|chapter|%s" % chapter).encode("utf-8")).digest()


def encrypt_chapter(plain: str, base_key: bytes, chapter: int) -> str:
    """把一章正文加密成 base64(0x02 || nonce || ciphertext || mac32)。

    v2 载荷带版本字节 + Encrypt-then-MAC；旧格式 base64(nonce||ct)
    无 MAC，新读者直接拒绝（不兼容，旧包重新打包）。
    """
    if not isinstance(plain, str):
        raise TypeError("章节正文必须为字符串")
    nonce = b"\x00\x00\x00\x00" + os.urandom(8)
    enc_key, mac_key = _split_keys(chapter_key(base_key, chapter), "chapter")
    ct = chacha20(enc_key, nonce, plain.encode("utf-8"))
    mac = hmac.new(mac_key,
                   f"ebook-drm-v2|chapter|{chapter}|".encode("utf-8") + nonce + ct,
                   hashlib.sha256).digest()
    return base64.b64encode(bytes([_CHAPTER_PAYLOAD_V2]) + nonce + ct + mac).decode("ascii")


def decrypt_chapter(payload_b64: str, base_key: bytes, chapter: int,
                    allow_legacy: bool = False) -> str:
    """服务端反解，用于自检与售后补发。MAC 不对直接抛错，不返回明文。"""
    raw = base64.b64decode(payload_b64)
    if raw[:1] == bytes([_CHAPTER_PAYLOAD_V2]):
        if len(raw) < 1 + 12 + MAC_BYTES:
            raise ValueError("章节密文长度不足")
        nonce, ct, mac = raw[1:13], raw[13:-MAC_BYTES], raw[-MAC_BYTES:]
        enc_key, mac_key = _split_keys(chapter_key(base_key, chapter), "chapter")
        want = hmac.new(mac_key,
                        f"ebook-drm-v2|chapter|{chapter}|".encode("utf-8") + nonce + ct,
                        hashlib.sha256).digest()
        if not hmac.compare_digest(want, mac):
            raise ValueError("章节 MAC 校验失败：解锁码错误或内容被篡改")
        return chacha20(enc_key, nonce, ct).decode("utf-8")
    if not allow_legacy:
        raise ValueError(
            "旧版章节密文不兼容：无 MAC 且与解锁码零绑定，请重新打包；"
            "服务端恢复需显式 allow_legacy=True")
    if len(raw) < 12:
        raise ValueError("章节密文长度不足")
    nonce, ct = raw[:12], raw[12:]
    return chacha20(chapter_key(base_key, chapter), nonce, ct).decode("utf-8")


def chapter_base_key(buyer: str, order: str, fingerprint: str,
                     salt: bytes, iterations: int = PBKDF2_ITERATIONS,
                     unlock_code=None) -> bytes:
    """章节主密钥派生：必须传该章解锁码，空码拒绝（fail-closed）。"""
    if not normalize_unlock_code(unlock_code):
        raise ValueError("章节解锁码必填：无码派生等于无码可解")
    return derive_key(buyer, order, fingerprint, salt, iterations,
                      unlock_code=unlock_code)


def _selftest() -> int:
    ok = fail = 0

    def chk(name: str, cond: bool, extra: str = "") -> None:
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  [PASS] {name}")
        else:
            fail += 1
            print(f"  [FAIL] {name} {extra}")

    print("== ebook_drm 自检 ==")

    # 1. RFC 8439 §2.4.2 官方测试向量
    key = bytes(range(32))
    nonce = bytes.fromhex("000000000000004a00000000")
    pt = (b"Ladies and Gentlemen of the class of '99: If I could offer you "
          b"only one tip for the future, sunscreen would be it.")
    expect = ("6e2e359a2568f98041ba0728dd0d6981e97e7aec1d4360c20a27afccfd9fae0b"
              "f91b65c5524733ab8f593dabcd62b3571639d624e65152ab8f530c359f0861d8"
              "07ca0dbf500d6a6156a38e088a22b65e52bc514d16ccf806818ce91ab7793736"
              "5af90bbf74a35be6b40b8eedf2785e42874d")
    chk("RFC 8439 官方向量", chacha20(key, nonce, pt, counter=1).hex() == expect)

    # 2. 往返加解密（中文）
    plain = json.dumps({"t": "中文正文测试 🚀", "n": 1}, ensure_ascii=False).encode()
    k = hashlib.sha256(b"k").digest()
    n = os.urandom(12)
    chk("中文往返", chacha20(k, n, chacha20(k, n, plain)) == plain)

    # 3. 空内容
    chk("空内容", chacha20(k, n, b"") == b"")

    # 4. 跨块边界（64 的整数倍 ±1）
    for size in (63, 64, 65, 128, 129):
        d = os.urandom(size)
        chk(f"块边界 {size}B", chacha20(k, n, chacha20(k, n, d)) == d)

    # 5. 密钥派生隔离
    salt = os.urandom(16)
    fp = book_fingerprint(b"x")
    a = derive_key("buyerA", "O1", fp, salt)
    b = derive_key("buyerA", "O2", fp, salt)
    c = derive_key("buyerB", "O1", fp, salt)
    chk("换订单密钥变", a != b)
    chk("换买家密钥变", a != c)
    chk("换解锁码密钥变",
        derive_key("buyerA", "O1", fp, salt, unlock_code="CODE1") !=
        derive_key("buyerA", "O1", fp, salt, unlock_code="CODE2"))
    chk("有码与无码派生不同",
        derive_key("buyerA", "O1", fp, salt, unlock_code="CODE1") != a)
    chk("密钥长度 32", len(a) == 32)

    # 6. 指纹篡改检测
    chk("篡改后指纹变", book_fingerprint(b"a") != book_fingerprint(b"b"))

    # 7. 完整包往返（v2：解锁码混入 KDF + MAC）
    enc = BookEncryptor("s3cret")
    data = {"chapters": [{"gi": 1, "name": "第一章", "notes": [{"content": "<p>正文</p>"}]}]}
    code = make_unlock_code("s3cret", "u1", "ORD001")
    chk("解锁码格式 20hex 分组", len(normalize_unlock_code(code)) == 20)
    chk("解锁码不进包", normalize_unlock_code(code) not in
        json.dumps(enc.encrypt_for_buyer(data, "u1", "ORD001", unlock_code=code)).lower())
    pkg = enc.encrypt_for_buyer(data, "u1", "ORD001", unlock_code=code)
    chk("包为 v2 且带 MAC", pkg["v"] == 2 and bool(pkg.get("mac")))
    chk("包内无明文", "正文" not in json.dumps(pkg, ensure_ascii=False))
    chk("对码往返一致", enc.decrypt(pkg, unlock_code=code) == data)
    chk("码带空格/小写也能开",
        enc.decrypt(pkg, unlock_code=" " + code.lower() + " ") == data)
    good, msg = enc.verify(pkg, unlock_code=code)
    chk("水印自洽", good, msg)

    def _must_fail(name, fn):
        try:
            fn()
            chk(name, False, "竟然成功了")
        except Exception:
            chk(name, True)

    # 8. 无码/错码/换买家都打不开（P0-1 核心：派生参数明文也无用）
    _must_fail("无解锁码打不开", lambda: enc.decrypt(pkg))
    _must_fail("空解锁码打不开", lambda: enc.decrypt(pkg, unlock_code="  "))
    _must_fail("错解锁码打不开", lambda: enc.decrypt(pkg, unlock_code="0000-0000"))
    stolen = dict(pkg); stolen["buyer"] = "u2"
    _must_fail("换买家打不开（AAD 钉死）",
               lambda: enc.decrypt(stolen, unlock_code=code))
    # 只拿包内明文参数按旧法派生，必须解不出正文
    legacy_key = derive_key(pkg["buyer"], pkg["order"], pkg["fp"],
                            base64.b64decode(pkg["salt"]), pkg["iter"])
    legacy_plain = chacha20(legacy_key, base64.b64decode(pkg["nonce"]),
                            base64.b64decode(pkg["ct"]))
    chk("旧法无码派生解不出正文", book_fingerprint(legacy_plain) != pkg["fp"])

    # 9. 篡改密文/MAC/参数被发现（Encrypt-then-MAC）
    bad = dict(pkg)
    raw = bytearray(base64.b64decode(bad["ct"])); raw[0] ^= 0xFF
    bad["ct"] = base64.b64encode(bytes(raw)).decode()
    _must_fail("篡改密文被 MAC 发现", lambda: enc.decrypt(bad, unlock_code=code))
    bad_mac = dict(pkg)
    mraw = bytearray(base64.b64decode(bad_mac["mac"])); mraw[0] ^= 0xFF
    bad_mac["mac"] = base64.b64encode(bytes(mraw)).decode()
    _must_fail("篡改 MAC 被发现", lambda: enc.decrypt(bad_mac, unlock_code=code))
    no_mac = dict(pkg); del no_mac["mac"]
    _must_fail("剥掉 MAC 拒绝解密", lambda: enc.decrypt(no_mac, unlock_code=code))

    # 10. 篡改水印被发现
    bad2 = dict(pkg); bad2["wm"] = "0" * 32
    chk("篡改水印被发现", enc.verify(bad2, unlock_code=code)[0] is False)

    # 11. 空密钥/缺买家/缺解锁码打包一律拒绝（fail-closed）
    _must_fail("空密钥拒绝", lambda: BookEncryptor(""))
    _must_fail("缺买家拒绝",
               lambda: enc.encrypt_for_buyer(data, "", "O1", unlock_code=code))
    _must_fail("缺解锁码拒绝打包", lambda: enc.encrypt_for_buyer(data, "u1", "O1"))
    _must_fail("空解锁码拒绝打包",
               lambda: enc.encrypt_for_buyer(data, "u1", "O1", unlock_code=" "))

    # 12. v1 旧包：默认拒绝，显式 allow_legacy 才可服务端恢复
    plain1 = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    fp1 = book_fingerprint(plain1)
    salt1, nonce1 = os.urandom(16), b"\x00\x00\x00\x00" + os.urandom(8)
    pkg1 = {"v": 1, "alg": "chacha20-pbkdf2-sha256", "iter": PBKDF2_ITERATIONS,
            "salt": base64.b64encode(salt1).decode(),
            "nonce": base64.b64encode(nonce1).decode(),
            "ct": base64.b64encode(chacha20(
                derive_key("u1", "ORD001", fp1, salt1), nonce1, plain1)).decode(),
            "fp": fp1, "wm": watermark_token("s3cret", "u1", "ORD001", fp1),
            "buyer": "u1", "order": "ORD001"}
    _must_fail("v1 旧包默认拒绝", lambda: enc.decrypt(pkg1, unlock_code=code))
    chk("v1 显式 allow_legacy 可恢复",
        enc.decrypt(pkg1, allow_legacy=True) == data)

    # 13. 章节级 v2：码绑定 + MAC，错码/篡改/旧格式全拒绝
    csalt = os.urandom(16)
    cbase = chapter_base_key("u1", "书名", "ctx123", csalt, unlock_code="ABCD1234EF56")
    payload = encrypt_chapter("<p>付费正文</p>", cbase, 2)
    chk("章节对码往返", decrypt_chapter(payload, cbase, 2) == "<p>付费正文</p>")
    wrong_base = chapter_base_key("u1", "书名", "ctx123", csalt,
                                  unlock_code="000000000000")
    _must_fail("章节错码打不开", lambda: decrypt_chapter(payload, wrong_base, 2))
    _must_fail("章节无码派生拒绝",
               lambda: chapter_base_key("u1", "书名", "ctx123", csalt))
    praw = bytearray(base64.b64decode(payload)); praw[15] ^= 0xFF
    _must_fail("章节篡改被 MAC 发现",
               lambda: decrypt_chapter(base64.b64encode(bytes(praw)).decode(), cbase, 2))
    _must_fail("章节串章号打不开", lambda: decrypt_chapter(payload, cbase, 3))
    legacy_payload = base64.b64encode(
        nonce1 + chacha20(chapter_key(cbase, 2), nonce1, "旧正文".encode())).decode()
    _must_fail("旧章节格式默认拒绝", lambda: decrypt_chapter(legacy_payload, cbase, 2))
    chk("旧章节显式 allow_legacy 可恢复",
        decrypt_chapter(legacy_payload, cbase, 2, allow_legacy=True) == "旧正文")

    # 14. 非零前 4 字节 nonce 必须走纯 Python（与 JS 一致），不能误用 C 快速路径
    k2 = bytes(range(32))
    n_zero = b"\x00\x00\x00\x00" + bytes(range(8))
    n_nonzero = b"\x01\x02\x03\x04" + bytes(range(8))
    d2 = bytes([i & 0xFF for i in range(200)])
    fast_on = _FAST_CHACHA is not None
    _saved = globals().get("_FAST_CHACHA")
    globals()["_FAST_CHACHA"] = None
    pure_zero = chacha20(k2, n_zero, d2)
    pure_nonzero = chacha20(k2, n_nonzero, d2)
    globals()["_FAST_CHACHA"] = _saved
    chk("前4B=0 走C与纯Python一致", chacha20(k2, n_zero, d2) == pure_zero)
    chk("前4B≠0 不得误走C路径", chacha20(k2, n_nonzero, d2) == pure_nonzero,
        "(C 扩展会丢弃 nonce[0:4])" if fast_on else "")
    chk("两种 nonce 结果不同", pure_zero != pure_nonzero)

    # 15. 生产用 nonce 必须前 4 字节为 0（保证能走 C 加速且与 JS 互通）
    pkg2 = enc.encrypt_for_buyer(data, "u1", "ORD002", unlock_code=code)
    chk("产出 nonce 前4B为0", base64.b64decode(pkg2["nonce"])[:4] == b"\x00\x00\x00\x00")

    print(f"\n结果: {ok}/{ok+fail} 通过")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    import sys
    sys.exit(_selftest())
