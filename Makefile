# ebook-studio · 常用命令
# Windows 上没装 make 也没关系，每条命令都能直接复制到终端跑。

PY ?= python
PORT_ADMIN ?= 8902
PORT_ORDERS ?= 8901

.PHONY: help install init doctor run admin orders test clean docker

help:
	@echo "make install   安装依赖"
	@echo "make init      初始化数据库与密钥（首次必跑）"
	@echo "make doctor    体检：依赖 / 配置 / 端口 / 目录"
	@echo "make run       一键启动（后台 + 订单）"
	@echo "make admin     只启动后台"
	@echo "make orders    只启动订单服务"
	@echo "make test      跑全部自检"
	@echo "make docker    构建并启动容器"

install:
	$(PY) -m pip install -r requirements.txt

init:
	$(PY) -X utf8 start.py --init-only

doctor:
	$(PY) -X utf8 scripts/doctor.py

run:
	$(PY) -X utf8 start.py

admin:
	$(PY) -X utf8 converters/admin_console.py --port $(PORT_ADMIN)

orders:
	$(PY) -X utf8 converters/ebook_orders.py --db orders.db serve --port $(PORT_ORDERS)

test:
	$(PY) -X utf8 run_tests.py

clean:
	find . -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
	find . -name "*.pyc" -delete 2>/dev/null || true

docker:
	docker compose up -d --build
