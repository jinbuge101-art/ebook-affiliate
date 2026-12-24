#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""age 真实加密 + 真实异地挂载点恢复演练（跨平台，clone 下来就能跑）。

Muse01 沙箱报「环境无 age，未真演练」，本脚本把那条待补项变成一条命令：
    python verify/drill_age.py

它做的是真事：建库 → 在线备份 → age 公钥加密 → 写到**真挂载点** → 回读摘要
→ 私钥解密 → 逐库逐表校验 → 再打四个负例（摘要不符 / 别人私钥 /
拿普通目录冒充异地盘 / 密文被篡改）。任何一步没真做到，就报 FAIL 而不是跳过。

唯一允许的降级：机器上确实没有 age 二进制时报 SKIP + 退出码 2，
并给出安装方式——绝不拿「跑过了」糊弄过去。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CONV = os.path.join(ROOT, "converters")
PY = sys.executable
results = []


def check(name, ok, detail=""):
    ok = bool(ok)
    results.append((name, ok, "" if ok else str(detail)[:300]))
    print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                         "" if ok else "  实际: " + str(detail)[:300]))


def run(args, cwd, env=None, stdin=None):
    return subprocess.run(args, cwd=cwd, env=env, input=stdin,
                          capture_output=True, text=True, timeout=300)


def find_mount(exclude_roots):
    """找一个真实挂载点当「异地盘」。Windows 上 is_mount() 不可靠，用 os.path。"""
    if os.name == "nt":
        letters = "DEFGHIJKLMNOPQRSTUVWYZ"
        cands = [c + ":\\" for c in letters] + [os.path.expanduser("~")]
    else:
        cands = []
        # Linux 沙箱里 /mnt /media 常常不存在。直接读 /proc/mounts，
        # 按可写性筛真挂载点（overlay/tmpfs/bind 都算），比猜目录靠谱。
        try:
            with open("/proc/mounts", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 4 and parts[1].startswith("/") and "ro," not in parts[3]:
                        cands.append(parts[1] + "/" if parts[1] != "/" else "/")
        except OSError:
            pass
        for opt in ("/mnt/", "/media/", "/srv/", "/var/tmp/", "/tmp/"):
            if opt not in cands:
                cands.append(opt)
    for c in cands:
        if os.path.abspath(c) in exclude_roots:
            continue
        try:
            if not os.path.isdir(c) or not os.path.ismount(c):
                continue
            probe = os.path.join(c, ".ebook_drill_probe_%s.tmp" % uuid.uuid4().hex[:8])
            with open(probe, "wb") as fh:
                fh.write(b"x")
            os.remove(probe)
            return c
        except OSError:
            continue
    return None


def have(cmdname):
    return shutil.which(cmdname) is not None


def main():
    agebin = "age.exe" if os.name == "nt" else "age"
    keygen = "age-keygen.exe" if os.name == "nt" else "age-keygen"
    if not (have("age") or have(agebin) or os.path.exists(os.path.join(CONV, agebin))):
        print("SKIP: 这台机器没有 age 二进制，演练没法真做，不造假。")
        print("      装法：Linux 包管理器 apt install age / brew install age；"
              "Windows 从 https://github.com/FiloSottile/age/releases 解压后把目录加进 PATH。")
        return 2

    work = Path(tempfile.mkdtemp(prefix="age_drill_"))
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(PY) + os.pathsep + env.get("PATH", "")
    remote = find_mount({str(work.resolve())})
    if not remote:
        print("SKIP: 找不到可写的真实挂载点（backup_drill 会拒绝普通目录，这是对的）。")
        return 2
    print("[work]   %s" % work)
    print("[remote] %s  (真实挂载点)" % remote)

    # 1. 两个真库（backup 走 sqlite3 在线备份，空文件过不了）
    r1 = run([PY, "-X", "utf8", os.path.join(CONV, "ebook_affiliate.py"),
              "--db", "aff.db", "init"], cwd=str(work), env=env)
    r2 = run([PY, "-X", "utf8", os.path.join(CONV, "ebook_orders.py"),
              "--db", "orders.db", "init"], cwd=str(work), env=env)
    check("1_建两个真库", r1.returncode == 0 and r2.returncode == 0,
          (r1.stderr or r2.stderr)[-200:])
    if not results[-1][1]:
        return 1

    # 2. 在线备份 + 回执
    rb = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "backup",
              "--dest", "bk", "--key-version", "drill", "aff.db", "orders.db"],
             cwd=str(work), env=env)
    try:
        bk = json.loads(rb.stdout)["result"]
    except (ValueError, KeyError):
        check("2_在线备份出回执", False, (rb.stdout + rb.stderr)[-200:])
        return 1
    bkdir = bk["dir"].replace("\\", "/")
    sha = bk["receipt_sha256"]
    check("2_在线备份出回执", bool(bkdir) and len(sha) == 64, bk)

    # 3. age 密钥：公钥要单独提取（age-keygen 把公钥打到 stderr，
    #    直接把 stderr 重定向成 recipients 文件会得到「malformed recipient」）
    rk = run(["age-keygen", "-o", "identity.txt"], cwd=str(work), env=env)
    ry = run(["age-keygen", "-y", "identity.txt"], cwd=str(work), env=env)
    if ry.returncode == 0:
        (work / "recipients.txt").write_text(ry.stdout.strip() + "\n", encoding="ascii")
    pub = (work / "recipients.txt").read_text(encoding="ascii").strip() if (work / "recipients.txt").exists() else ""
    check("3_age密钥生成", rk.returncode == 0 and pub.startswith("age1"), pub[:40])
    if not results[-1][1]:
        return 1

    # 4. 加密并写到异地盘
    rs = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "seal", bkdir,
              "--sha256", sha, "--recipients", "recipients.txt", "--remote", remote],
             cwd=str(work), env=env)
    try:
        sealed = json.loads(rs.stdout)["result"]
    except ValueError:
        check("4_age加密落异地盘", False, (rs.stdout + rs.stderr)[-250:])
        return 1
    age_sha = sealed.get("age_sha256", "")
    target = os.path.join(remote, age_sha + ".age")
    check("4_age加密落异地盘", rs.returncode == 0 and os.path.isfile(target), sealed)

    # 5. 从异地盘取回、解密、逐库校验
    rd = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "drill-age", target,
              "--sha256", sha, "--identity", "identity.txt", "--age-sha256", age_sha],
             cwd=str(work), env=env)
    try:
        drilled = json.loads(rd.stdout)["result"]
    except ValueError:
        check("5_异地取回解密并校验", False, (rd.stdout + rd.stderr)[-250:])
        drilled = {}
    dbs = sorted(k for k in drilled if k.endswith(".db"))
    check("5_异地取回解密并校验", rd.returncode == 0 and len(dbs) == 2,
          drilled or (rd.stderr[-200:]))

    # 6-9. 负例：恢复链路的每道闸门都得真的拦得住
    bad_sha = "a" * 64
    n1 = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "drill-age", target,
              "--sha256", bad_sha, "--identity", "identity.txt", "--age-sha256", age_sha],
             cwd=str(work), env=env)
    check("6_负例_回执摘要不符被拒", n1.returncode != 0, n1.stdout[-120:])

    run(["age-keygen", "-o", "other.txt"], cwd=str(work), env=env)
    n2 = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "drill-age", target,
              "--sha256", sha, "--identity", "other.txt", "--age-sha256", age_sha],
             cwd=str(work), env=env)
    check("7_负例_别人的私钥解不开", n2.returncode != 0, n2.stderr[-120:])

    os.makedirs(str(work / "fake"), exist_ok=True)
    n3 = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "seal", bkdir,
              "--sha256", sha, "--recipients", "recipients.txt", "--remote", "fake"],
             cwd=str(work), env=env)
    check("8_负例_普通目录冒充异地盘被拒", n3.returncode != 0, n3.stderr[-120:])

    tampered = str(work / "tampered.age")
    shutil.copyfile(target, tampered)
    with open(tampered, "r+b") as fh:
        fh.seek(200)
        fh.write(b"X")
    n4 = run([PY, "-X", "utf8", os.path.join(CONV, "backup_drill.py"), "drill-age", tampered,
              "--sha256", sha, "--identity", "identity.txt", "--age-sha256", age_sha],
             cwd=str(work), env=env)
    check("9_负例_密文被篡改被拒", n4.returncode != 0, n4.stderr[-120:])

    # 收尾：异地盘上不许留测试残留（生产机就是这台，脏了算我的）
    try:
        if age_sha and os.path.exists(target):
            os.remove(target)
    except OSError as exc:
        print("[warn] 异地盘残留清不掉: %s" % exc)
    check("10_异地盘无残留", not os.path.exists(target), target)
    shutil.rmtree(str(work), ignore_errors=True)

    n_ok = sum(1 for _, o, _ in results if o)
    print("\n结果: %d/%d" % (n_ok, len(results)))
    if n_ok < len(results):
        print("失败项: " + ", ".join(n for n, o, _ in results if not o))
    return 0 if n_ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
