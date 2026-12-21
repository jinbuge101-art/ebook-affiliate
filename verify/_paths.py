# -*- coding: utf-8 -*-
"""验收脚本共用的路径解析：任何机器 clone 下来都能直接跑。

为什么需要这个文件：原来 6 个脚本都写死了
    C:/Users/admin/.../python.exe
    D:/2016AI/workbuddy/.../converters
Muse01 在 Linux 上实测 FileNotFound，等于「可复跑」是假的。

现在：
- 解释器一律用 sys.executable（谁跑就用谁的 python）
- 项目根目录从本文件位置往上推（verify/ 的上一级）
- 临时数据放 tempfile.mkdtemp()，不污染仓库，也不要求某个盘符存在
"""
import os
import sys
import tempfile

# 解释器：谁在跑就用谁，不再写死 Python310 的路径
PY = sys.executable

# verify/ 目录的上一级 = 项目根
_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(_HERE)
CONV = os.path.join(ROOT, "converters")

ORD = os.path.join(CONV, "ebook_orders.py")
AFF = os.path.join(CONV, "ebook_affiliate.py")
CM = os.path.join(CONV, "commercialize.py")
ADMIN = os.path.join(CONV, "admin_console.py")

# 临时目录：默认用项目内的 .verify_tmp，跨平台、可预测、不污染仓库
# （原来用 tempfile.mkdtemp()，每次 import 都生成新目录，
#   e2e_admin 里的 WORK 指向旧路径，导致 rmtree 后 makedirs 失败、脚本静默 exit 1）
BASE = os.environ.get("EBOOK_VERIFY_DIR") or os.path.join(ROOT, ".verify_tmp")
os.makedirs(BASE, exist_ok=True)


def check_layout():
    """起跑前先确认目录结构对，避免跑到一半才发现路径错。"""
    missing = [p for p in (ORD, AFF, CM) if not os.path.isfile(p)]
    if missing:
        print("[ABORT] 找不到这些文件，请在项目根目录下运行 verify/ 里的脚本：")
        for p in missing:
            print("  -", p)
        sys.exit(3)
    print(f"[路径] 项目根: {ROOT}")
    print(f"[路径] 解释器: {PY}")
    print(f"[路径] 临时数据: {BASE}")
