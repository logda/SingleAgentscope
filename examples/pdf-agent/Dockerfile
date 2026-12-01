# 智能体镜像模板：复制本目录，改 requirements.txt / AGENT.yaml / skills/ 即可得到自己的智能体。
# 本示例演示：智能体自带基础镜像之外的 Python 依赖（pypdf / pdfplumber）。
#
# 前置：已构建基础镜像
#   docker build -f Dockerfile.base -t singleagentscope-base:py3.12 ../..
# 构建：docker build -t pdf-agent:latest .

ARG BASE=singleagentscope-base:py3.12
FROM ${BASE}

# 依赖在构建期安装；切回 root 写入 site-packages，完成后回到非 root
USER root
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY AGENT.yaml /app/AGENT.yaml
COPY skills/ /app/skills/
RUN chown -R app:app /app/AGENT.yaml /app/skills
USER app
