# SingleAgentscope 全生命周期 CI/CD 入口
#
# 开发：make install && make dev
# 质量：make check（lint + 测试）
# 交付：make ci（质量门禁 + 构建 + 冒烟）
# 发布：make release REGISTRY=registry.example.com/yourns TAG=v1.0.0
#
# 所有目标幂等，可重复执行；make help 查看全部命令。

SHELL := /bin/bash
.DEFAULT_GOAL := help

# ====== 可覆盖变量 ======
VENV        := .venv
PY          := $(VENV)/bin/python
UV          := $(shell command -v uv 2>/dev/null)
COMPOSE     := docker compose
BASE_IMAGE  := singleagentscope-base:py3.12
PORT        ?= 8000
REGISTRY    ?=
TAG         ?= $(shell git rev-parse --short HEAD 2>/dev/null || echo dev)
PIP_INDEX_URL ?= https://pypi.org/simple
# 开发/CI 额外依赖（不进生产镜像）
DEV_DEPS    := pytest httpx ruff
# 本地 AgentScope 源码目录（存在则 editable 安装，覆盖 PyPI 版本）
AGENTSCOPE_SRC ?= ../agentscope
# 冒烟探测的 compose 服务端口
SMOKE_URLS  := http://localhost:8001/ http://localhost:8002/

# ====== 环境准备 ======

.PHONY: help
help: ## 显示全部可用命令
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

.PHONY: env
env: ## 首次使用时从模板生成 .env（已存在则跳过）
	@test -f .env || { cp .env.example .env && echo "已生成 .env，请填写 LLM_API_KEY 等配置"; }

.PHONY: venv
venv: ## 创建虚拟环境（优先 uv，回退 python venv）
	@if [ ! -x "$(PY)" ]; then \
		if [ -n "$(UV)" ]; then uv venv $(VENV); \
		else python3 -m venv $(VENV); fi; \
	fi

.PHONY: install
install: venv ## 安装运行依赖 + 开发依赖
	@if [ -n "$(UV)" ]; then \
		uv pip install --python $(PY) -r requirements.txt $(DEV_DEPS); \
	else \
		$(PY) -m pip install --upgrade pip && \
		$(PY) -m pip install -r requirements.txt $(DEV_DEPS); \
	fi
	@if [ -d "$(AGENTSCOPE_SRC)" ]; then \
		echo "==> 检测到本地 AgentScope 源码，切换为 editable 安装"; \
		if [ -n "$(UV)" ]; then uv pip install --python $(PY) -e $(AGENTSCOPE_SRC); \
		else $(PY) -m pip install -e $(AGENTSCOPE_SRC); fi; \
	fi

# ====== 本地开发 ======

.PHONY: dev
dev: env ## 本地热重载启动（默认端口 8000，PORT=8001 可覆盖）
	$(VENV)/bin/uvicorn main:app --host 0.0.0.0 --port $(PORT) --reload

.PHONY: run
run: env ## 本地生产模式启动（无热重载）
	$(VENV)/bin/uvicorn main:app --host 0.0.0.0 --port $(PORT)

# ====== 质量门禁 ======

.PHONY: lint
lint: ## 静态检查（ruff）
	$(VENV)/bin/ruff check main.py tests/

.PHONY: format
format: ## 自动格式化并修复可修复问题
	$(VENV)/bin/ruff format main.py tests/
	$(VENV)/bin/ruff check --fix main.py tests/

.PHONY: test
test: ## 运行接口测试
	$(PY) -m pytest -q

.PHONY: check
check: lint test ## 提交前门禁：lint + 测试

# ====== 镜像构建 ======

.PHONY: build-base
build-base: ## 构建基础镜像（脚手架 + 框架依赖）
	docker build -f Dockerfile.base -t $(BASE_IMAGE) \
		--build-arg PIP_INDEX_URL=$(PIP_INDEX_URL) .

.PHONY: build
build: build-base ## 构建全部智能体镜像（base + compose build）
	$(COMPOSE) build

# ====== 部署运行 ======

.PHONY: up
up: env build ## 构建并后台启动全部智能体
	$(COMPOSE) up -d

.PHONY: down
down: ## 停止并移除容器（保留数据卷）
	$(COMPOSE) down

.PHONY: restart
restart: ## 重启全部服务
	$(COMPOSE) restart

.PHONY: logs
logs: ## 跟踪全部服务日志
	$(COMPOSE) logs -f --tail=100

.PHONY: ps
ps: ## 查看服务状态
	$(COMPOSE) ps

.PHONY: smoke
smoke: ## 冒烟测试：探测已启动服务的首页
	@for url in $(SMOKE_URLS); do \
		echo "==> GET $$url"; \
		curl -sf -o /dev/null --max-time 10 $$url || { echo "冒烟失败: $$url"; exit 1; }; \
	done
	@echo "冒烟通过"

# ====== CI / 发布 ======

.PHONY: ci
ci: install check build up smoke ## 完整流水线：依赖→门禁→构建→启动→冒烟

.PHONY: release-guard
release-guard:
	@test -n "$(REGISTRY)" || { echo "用法: make release REGISTRY=registry.example.com/ns [TAG=v1.0.0]"; exit 1; }

.PHONY: release
release: release-guard check build-base ## 打 tag 并推送基础镜像（需指定 REGISTRY）
	docker tag $(BASE_IMAGE) $(REGISTRY)/singleagentscope-base:$(TAG)
	docker push $(REGISTRY)/singleagentscope-base:$(TAG)
	@echo "已发布 $(REGISTRY)/singleagentscope-base:$(TAG)"

# ====== 清理 ======

.PHONY: clean
clean: ## 清理 Python 缓存与测试产物
	find . -path ./$(VENV) -prune -o -type d -name __pycache__ -print0 | xargs -0 rm -rf
	rm -rf .pytest_cache .ruff_cache

.PHONY: clean-docker
clean-docker: ## 停止服务并删除本地镜像（保留数据卷）
	-$(COMPOSE) down --rmi local
	-docker rmi $(BASE_IMAGE)

.PHONY: clean-all
clean-all: clean ## 彻底清理：含虚拟环境与数据卷（不可恢复，慎用）
	rm -rf $(VENV)
	-$(COMPOSE) down -v --rmi local
	-docker rmi $(BASE_IMAGE)