# SingleAgentscope

基于 **AgentScope + FastAPI** 的单体 Skill Agent 服务。一个 Python 进程同时提供 ReAct Agent、SSE 流式对话接口、用户页面和管理后台，适合快速验证 Agent Skills、工具调用与轻量级 Web 交互。

## 功能特性

- **AgentScope ReActAgent**：按请求构造 Agent，通过 `InMemoryMemory` 回放最近 40 条会话历史。
- **SKILL.md 热加载**：自动扫描 `skills/`，支持通过管理后台上传 `.md`、`.zip` 或 `.skill` 文件并立即生效。
- **工具调用**：内置文件读取、文件写入、Python 执行，以及可配置的 Shell 执行。
- **会话级文件能力**：问答区支持上传附件，Agent 用工具自主解析；会话文件面板与回复中的下载链接可取回文件。每个会话拥有独立的 `workspace/{session_id}/` 目录：文件读写工具经路径校验限定在该目录内，Python/Shell 执行以该目录为工作目录（但并非 OS 沙箱，绝对路径仍可访问目录外，容器才是执行隔离边界）。
- **SSE 流式输出**：支持正文增量、工具调用状态、中间推理重置、完成和错误事件。
- **双层鉴权**：普通用户访问码与管理员密码分离。
- **零构建前端**：用户页面和管理后台均为静态 HTML，无需 Node.js 或前端构建流程。
- **在线配置**：System Prompt 与 Shell 开关可持久化到 `config.json`。

## 技术栈

| 层次     | 技术                                                 |
| -------- | ---------------------------------------------------- |
| Agent    | AgentScope `ReActAgent`、`Toolkit`、`InMemoryMemory` |
| 后端     | Python 3.10+、FastAPI、Uvicorn                       |
| 模型接入 | OpenAI 兼容接口，默认 DeepSeek                       |
| 前端     | HTML、Tailwind CSS、Alpine.js、marked                |
| 测试     | pytest、FastAPI TestClient                           |

## 目录结构

```text
SingleAgentscope/
├── main.py                     # FastAPI 应用、Agent、鉴权、技能加载与上传
├── requirements.txt            # 基础镜像依赖（框架本身）
├── Dockerfile.base             # 基础镜像：Python 3.12 + 脚手架，不含智能体定义
├── docker-compose.yml          # 示例：同时运行两个智能体容器
├── .env.example                # 环境变量示例
├── config.json                 # 管理后台生成的运行配置，已被 Git 忽略
├── static/
│   ├── index.html              # 用户对话页面
│   └── admin.html              # 管理后台
├── skills/                     # 本地开发时的技能目录（不进入基础镜像）
│   └── demo-skill/
├── workspace/                  # 会话文件工作区（workspace/{session_id}/，运行时生成，不入库）
├── examples/                   # 智能体镜像模板，复制后改成自己的智能体
│   ├── demo-agent/             # 无额外依赖：Dockerfile / AGENT.yaml / requirements.txt / skills/
│   └── pdf-agent/              # 额外安装 pypdf、pdfplumber
└── tests/
    └── test_app.py             # 鉴权、静态页、SSE、技能上传与热加载测试
```

## 快速开始

### 1. 创建虚拟环境并安装依赖

```bash
cd SingleAgentscope
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

如果使用本地 AgentScope 源码开发，可改为可编辑安装：

```bash
python -m pip install -e ../agentscope
```

> 当前依赖约束 `agentscope>=1.0.19,<2` 与 `mcp<2`：PyPI 的 AgentScope 2.x 已移除 `ReActAgent` 等接口，1.0.19dev 的 MCP 客户端实现要求 `mcp<2`。

### 2. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`：

```dotenv
# 大模型：OpenAI 兼容接口
LLM_API_KEY=sk-your-key-here
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-chat

# 普通用户访问码；留空表示开放访问
USER_TOKEN=

# 管理员密码；留空则每次启动随机生成并打印到控制台
ADMIN_PASSWORD=

# 单次请求内 ReAct 推理-工具循环的最大轮数
MAX_ITERS=10
```

### 3. 启动服务

```bash
.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8001
```

也可以直接运行：

```bash
python main.py
```

默认端口为 `8000`，可通过 `PORT` 环境变量修改。

### 4. 访问页面

- 用户页面：<http://localhost:8000/>
- 管理后台：<http://localhost:8000/admin>
- API 文档：<http://localhost:8000/docs>

如果配置了 `USER_TOKEN`，用户页面会要求输入访问码。管理员密码可在启动日志中查看，或使用 `.env` 中的 `ADMIN_PASSWORD`。

## 用 Docker 构建自己的智能体

脚手架采用两层镜像：**一个镜像 = 一个单能力智能体**。基础镜像只含 Python 3.12 与框架依赖，由脚手架维护者构建；每个智能体在基础镜像上叠加自己的依赖、提示词和技能，因此不同智能体之间不会有依赖冲突。

```text
基础镜像  singleagentscope-base:py3.12   ← 脚手架 + 框架依赖，很少变动
   └─ 智能体镜像  pdf-agent:v1            ← requirements.txt + AGENT.yaml + skills/，几秒构建完成
```

### 1. 构建基础镜像

```bash
docker build -f Dockerfile.base -t singleagentscope-base:py3.12 .
# 国内网络可指定镜像源：
# docker build -f Dockerfile.base --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple -t singleagentscope-base:py3.12 .
```

### 2. 复制模板并改成你的智能体

```bash
cp -r examples/demo-agent my-agent
cd my-agent
```

只需修改三处，不要改脚手架源码：

| 文件                | 作用                                                                                   |
| ------------------- | -------------------------------------------------------------------------------------- |
| `requirements.txt`  | 智能体自己的 Python 依赖，构建期安装到镜像，不在启动时 `pip install`                    |
| `AGENT.yaml`        | `name`（智能体名）、`sys_prompt`（系统提示词）、`enable_shell`（默认 `false`）           |
| `skills/`           | 技能目录，随镜像分发；构建后不可通过后台热更新                                           |

`AGENT.yaml` 示例：

```yaml
name: pdf-agent
description: PDF 处理智能体
sys_prompt: 你是一个 PDF 处理助手……
enable_shell: false
```

配置优先级：`config.json`（后台修改结果，容器内位于 `/data` 卷）> `AGENT.yaml` > 默认值。删掉卷里的 `config.json` 即可回到镜像内的定义。

### 3. 构建并运行

```bash
docker build -t my-agent:v1 .
docker run -d --name my-agent -p 8001:8000 \
  -e LLM_API_KEY=sk-xxx \
  -e ADMIN_PASSWORD=your-password \
  -e ALLOW_SKILL_UPLOAD=false \
  -v my-agent-data:/data \
  my-agent:v1
```

密钥、模型地址、访问码全部通过环境变量在运行时注入，不会打进镜像。`/data` 卷保存 `config.json`；`/app/workspace` 可再挂一个卷作为文件读写工作区。

同时运行多个智能体可参考 `docker-compose.yml`：

```bash
docker compose up -d --build   # demo-agent :8001，pdf-agent :8002，密钥从同目录 .env 读取
```

### 设计约定

- 依赖只在构建期安装，保证镜像可复现、可回滚；
- 镜像只放"能力"（代码、依赖、技能、默认提示词），密钥与运行参数走环境变量；
- 一个容器只跑一个智能体，多个智能体用不同端口或编排工具区分；
- 容器内以非 root 用户运行，`execute_shell_command` 默认关闭，仅在可信环境按需在 `AGENT.yaml` 打开；
- 生产镜像设置 `ALLOW_SKILL_UPLOAD=false`，技能随镜像分发以保证可审计。

## 使用说明

### 用户对话

在用户页面输入消息，Enter 发送，Shift+Enter 换行。页面支持：

- Markdown 渲染；
- 流式正文显示；
- 工具调用状态提示；
- 停止生成；
- 清空当前浏览器中的对话；
- 本地保存用户访问码；
- 📎 上传附件（可多选，发送前以 chips 展示、可移除），随消息交给 Agent 解析；
- 输入区上方的"会话文件"折叠面板，列出本会话全部文件并可直接下载。

**文件如何被解析**：上传的文件存入本会话目录，Agent 收到文件清单后用文件读取 / Python 等工具自主读取解析（支持的格式取决于运行环境安装的依赖，如 PDF 需镜像内装 pypdf 等）。Agent 生成的文件产物同样落在会话目录，回复中会给出形如 `[文件名](/api/files/文件名?session_id=...)` 的下载链接，也可在会话文件面板下载。

**会话隔离**：每个浏览器持有一个持久 `session_id`（存 localStorage），文件落在 `workspace/{session_id}/`；同一浏览器刷新页面复用同一会话与文件。点击"清空对话"会开启新会话（新目录），旧会话文件仍保留在磁盘。不同会话之间的文件与工具执行互相隔离。

对话历史仅保存在当前页面内存中，服务端不为每个请求持久化会话。

### 管理后台

管理员登录后可以：

1. 查看当前已注册技能及加载错误；
2. 上传单个 `SKILL.md`；
3. 上传 `.zip` 或 `.skill` 技能包；
4. 修改全局 System Prompt；
5. 开启或关闭 `execute_shell_command`；
6. 保存配置并触发热重载。

同名技能上传后会覆盖旧版本。技能压缩包解压后总大小不得超过 20 MB。

## Skill 格式

每个技能目录必须包含 `SKILL.md`，文件顶部使用 YAML front matter 声明 `name` 和 `description`：

```markdown
---
name: demo-skill
description: 演示技能。当用户询问“掷骰子”或需要随机数时使用。
---

# Demo Skill

用户要掷骰子时，执行：

```bash
python3 scripts/roll.py 6
```

把输出原样告诉用户。
```

技能目录可以附带脚本、参考文档或其他资源，例如：

```text
skills/
└── demo-skill/
    ├── SKILL.md
    └── scripts/
        └── roll.py
```

也可以直接将技能放入 `skills/` 目录。服务启动或配置变更时会自动扫描并注册。

## API

### 用户接口

| 方法 | 路径        | 说明                         |
| ---- | ----------- | ---------------------------- |
| GET  | `/api/me`   | 校验用户访问码并返回服务信息 |
| POST | `/api/chat` | SSE 流式对话                 |
| POST | `/api/files` | 上传文件到会话目录（multipart：`file` + `session_id`，单文件 ≤ 20 MB） |
| GET  | `/api/files` | 列出会话文件（查询参数 `session_id`） |
| GET  | `/api/files/{name}` | 下载会话文件（查询参数 `session_id`，attachment） |

`session_id` 格式为 `^[A-Za-z0-9_-]{4,64}$`；文件接口非法 sid 返回 400，路径穿越返回 400，文件缺失返回 404。`/api/chat` 请求体可选 `session_id`（默认 `default`）与 `files`（本轮上传的文件名列表，注入为瞬时上下文，不写回历史）。

用户鉴权支持以下任意一种方式：

- 请求头 `X-User-Token`
- 查询参数 `token`

对话请求示例：

```bash
curl -N http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -H "X-User-Token: your-user-token" \
  -d '{
    "message": "帮我掷一个骰子",
    "history": [],
    "session_id": "my-session-01"
  }'
```

上传文件并让 Agent 解析：

```bash
curl http://localhost:8000/api/files \
  -H "X-User-Token: your-user-token" \
  -F "file=@report.pdf" -F "session_id=my-session-01"

curl -N http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -H "X-User-Token: your-user-token" \
  -d '{"message": "总结这份报告", "session_id": "my-session-01", "files": ["report.pdf"]}'
```

SSE 事件类型：

| 类型     | 含义                           |
| -------- | ------------------------------ |
| `delta`  | 正文增量                       |
| `status` | 工具调用等状态提示             |
| `reset`  | 清空此前流式显示的中间推理文本 |
| `done`   | 本轮完成，并携带最终文本       |
| `error`  | 处理失败                       |

### 管理接口

管理接口均需要请求头 `X-Admin-Token`。

| 方法 | 路径                | 说明                             |
| ---- | ------------------- | -------------------------------- |
| GET  | `/api/admin/skills` | 获取技能列表和加载错误           |
| GET  | `/api/admin/config` | 获取全局配置                     |
| PUT  | `/api/admin/config` | 更新 System Prompt 和 Shell 开关 |
| POST | `/api/admin/skills` | 上传技能文件                     |

上传技能示例：

```bash
curl http://localhost:8000/api/admin/skills \
  -H "X-Admin-Token: your-admin-password" \
  -F "file=@demo-skill.zip"
```

## 测试

测试依赖未包含在运行依赖中，可单独安装：

```bash
python -m pip install pytest httpx
pytest -q
```

测试覆盖：

- 用户与管理员鉴权；
- 静态页面；
- 未配置模型密钥时的 503 响应；
- SSE 文本差分；
- 工具调用时的 `reset` 与 `status` 事件；
- 会话历史回放；
- 技能容错加载；
- Shell 工具开关；
- 单文件与 ZIP 技能上传；
- 路径穿越、软链接、无效 front matter 等非法上传拦截；
- 文件上传 / 列表 / 下载接口（含 basename 归一、超限 413、穿越 400、缺失 404）；
- 会话隔离（sid 校验、每会话独立目录、无 sid 走 default）；
- 会话工具沙箱（路径逃逸拒绝、subprocess 工作目录隔离、技能复用、Shell 开关）；
- 对话注入工作目录指引与文件注记。

## 部署与安全建议

- **不要将带 Shell 或 Python 执行能力的服务直接暴露到公网。** 这些工具可以读取、写入或执行服务器代码，应仅在可信用户和可信网络环境中使用。
- 生产环境务必设置强 `USER_TOKEN` 和 `ADMIN_PASSWORD`，并通过 HTTPS 访问。
- 多用户或公网部署建议在管理后台关闭 `execute_shell_command`。
- `.env`、`config.json` 和运行后生成的 `skills/` 内容已被 `.gitignore` 忽略，请勿提交密钥或用户上传的技能。
- `workspace/` 按会话累积用户上传与 Agent 产物，不会自动清理，需定期手动清理；该目录同样已被 `.gitignore` 忽略。容器部署建议为 `/app/workspace` 挂载独立卷。
- 公网多用户部署务必设置 `USER_TOKEN`：会话目录以不可猜的 `session_id` 区隔，但文件接口与下载链接的访问控制仍依赖用户访问码。设置访问码后，面板下载会自动附带 `token` 查询参数；Agent 回复中的裸下载链接在开启访问码时需自行附加 `&token=...` 才能下载。
- 前端 Tailwind CSS、Alpine.js 和 marked 通过 CDN 加载；完全离线的内网环境需将对应资源下载到 `static/` 并修改 HTML 引用。
- 当前实现使用进程内全局状态和内存会话历史，不支持多进程共享状态。需要水平扩展时，应将会话、配置和技能状态迁移到外部存储。
- 对外部署请以容器方式运行（见"用 Docker 构建自己的智能体"），容器即为 Python/Shell 工具的隔离边界；不要在容器中挂载 Docker socket 或宿主机敏感目录。

## 环境变量

| 变量             | 默认值                     | 说明                                      |
| ---------------- | -------------------------- | ----------------------------------------- |
| `LLM_API_KEY`    | 空                         | 大模型 API 密钥；未配置时对话接口返回 503 |
| `LLM_BASE_URL`   | `https://api.deepseek.com` | OpenAI 兼容接口地址                       |
| `LLM_MODEL`      | `deepseek-chat`            | 模型名称                                  |
| `USER_TOKEN`     | 空                         | 普通用户访问码；空表示开放                |
| `ADMIN_PASSWORD` | 随机生成                   | 管理员密码                                |
| `MAX_ITERS`      | `10`                       | 单次请求的最大 ReAct 循环轮数             |
| `PORT`           | `8000`                     | `python main.py` 启动时使用的端口         |
| `ALLOW_SKILL_UPLOAD` | `true`                 | 是否允许后台在线上传技能；生产镜像建议关闭 |
| `CONFIG_PATH`    | `./config.json`           | `config.json` 落盘路径；容器内指向可写卷   |
