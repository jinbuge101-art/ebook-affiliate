"""Reconcile CNY ledger movements. Only the age-encrypted CLI publishes files."""
from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile

from ops_audit import connect, events

# Use the payout itself, never sum both the payout and its allocations.
_KINDS = {
    "sale": "sale", "refund": "refund",
    "conversion.create": "sale", "conversion.refund": "refund",
    "commission.create": "commission", "commission.release": "release",
    "commission.due": "due", "payout.pay": "paid",
}


def export(db, start, end, output):
    """One consistent snapshot per source. Never total the two ledgers together."""
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= 2**63-1:
        raise ValueError("invalid UTC interval")
    with db:
        db.execute("BEGIN")
        ledger = db.execute("SELECT name FROM ops_ledger WHERE id=1").fetchone()[0]
        if ledger == "orders":
            invalid = db.execute("SELECT 1 FROM orders WHERE currency!='CNY' LIMIT 1")
        elif ledger == "affiliate":
            invalid = db.execute("""SELECT 1 FROM conversions WHERE currency!='CNY'
                                    UNION ALL SELECT 1 FROM refund_events WHERE currency!='CNY' LIMIT 1""")
        else:
            raise ValueError("unsupported ledger")
        if invalid.fetchone():
            raise ValueError("only CNY supported")
        rows = []
        for e in events(db):
            kind = _KINDS.get(e["action"])
            if kind and start <= e["utc_s"] < end:
                if type(e["cents"]) is not int or not 0 <= e["cents"] < 2**63:
                    raise ValueError("invalid amount")
                rows.append((e["ref"], kind, e["utc_s"], e["cents"]))
        writer = csv.writer(output)
        writer.writerow(("ref", "kind", "utc_s", "cents"))
        writer.writerows(sorted(rows, key=lambda row: (row[2], row[0], row[1])))
        return len(rows)


def encrypted(db, start, end, recipients, out):
    """Only a completed age process may publish, on the same filesystem, without overwrite."""
    out = Path(out)
    if out.suffix != ".age":
        raise ValueError("require private output directory and .age filename")
    if os.name == "posix" and out.parent.stat().st_mode & 0o077:
        raise ValueError("require private output directory and .age filename")
    with tempfile.NamedTemporaryFile(dir=out.parent, prefix=".recon-") as tmp:
        try:
            started = subprocess.Popen(["age", "-R", str(recipients)], stdin=subprocess.PIPE,
                                       stdout=tmp, stderr=subprocess.DEVNULL)
        except OSError as error:
            raise RuntimeError("encryption failed") from error
        with started as proc:
            with io.TextIOWrapper(proc.stdin, encoding="ascii", newline="") as stream:
                n = export(db, start, end, stream)
            if proc.wait() or not os.fstat(tmp.fileno()).st_size:
                raise RuntimeError("encryption failed")
        os.fsync(tmp.fileno())
        os.link(tmp.name, out)
        return n


def audited_export(args):
    with contextlib.closing(connect(args.audit_db, write=True)) as audit:
        if audit.execute("SELECT name FROM ops_ledger WHERE id=1").fetchone()[0] != "admin":
            raise ValueError("admin audit database required")
        details = {"from_utc": args.from_utc, "until_utc": args.until_utc}
        def record(result):
            with audit:
                audit.execute("""INSERT INTO audit_log(action,details,actor,created_at)
                                VALUES ('export_csv',?,'reconciliation',datetime('now'))""",
                              (json.dumps(dict(details, result=result)),))
        record("requested")
        try:
            with contextlib.closing(connect(args.db)) as db:
                details["rows"] = encrypted(db, args.from_utc, args.until_utc,
                                             args.recipients, args.out)
        except BaseException:
            record("failed")
            raise
        record("finished")
        return details


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="按 UTC 秒半开区间导出加密对账 CSV")
    p.add_argument("db", type=Path)
    p.add_argument("--audit-db", type=Path, required=True)
    p.add_argument("--from-utc", type=int, required=True)
    p.add_argument("--until-utc", type=int, required=True)
    p.add_argument("--recipients", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    print(json.dumps(audited_export(p.parse_args())))
