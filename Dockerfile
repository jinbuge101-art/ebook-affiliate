# ebook-studio · 一键部署镜像
# 推荐用 docker compose（端口只绑宿主机回环，见 docker-compose.yml）：
#   docker compose up -d
#   open https://127.0.0.1:8902
# 单容器直跑（注意：-p 不加 127.0.0.1 会把后台暴露到全网卡）：
#   docker run -d -p 127.0.0.1:8902:8902 -p 127.0.0.1:8901:8901 \
#     -v ebook-data:/data -v ebook-backups:/backups ebook-studio
#
# 启动链路：start.py 做 TLS 终结反代（8902/8901），后台与订单后端
# 只绑容器内回环；首次启动在 /data 自动生成 .env 密钥、自签证书、
# TOTP 绑定与在线密钥。密钥/数据绝不烤进镜像（见 .dockerignore）。
#
# 为什么用 slim 而不是 alpine：alpine 缺 glibc，numpy / pycryptodome
# 的预编译轮子装不上，会退化成源码编译（镜像从 200MB 涨到 900MB 且极慢）。

FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    EBOOK_DATA_DIR=/data \
    EBOOK_ENV_FILE=/data/.env \
    EBOOK_BACKUP_DIR=/backups \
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

# 非 root 运行；数据与备份分卷（同卷备份等于没备份）
RUN useradd --uid 10001 --create-home ebook \
    && mkdir -p /data /data/books /backups \
    && chown -R ebook:ebook /data /backups \
    && chmod 700 /data /backups
USER ebook
VOLUME ["/data", "/backups"]

EXPOSE 8902 8901

# 健康检查走反代 HTTPS（自签证书 -k；Host 须与 ADMIN_ORIGIN 一致，
# 自定义域名时改这里的 --resolve/Host 或改用订单 /health）
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -kfsS https://127.0.0.1:8902/api/health || exit 1

CMD ["python", "-X", "utf8", "start.py", "--no-browser", "--host", "0.0.0.0"]
