#!/usr/bin/env bash
# ebook-studio 启动脚本（Linux / macOS）
set -e
cd "$(dirname "$0")"

PY=${PYTHON:-python3}
if ! command -v "$PY" >/dev/null 2>&1; then
    echo "[错误] 没找到 $PY。请先安装 Python 3.10+。"
    exit 1
fi

exec "$PY" -X utf8 start.py "$@"
