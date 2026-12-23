"""Commit a reference with each business event. Seal redacted JSONL on an independent volume."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

# All identifiers come from this allowlist. Source ids and private salt stay in SQLite.
_SOURCES = {
    "orders": ("order_events", "id,business_key,order_ref,kind,txn_ref,amount_cents,received_utc"),
    "affiliate": ("audit_log", "id,entity,entity_id,action,detail,created_at"),
    "admin": ("audit_log", "id,action,details,actor,ip,created_at"),
}
_AFF_ACTIONS = {
    "bind", "set_parent", "update_level", "create", "activate", "deactivate",
    "suspicious_ip", "self_referral", "commission_cap_applied", "release", "void",
    "refund", "due", "reserve", "dispatch", "approve", "unreserve", "reject", "pay",
}
_ADMIN_ACTIONS = {
    "enroll_2fa", "login_failed", "login_2fa_failed", "login", "login_success", "logout",
    "update_setting", "backup_create", "backup_auto", "export_csv", "test_mail",
    "create_affiliate", "set_active", "confirm_approve", "confirm_pay", "confirm_reject",
    "confirm_refund", "confirm_clawback", "confirm_manual", "confirm_confirm",
    "confirm_save", "confirm_delete", "confirm_settings",
}
REF = re.compile(r"r_[a-f0-9]{24}")


def init_schema(conn: sqlite3.Connection, ledger: str) -> None:
    """Install inside the caller's transaction, including pre-upgrade rows once."""
    table, columns = _SOURCES[ledger]
    conn.execute("""CREATE TABLE IF NOT EXISTS ops_ledger (
                    id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL)""")
    existing = conn.execute("SELECT name FROM ops_ledger WHERE id=1").fetchone()
    if existing and existing[0] != ledger:
        raise ValueError("audit ledger mismatch")
    conn.execute("""CREATE TABLE IF NOT EXISTS ops_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER NOT NULL UNIQUE,
        event_id TEXT NOT NULL UNIQUE DEFAULT ('r_' || lower(hex(randomblob(12)))),
        salt BLOB NOT NULL DEFAULT (randomblob(32)),
        recorded_utc INTEGER NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ops_seals (
        seq INTEGER PRIMARY KEY, sha256 TEXT NOT NULL, received_utc INTEGER NOT NULL)""")
    # Persistent triggers use only SQLite built-ins, including for ATTACH writers.
    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS ops_append AFTER INSERT ON {table}
        BEGIN INSERT INTO ops_outbox(source_id) VALUES(NEW.id); END""")
    for name in (table, "ops_outbox", "ops_seals", "ops_ledger"):
        # order_events.done is a work-queue flag, not part of the signed receipt.
        update = "UPDATE OF " + columns if name == "order_events" else "UPDATE"
        for action in (update, "DELETE"):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS ops_{name}_{action.split()[0]}
                    BEFORE {action} ON {name}
                    BEGIN SELECT RAISE(ABORT,'audit is append-only'); END""")
    if not existing:
        conn.execute(f"INSERT INTO ops_outbox(source_id) SELECT id FROM {table} ORDER BY id")
        conn.execute("INSERT INTO ops_ledger VALUES(1,?)", (ledger,))


def connect(path, write=False):
    uri = Path(path).resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    db = sqlite3.connect(uri, uri=True, timeout=15)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()


def _project(ledger, row, utc):
    if ledger == "orders":
        kind = row["kind"]
        if kind not in ("sale", "refund"):
            raise ValueError("invalid order action")
        return kind, row["received_utc"], row["amount_cents"]
    if ledger == "affiliate":
        entity = row["entity"]
        if entity not in {"payout", "conversion", "commission", "affiliate", "referral"}:
            entity = "other"
        action = row["action"] if row["action"] in _AFF_ACTIONS else "other"
        when = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S")
        utc = int(when.replace(tzinfo=timezone(timedelta(hours=8))).timestamp())
        detail = json.loads(row["detail"])
        return entity + "." + action, utc, detail.get("amount_cents")
    action = row["action"] if row["action"] in _ADMIN_ACTIONS else "other"
    # Older admin rows mixed host-local and UTC strings. Use the observed enqueue time.
    return action, utc, json.loads(row["details"] or "{}").get("cents")


def events(db):
    """Iterate in commit order. Refuse gaps, orphan references or invalid projection."""
    ledger = db.execute("SELECT name FROM ops_ledger WHERE id=1").fetchone()[0]
    table, columns = _SOURCES[ledger]
    count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    fields = columns.split(",")
    query = f"""SELECT q.seq,q.event_id,q.salt,q.recorded_utc,{columns}
                FROM ops_outbox q LEFT JOIN {table} s ON s.id=q.source_id ORDER BY q.seq"""
    n = 0
    for n, record in enumerate(db.execute(query), 1):
        seq, ref, salt, utc = record[:4]
        source = dict(zip(fields, record[4:]))
        if (n != seq or source["id"] is None or type(ref) is not str or not REF.fullmatch(ref)
                or not isinstance(salt, bytes) or len(salt) != 32):
            raise ValueError("audit sequence or reference invalid")
        action, utc, cents = _project(ledger, source, utc)
        if (type(utc) is not int or utc < 0
                or (cents is not None and (type(cents) is not int or cents < 0))):
            raise ValueError("invalid audit time or cents")
        yield dict(ledger=ledger, seq=seq, ref=ref, action=action, utc_s=utc,
                   actor=ledger, cents=cents, result="committed",
                   source_sha256=hashlib.sha256(salt + _json(source)).hexdigest())
    if n != count:
        raise ValueError("missing audit entry")


def _match(stream, db, append, trusted):
    seals = dict(db.execute("SELECT seq,sha256 FROM ops_seals ORDER BY seq").fetchall())
    last = max(seals, default=0)
    digest = hashlib.sha256()
    count = 0
    chain = "0" * 64
    for event in events(db):
        count = event["seq"]
        event["previous"] = chain
        chain = hashlib.sha256(_json(event)).hexdigest()
        line = _json(dict(event, sha256=chain)) + b"\n"
        existing = stream.readline(len(line) + 1)
        if not existing and append and count > last:
            stream.write(line)
            stream.seek(0, os.SEEK_END)
        elif existing != line:
            raise ValueError("audit archive conflict, gap or truncation")
        digest.update(line)
        if count in seals and seals[count] != digest.hexdigest():
            raise ValueError("archive differs from receipt")
        if trusted and count == trusted[0] and digest.hexdigest() != trusted[1]:
            raise ValueError("archive differs from independent seal")
    if stream.read(1) or count < last or (not append and count != last):
        raise ValueError("audit database, archive and receipts out of sync")
    if trusted and not 1 <= trusted[0] <= count:
        raise ValueError("invalid independent seal range")
    return count, digest.hexdigest()


def _lock(stream, exclusive):
    """POSIX 用 flock；Windows 无 fcntl，改用 msvcrt 区域锁，只读校验不取锁。"""
    try:
        import fcntl
    except ImportError:
        import msvcrt
        if not exclusive:
            return
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        return
    fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)


def archive(db, path, *, append=False, trusted=None):
    """Exclusive archive writer, read-only verifier. Retry after write-before-receipt."""
    import time
    mode = "a+b" if append else "rb"
    opener = lambda p, flags: os.open(p, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with open(path, mode, opener=opener) as stream:
        _lock(stream, append)
        stream.seek(0)
        with db:
            db.execute("BEGIN")
            count, sha = _match(stream, db, append, trusted)
        if append:
            stream.flush()
            os.fsync(stream.fileno())
            if os.name == "posix":
                fd = os.open(Path(path).parent, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            stream.seek(0)
            check = hashlib.sha256()
            for block in iter(lambda: stream.read(256 * 1024), b""):
                check.update(block)
            if sha != check.hexdigest():
                raise ValueError("audit readback failed")
            if count:
                with db:
                    db.execute("INSERT OR IGNORE INTO ops_seals VALUES(?,?,?)",
                               (count, sha, int(time.time())))
    return {"count": count, "sha256": sha}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="每库独立的脱敏 JSONL 审计归档")
    p.add_argument("action", choices=["drain", "verify"])
    p.add_argument("db", type=Path)
    p.add_argument("archive", type=Path)
    p.add_argument("--trusted-count", type=int)
    p.add_argument("--trusted-sha256")
    args = p.parse_args()
    append = args.action == "drain"
    trusted = None
    if args.trusted_count is not None or args.trusted_sha256:
        if (not args.trusted_count or args.trusted_count < 1 or
                not re.fullmatch("[0-9a-f]{64}", args.trusted_sha256 or "")):
            p.error("需同时提供可信记录数及 SHA256")
        trusted = (args.trusted_count, args.trusted_sha256)
    with contextlib.closing(connect(args.db, write=append)) as db:
        print(json.dumps(archive(db, args.archive, append=append, trusted=trusted)))
