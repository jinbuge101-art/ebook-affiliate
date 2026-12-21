# ebook-studio · 一键部署镜像
# 用法：
#   docker build -t ebook-studio .
#   docker run -d -p 8902:8902 -p 8901:8901 -v ebook-data:/data --env-file .env ebook-studio
#
# 为什么用 slim 而不是 alpine：alpine 缺 glibc，numpy / pycryptodome
# 的预编译轮子装不上，会退化成源码编译（镜像从 200MB 涨到 900MB 且极慢）。

FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    EBOOK_DATA_DIR=/data \
    LANG=C.UTF-8 \
    TZ=Asia/Shanghai

# 中文字体必须装：不装的话导出 PDF 全是方块（实测踩过）
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-cjk \
        ca-certificates \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# 数据目录（db / 台账 / 备份 / 书稿）全部挂这里，容器重建不丢数据
RUN mkdir -p /data /data/books && chmod 777 /data
VOLUME ["/data"]

EXPOSE 8902 8901

# 健康检查：后台 /api/health 不需要登录
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8902/api/health || exit 1

# 用启动器统一拉起两个服务（后台 + 订单），单容器跑完整链路
CMD ["python", "-X", "utf8", "start.py", "--no-browser", "--host", "0.0.0.0"]
