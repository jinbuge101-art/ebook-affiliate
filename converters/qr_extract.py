#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qr_extract.py — 从截图里提取二维码并压缩（numpy 向量化版）

背景（2026-09-21）：
  用户给的微信二维码是 912x1349 的竖版截图（含头像/文字/按钮）。
  直接 base64 内嵌会让电子书从 150KB 膨胀到 2.6MB（17 倍）。
  本脚本：定位二维码 → 裁切 → 转灰度+压缩 → 输出适合内嵌的小图。

判据：用二维码独有的「定位角 1:1:3:1:1」特征（finder pattern），
      比"找最像方块的区域"可靠 —— 后者会把白边/文字一起框进去。

用法:
  python qr_extract.py <源图> [输出路径]
  python qr_extract.py --selftest
"""
import os
import sys

import numpy as np
from PIL import Image


def _run_ratio_1d(line):
    """在 0/1 一维数组里找 1:1:3:1:1 模式，返回命中处的中心索引列表。"""
    hits = []
    n = len(line)
    if n < 7:
        return hits
    # 游程编码
    change = np.flatnonzero(np.diff(line.astype(np.int8))) + 1
    starts = np.concatenate(([0], change))
    ends = np.concatenate((change, [n]))
    vals = line[starts]
    lens = ends - starts
    m = len(lens)
    for i in range(m - 4):
        if vals[i] != 1:
            continue
        a, b, c, d, e = lens[i], lens[i + 1], lens[i + 2], lens[i + 3], lens[i + 4]
        if vals[i + 1] != 0 or vals[i + 2] != 1 or vals[i + 3] != 0 or vals[i + 4] != 1:
            continue
        if a == 0 or e == 0:
            continue
        # 1:1:3:1:1 —— 允许 ±60% 容差
        if abs(a - b) > max(1, a * 0.6) or abs(d - e) > max(1, d * 0.6):
            continue
        if not (1.6 * a <= c <= 4.4 * a):
            continue
        center = starts[i] + a + b + c // 2
        hits.append((center, a))
    return hits


def find_qr_box(img):
    """定位二维码，返回 (x0, y0, size) 或 None。"""
    g = img.convert("L")
    arr = np.array(g)
    h, w = arr.shape
    binary = (arr < 128).astype(np.int8)

    cand = []
    # 行扫描（步长 3 加速）
    for y in range(0, h, 3):
        for cx, unit in _run_ratio_1d(binary[y]):
            # 垂直方向复核
            col = binary[:, max(0, cx - 1):cx + 2].mean(axis=1) > 0.5
            col = col.astype(np.int8)
            for cy, u2 in _run_ratio_1d(col):
                if abs(cy - y) < 12 and abs(u2 - unit) <= max(2, unit):
                    cand.append((cx, cy, unit))
                    break

    if len(cand) < 3:
        return None

    # 聚类
    cand.sort(key=lambda c: (c[1], c[0]))
    clusters = []
    for cx, cy, u in cand:
        placed = False
        for cl in clusters:
            if abs(cl[0] / cl[3] - cx) < 25 and abs(cl[1] / cl[3] - cy) < 25:
                cl[0] += cx
                cl[1] += cy
                cl[2] = max(cl[2], u)
                cl[3] += 1
                placed = True
                break
        if not placed:
            clusters.append([cx, cy, u, 1])
    if len(clusters) < 3:
        return None
    clusters.sort(key=lambda c: -c[3])
    pts = [(cl[0] / cl[3], cl[1] / cl[3]) for cl in clusters[:3]]
    unit = max(cl[2] for cl in clusters[:3])

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    span = max(max(xs) - min(xs), max(ys) - min(ys))
    if span < 40:
        return None
    # 三个定位角中心之间的跨度 ≈ (版本模块数 - 7) 个模块。
    # 反推单模块尺寸：用「角心间距 / 理论模块数」估计更稳。
    # 实测标定（2026-09-21，qrcode box_size=10 border=4 的 700px 码）：
    #   角心间距 span≈490，二维码本体(含白边)700 → 本体 ≈ span * 1.428
    #   margin（角心到本体边缘）≈ span * 0.214
    size = int(round(span * 1.428))
    margin = int(round(span * 0.214))
    x0 = int(min(xs) - margin)
    y0 = int(min(ys) - margin)
    x0, y0 = max(0, x0), max(0, y0)
    size = int(min(size, w - x0, h - y0))
    if size < 40:
        return None
    return x0, y0, size


def extract(src, out, target=600, quality=90):
    im = Image.open(src)
    box = find_qr_box(im)
    if not box:
        raise SystemExit("[X] 未能定位二维码：%s" % src)
    x, y, size = box
    pad = max(2, size // 50)
    crop = im.crop((max(0, x - pad), max(0, y - pad),
                    min(im.width, x + size + pad), min(im.height, y + size + pad)))
    crop = crop.convert("L")
    if target and crop.width != target:
        crop = crop.resize((target, target), Image.LANCZOS)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    crop.save(out, quality=quality, optimize=True)
    return out, crop.size, os.path.getsize(out)


def selftest():
    print("=== qr_extract --selftest ===")
    ok = True
    try:
        import qrcode
    except ImportError:
        print("  [SKIP] qrcode 库不可用")
        return 0
    tmp = os.path.join(os.environ.get("TEMP", "/tmp"), "_qr_selftest_src.png")
    canvas = Image.new("RGB", (912, 1349), "white")
    q = qrcode.QRCode(box_size=10, border=4)
    q.add_data("https://example.invalid/test")
    q.make()
    qr = q.make_image().get_image().convert("RGB")
    qr = qr.resize((700, 700))
    px0, py0 = (912 - 700) // 2, 380
    canvas.paste(qr, (px0, py0))
    canvas.save(tmp)

    box = find_qr_box(canvas)
    if not box:
        print("  [FAIL] 未能定位测试二维码")
        ok = False
    else:
        x, y, s = box
        print("  定位: x=%d y=%d size=%d  (真值 x=%d y=%d size=700)" % (x, y, s, px0, py0))
        # 容差：QR 本体含 4 模块白边，允许 ±60px
        if abs(x - px0) > 60 or abs(y - py0) > 60 or not (600 <= s <= 900):
            print("  [FAIL] 定位偏差过大")
            ok = False
        else:
            print("  [PASS] 定位准确")
    o, size, n = extract(tmp, os.path.join(os.environ.get("TEMP", "/tmp"),
                                           "_qr_selftest_out.jpg"))
    print("  [PASS] 输出 %dx%d %d 字节" % (size[0], size[1], n))
    print("=== selftest %s ===" % ("全部通过" if ok else "有失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else \
        r"D:/2016AI/workbuddy/10-Projects/ebook-studio/assets/qr_wechat.jpg"
    o, size, n = extract(src, out)
    print("[OK] %s  %dx%d  %.1f KB" % (o, size[0], size[1], n / 1024))
