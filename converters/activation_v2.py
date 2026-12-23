"""Online, order-bound activation. Offline v1 books keep their original reader.

Call the write functions inside ebook_orders.write_db. Commit denied attempts
before mapping the returned status to HTTP. Only a trusted authentication layer
may supply principal and source. Never put the returned code in a URL or log.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS activation_v2 (
    order_ref TEXT PRIMARY KEY NOT NULL REFERENCES orders(order_ref),
    buyer_id TEXT NOT NULL,
    book_key TEXT NOT NULL,
    edition TEXT NOT NULL,
    kid TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation > 0),
    binding BLOB NOT NULL,
    activated_at INTEGER
);
CREATE TABLE IF NOT EXISTS activation_limits (
    bucket BLOB PRIMARY KEY NOT NULL,
    hits TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activation_expiry ON activation_limits(expires_at);
"""


_POSIX_PERMS = (os.name == "posix" and hasattr(os, "O_NOFOLLOW")
                and hasattr(os, "geteuid"))


@contextlib.contextmanager
def _private_dir(path: Path):
    """POSIX 强制 0700 且拒绝符号链接；Windows 无 POSIX 权限位，只校验目录本体。"""
    path = Path(path)
    if not _POSIX_PERMS:
        if path.is_symlink() or not path.is_dir():
            raise OSError("v2 密钥目录必须为已存在的普通目录")
        yield None
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("v2 密钥目录必须由当前用户持有且权限为 0700")
        yield fd
    finally:
        os.close(fd)


def init_key(path: str | Path, *, orders_db: str | Path) -> None:
    """Explicit first installation only. Recover a lost key from offline escrow."""
    if any(os.path.lexists(str(orders_db) + suffix) for suffix in ("", "-wal", "-shm")):
        raise ValueError("已有订单库，禁止补生密钥")
    path = Path(path)
    with _private_dir(path.parent) as directory:
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_NOFOLLOW", 0))
        # Leave the marker even after an interrupted setup. Never silently
        # generate a replacement for a missing or partially restored key.
        base = path.name if directory is not None else str(path)
        marker = os.open(base + ".initialized", flags, 0o600, dir_fd=directory)
        os.close(marker)
        if directory is not None:
            os.fsync(directory)
        with os.fdopen(os.open(base, flags, 0o600, dir_fd=directory), "wb") as fp:
            fp.write(secrets.token_bytes(32))
            fp.flush()
            os.fsync(fp.fileno())
        if directory is not None:
            os.fsync(directory)


def _check_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) != 32 or len(set(key)) == 1:
        raise ValueError("v2 激活密钥格式不正确")


def load_key(path: str | Path) -> bytes:
    path = Path(path)
    with _private_dir(path.parent) as directory:
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
        base = path.name if directory is not None else str(path)
        with os.fdopen(os.open(base, flags, dir_fd=directory), "rb") as fp:
            info = os.fstat(fp.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("v2 密钥必须为普通文件")
            if _POSIX_PERMS and (info.st_uid != os.geteuid()
                                 or stat.S_IMODE(info.st_mode) != 0o600
                                 or info.st_nlink != 1):
                raise ValueError("v2 密钥必须为当前用户独占的 0600 普通文件")
            key = fp.read(33)
            _check_key(key)
            return key


def _pack(*fields: str) -> bytes:
    chunks = []
    for field in fields:
        if not isinstance(field, str) or not field.strip():
            raise ValueError("缺少激活绑定字段")
        value = field.encode("utf-8")
        chunks.extend((len(value).to_bytes(4, "big"), value))
    return b"".join(chunks)


def _derive(key, kid, buyer, book, edition, ref, generation):
    _check_key(key)
    data = _pack("activation/v2", kid, buyer, book, edition, ref, str(generation))
    # Separate authenticator prevents reissuing a different code if the file
    # at the same key version was accidentally replaced. Never store the code.
    binding = hmac.digest(key, b"check\0" + data, "sha256")
    return binding, hmac.digest(key, data, "sha256")[:8].hex()


# 撤销哨兵：空 blob。真实 binding 恒为 _derive() 产出的 32 字节 HMAC，
# 与之永不相等，所以旧码在 redeem_v2 里必然校验失败。
_REVOKED_BINDING = b""


def is_v2(conn: sqlite3.Connection, order_ref: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM activation_v2 WHERE order_ref=?", (order_ref,)
    ).fetchone() is not None


def issue_v2(conn: sqlite3.Connection, order_ref: str, key: bytes, *,
             edition: str, kid: str = "v1", rotate: bool = False) -> str:
    """Issue once per paid order. Explicit replacement revokes the prior grant."""
    if not conn.in_transaction:
        raise RuntimeError("issue_v2 requires write_db")
    order = conn.execute(
        """SELECT buyer_id, book_key FROM orders WHERE order_ref=?
           AND status IN ('paid','released') AND refunded_at IS NULL AND activation=''""",
        (order_ref,),
    ).fetchone()
    if not order:
        raise ValueError("订单不可在线发码")
    buyer, book = order
    old = conn.execute(
        """SELECT buyer_id,book_key,edition,kid,generation,binding
           FROM activation_v2 WHERE order_ref=?""", (order_ref,)
    ).fetchone()
    if old and tuple(old[:3]) != (buyer, book, edition):
        raise ValueError("订单绑定已变化")
    if old and old[5] == _REVOKED_BINDING:
        # 撤销是终态：即使订单仍处于 paid 且未退款，也不允许重新发码。
        raise ValueError("订单已撤销，禁止重新发码")
    generation = (old[4] + int(rotate)) if old else 1
    binding, code = _derive(key, kid, buyer, book, edition, order_ref, generation)
    if old and not rotate:
        if kid != old[3] or not hmac.compare_digest(binding, old[5]):
            raise ValueError("订单密钥版本不符")
    elif old:
        conn.execute(
            """UPDATE activation_v2 SET kid=?,generation=?,binding=?,activated_at=NULL
               WHERE order_ref=?""",
            (kid, generation, binding, order_ref),
        )
    else:
        conn.execute(
            """INSERT INTO activation_v2
               (order_ref,buyer_id,book_key,edition,kid,generation,binding)
               VALUES (?,?,?,?,?,?,?)""",
            (order_ref, buyer, book, edition, kid, generation, binding),
        )
    return code


def revoke_order(conn: sqlite3.Connection, order_ref: str, *,
                 reason=None, prefix: str = "") -> bool:
    """撤销某订单已发出的解锁码，返回本次是否真的做了撤销动作。

    幂等：该订单从未发码、或已经撤销过，直接返回 False，不抛错也不写库。
    reason 只用于调用方审计留痕（退款流水在 orders 表），不影响撤销语义。

    实现：generation+1 让 _derive() 算出另一个 binding（旧 generation 派生出的
    任何码都作废），同时把 binding 落成空 blob 哨兵——即使有人拿密钥按新
    generation 重算出一个码，也对不上哨兵，无法兑换。于是：
      * redeem_v2 走 hmac.compare_digest(binding, check)，空 blob 恒不匹配 -> 403；
      * granted() 还要求 activated_at IS NOT NULL（已清空）-> False；
      * issue_v2 见到空 blob 直接拒绝，订单即使仍是 paid 也不能重新发码。
    """
    if not conn.in_transaction:
        raise RuntimeError("revoke_order requires write_db")
    table = prefix + "activation_v2"
    old = conn.execute(
        f"SELECT generation,binding FROM {table} WHERE order_ref=?",
        (order_ref,),
    ).fetchone()
    if old is None or old[1] == _REVOKED_BINDING:
        return False
    cursor = conn.execute(
        f"""UPDATE {table}
           SET generation=?,binding=?,activated_at=NULL
           WHERE order_ref=? AND binding=?""",
        (old[0] + 1, _REVOKED_BINDING, order_ref, old[1]),
    )
    return cursor.rowcount == 1


# 已撤销订单（binding 为空 blob 的哨兵值）依然能 join 出这一行，不需要额外
# 的撤销列：redeem_v2 里 hmac.compare_digest(binding, check) 对空 blob 恒为
# False（_derive 只会产出 32 字节），旧码因此 403；granted() 另外要求
# activated_at IS NOT NULL，而 revoke_order 撤销时已把它清空，故返回 False。
# 两条路径都 fail-closed，所以不引入 revoked_at 列。
#
# Always re-read the order, even when a grant already exists. A pending
# refund/review, changed ownership or changed product must stop new delivery.
_OWNED = """
    SELECT a.book_key,a.edition,a.kid,a.generation,a.binding,a.activated_at
    FROM activation_v2 AS a JOIN orders AS o
      ON o.order_ref=a.order_ref AND o.buyer_id=a.buyer_id AND o.book_key=a.book_key
    WHERE a.buyer_id=? AND a.order_ref=? AND o.status IN ('paid','released')
      AND o.refunded_at IS NULL AND o.activation=''
"""


def granted(conn: sqlite3.Connection, principal: str, order_ref: str,
            book_key: str, edition: str) -> bool:
    return conn.execute(
        _OWNED + " AND a.book_key=? AND a.edition=? AND a.activated_at IS NOT NULL",
        (principal, order_ref, book_key, edition),
    ).fetchone() is not None


def _bucket(kind, value):
    return hashlib.sha256(_pack(kind, value)).digest()


def _hits(conn, bucket):
    row = conn.execute(
        "SELECT hits FROM activation_limits WHERE bucket=?", (bucket,)
    ).fetchone()
    return json.loads(row[0]) if row else []


def _save_hits(conn, bucket, hits, expires):
    conn.execute(
        """INSERT INTO activation_limits(bucket,hits,expires_at) VALUES(?,?,?)
           ON CONFLICT(bucket) DO UPDATE SET hits=excluded.hits,expires_at=excluded.expires_at""",
        (bucket, json.dumps(hits), expires),
    )


def redeem_v2(conn: sqlite3.Connection, principal: str, order_ref: str, code: str,
              source: str, key: bytes, *, kid: str = "v1", now: int | None = None) -> int:
    """Return 200, 403 or 429. The caller commits all three results."""
    if not conn.in_transaction:
        raise RuntimeError("redeem_v2 requires write_db")
    if not all(isinstance(v, str) and v.strip() for v in (source, principal)):
        return 403
    now = int(time.time()) if now is None else now
    conn.execute("DELETE FROM activation_limits WHERE expires_at<=?", (now,))
    src = _bucket("source", source)
    recent = [t for t in _hits(conn, src) if t > now - 60]
    if len(recent) >= 30:
        return 429
    _save_hits(conn, src, recent + [now], now + 60)

    actor = _bucket("buyer", principal)
    failures = {actor: _hits(conn, actor)}
    if len(failures[actor]) >= 5:  # Locked buckets expire after 15 minutes.
        return 429
    order = None
    if isinstance(order_ref, str) and order_ref.strip():
        order = conn.execute(_OWNED, (principal, order_ref)).fetchone()
    if order:
        target = _bucket("order", order_ref)
        failures[target] = _hits(conn, target)
        if len(failures[target]) >= 5:
            return 429
        book, edition, version, generation, binding, activated_at = order
        if (version == kid and isinstance(code, str)
                and re.fullmatch(r"[0-9a-fA-F]{16}", code)):
            check, expected = _derive(key, kid, principal, book, edition, order_ref, generation)
            if hmac.compare_digest(binding, check) and hmac.compare_digest(code.lower(), expected):
                if activated_at is None:
                    conn.execute(
                        "UPDATE activation_v2 SET activated_at=? WHERE order_ref=?",
                        (now, order_ref),
                    )
                return 200

    # Count bad attempts only against the authenticated buyer and owned order.
    # A sliding 10-minute window avoids bursts at fixed window boundaries.
    locked = False
    for bucket, previous in failures.items():
        hits = [t for t in previous if t > now - 600] + [now]
        locked |= len(hits) >= 5
        _save_hits(conn, bucket, hits, now + (900 if len(hits) >= 5 else 600))
    return 429 if locked else 403


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="仅限新实例初始化独立 v2 激活密钥")
    parser.add_argument("command", choices=["init-key"])
    parser.add_argument("--orders-db", required=True)
    parser.add_argument("--key", required=True)
    args = parser.parse_args()
    try:
        init_key(args.key, orders_db=args.orders_db)
    except (OSError, ValueError) as error:
        parser.error(str(error))
