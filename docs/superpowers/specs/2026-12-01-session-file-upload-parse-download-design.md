# 会话级文件上传 / 解析 / 下载 设计

## 概述

在现有 SingleAgentscope（AgentScope ReActAgent + FastAPI + Alpine.js 单页）的问答交互区增加文件能力：用户可上传文件、让 Agent 解析文件内容回答问题、并下载上传原件与 Agent 生成的产物。核心约束是**会话级隔离**：每个浏览器会话拥有独立的 workspace 子目录，工具执行与文件读写都被绑定到该目录，互不干扰。

四项已确认决策：

1. **解析方式**：Agent 自主解析——文件存入会话目录，把相对路径告知 Agent，由它用现有工具按需读取解析（支持任意格式，取决于镜像依赖）。
2. **会话生命周期**：浏览器持久会话——`session_id` 存 localStorage，同一浏览器复用同一 workspace；"清空对话"开新会话。
3. **隔离方案**：每会话子目录 + 工具包装硬隔离（路径校验 + subprocess `cwd=`）。
4. **下载暴露**：思路 3——会话文件面板（兜底）+ Agent 回复中的 markdown 下载链接。

## 现状与问题（基于代码）

- `main.py:stream_chat` 每次请求新建 `ReActAgent` + 空 `InMemoryMemory`，历史由前端 `req.history` 回放；**服务端无会话身份**。
- `state.toolkit` 全局共享，注册的是 AgentScope 裸工具。
- `WORKSPACE_DIR`（`BASE_DIR/workspace`）启动时 mkdir，但从未被任何工具使用。
- 工具路径行为无沙箱：`view_text_file`/`write_text_file` 用 `os.path.expanduser`，相对路径按进程 CWD（BASE_DIR）解析，绝对路径可读写任意文件；`execute_python_code`/`execute_shell_command` 的子进程未传 `cwd=`，继承 BASE_DIR。

由此产生四类隔离问题：命名冲突、越权读取、历史回放路径失效、并发下无法用进程级 `os.chdir` 切目录。

**关键可行性事实**：AgentScope 的 `register_agent_skill` 只往 `toolkit.skills`（`dict[str, AgentSkill]`，纯元数据 name/description/dir）写入，并据此生成 `get_agent_skill_prompt()`；**技能不注册工具函数**，其执行依赖那 4 个通用工具。因此按会话复用技能只需拷贝 `skills` 字典，无需重扫磁盘。`Toolkit.register_tool_function` 支持 `partial`，会自动把 partial 的 keywords 提取为 `preset_kwargs`（对 Agent 隐藏）。

## 架构

引入"会话 workspace 层"：前端持有持久 `session_id` → 后端映射到 `workspace/{sid}/` → 每请求构造绑定到该目录的 Toolkit → 文件接口与工具执行全部落在该目录内。单进程、无外部存储，沿用现有安全姿态。

```
浏览器 (localStorage: ga_sid)
  │  session_id 随 /api/chat 与 /api/files* 携带
  ▼
FastAPI
  ├─ /api/files (POST/GET) ──► workspace/{sid}/           上传 / 列表 / 下载
  └─ /api/chat ──► build_session_toolkit(base, sid)
                     ├─ 拷贝 base.skills（免重扫）
                     └─ 注册 4 个绑定工具（路径校验 / cwd=sid 目录）
                   ReActAgent(sys_prompt + 工作目录指引, toolkit=会话Toolkit)
```

## 组件与接口

### 1. 会话身份

- 前端：`ga_sid` 存 localStorage；首次加载 `crypto.randomUUID()` 生成；`clearChat()` 重新生成 sid、清空消息、刷新文件面板。
- 后端校验：`session_id` 必须匹配 `^[A-Za-z0-9_-]{4,64}$`，否则 400。映射 `WORKSPACE_DIR / sid`，首次使用懒创建（`mkdir(parents=True, exist_ok=True)`）。
- `ChatRequest.session_id: str = "default"`（带上述格式校验）——**默认值保证现有测试与无 sid 调用向后兼容**；前端始终传真实 UUID。

### 2. 会话 Toolkit 与工具沙箱（核心）

新增 `build_session_toolkit(base: Toolkit, session_dir: Path, enable_shell: bool) -> Toolkit`：

```python
tk = Toolkit()
tk.skills = dict(base.skills)          # 复用技能元数据，免重扫
tk.register_tool_function(partial(bound_view_text_file, work_dir=str(session_dir)))
tk.register_tool_function(partial(bound_write_text_file, work_dir=str(session_dir)))
tk.register_tool_function(partial(bound_execute_python_code, work_dir=str(session_dir)))
if enable_shell:
    tk.register_tool_function(partial(bound_execute_shell_command, work_dir=str(session_dir)))
return tk
```

`work_dir` 经 partial 成为 preset_kwargs，对 Agent 隐藏，不出现在 JSON schema。

**路径安全 helper** `_safe_join(base: Path, user_path: str) -> Path`：
- `base = base.resolve()`；绝对 `user_path` 直接 resolve，相对则 `(base / user_path).resolve()`。
- 校验 `p == base` 或 `base in p.parents`，否则视为逃逸。
- HTTP 接口（上传/下载）逃逸时抛 `HTTPException(400, "非法路径")`；工具包装逃逸时返回错误 `ToolResponse`（与原生工具风格一致，不抛 HTTP）。

**文件工具包装**（`bound_view_text_file` / `bound_write_text_file`）：
- 签名保留原生参数（`file_path`、`ranges` 等）+ 隐藏的 `work_dir`；docstring 镜像原生工具描述（保证 Agent 看到的工具说明不变）。
- 用 `_safe_join` 把 `file_path` 解析为会话目录内的绝对路径，逃逸则返回错误 ToolResponse。
- 以解析后的绝对路径调用原生 `view_text_file` / `write_text_file`。

**执行工具包装**（`bound_execute_python_code` / `bound_execute_shell_command`）：
- 用 `asyncio.create_subprocess_exec`（python：`sys.executable -u 临时脚本`）/ `create_subprocess_shell`（shell），**传 `cwd=work_dir`**。
- 抽共享 helper `_run_in_dir(...) -> ToolResponse` 复用原生超时/输出处理：`asyncio.wait_for(proc.wait(), timeout)`，捕获 stdout/stderr，超时 terminate，返回 `<returncode>/<stdout>/<stderr>` 格式（与原生一致）。
- **不用 `os.chdir`（进程级、并发不安全），不给代码前置 `chdir`（破坏 `from __future__` 首句约束）**。subprocess `cwd=` 按会话隔离且并发安全。

### 3. 文件接口（均 `Depends(verify_user)`）

| 方法 | 路径 | 入参 | 行为 | 返回 |
|---|---|---|---|---|
| POST | `/api/files` | multipart `file: UploadFile` + `session_id: str`（Form） | 校验 sid；文件名取 `Path(file.filename).name`，空/非法拒绝；读 bytes 复用 `MAX_UPLOAD_BYTES`（20MB），超限 413；写入 `workspace/{sid}/{name}`，同名覆盖 | `{name, size, url}` |
| GET | `/api/files` | query `session_id` | 校验 sid；列出会话目录内文件（非递归） | `[{name, size, mtime, url}]` |
| GET | `/api/files/{name}` | query `session_id` | 校验 sid；`_safe_join` 防穿越；不存在 404 | `FileResponse(path, filename=name, media_type="application/octet-stream")` |

`url` 形如 `/api/files/{name}?session_id={sid}`（name 需 URL 编码）。

### 4. 对话流程与 Agent 感知

`ChatRequest` 增字段：
```python
session_id: str = "default"        # 格式校验 ^[A-Za-z0-9_-]{4,64}$
files: list[str] = Field(default_factory=list)   # 本轮已上传的相对文件名
```

`stream_chat` 改动：
1. `session_dir = WORKSPACE_DIR / req.session_id`，mkdir。
2. `toolkit = build_session_toolkit(state.toolkit, session_dir, state.config.enable_shell)`，传给 ReActAgent。
3. sys_prompt 追加工作目录指引（常量模板，注入 sid）：
   ```
   {config.sys_prompt}

   [工作目录] 你的文件工作目录是当前会话专属目录，所有相对路径都相对于它；读写文件请用相对路径。
   你生成的文件产物会保存在该目录，用户可下载。生成文件后请在回复中提供下载链接：
   [文件名](/api/files/{name}?session_id={sid})
   ```
4. 若 `req.files` 非空，给本轮 user 消息追加注记：
   ```
   {message}

   [系统] 本轮用户上传了以下文件（位于你的工作目录，相对路径）：
   - report.pdf
   - data.csv
   请使用工具读取并解析这些文件来回答。
   ```
5. 历史回放机制不变（仍取 `req.history[-MAX_HISTORY:]`）；因 sid 持久，旧消息中的相对路径回放时仍绑定同一会话目录，保持一致。

**注记是瞬时的**：文件注记只追加到本轮发给 `agent.reply` 的 live 消息，不写回前端历史。前端 `messages` 仍存用户原始文本（不含注记），下一轮历史回放的是原始文本；文件本身持久留在会话目录，工作目录指引会让 Agent 知道它们存在。

### 5. 前端交互（static/index.html，思路 3）

- **sid 管理**：`chat()` 增 `sid`（localStorage `ga_sid`，无则 `crypto.randomUUID()`）；`clearChat()` 生成新 sid 并写回 localStorage、`messages=[]`、刷新面板。
- **附件**：输入区加 📎 按钮触发隐藏 `<input type="file" multiple>`；已选文件以 chips 展示，可移除；`send()` 时先逐个 `POST /api/files`（带 sid），收集返回 name，再带 `session_id`+`files` 发 `/api/chat`；上传失败在 assistant 气泡显示错误。
- **会话文件面板**：输入区上方可折叠面板，`init()` / 上传后 / 每轮 `done` 后调 `GET /api/files?session_id=` 刷新；每项显示 name + size + 下载按钮（`<a :href="url">`）。
- **Agent 下载链接**：marked 正常渲染回复中的 `/api/files/...` 链接，点击同源下载（Content-Disposition attachment）。
- 所有 fetch 沿用 `headers()`（X-User-Token）。

## 安全与并发

- sid 为不可猜 UUID + `verify_user` 双层；文件接口与工具包装双重路径校验（`_safe_join`）。
- 公网多用户部署仍建议设 `USER_TOKEN`（沿用 README 现有安全姿态，不新增鉴权体系）。
- 每请求独立 Toolkit + subprocess `cwd=`，无进程级 chdir → 并发安全。
- 文件名仅取 basename，拒绝路径分隔符与穿越；下载同样 `_safe_join`。

## 测试计划

pytest，沿用现有风格（`client` fixture monkeypatch `SKILLS_DIR`/`CONFIG_PATH`/`state`；新增 monkeypatch `WORKSPACE_DIR` 到 `tmp_path/workspace`；FakeModel/RecordingModel）。

- **sid 校验**：非法 sid（含 `../`、过短、非法字符）→ 文件接口 400。
- **上传**：落盘到 `workspace/{sid}/{name}`；超 20MB → 413；穿越文件名（`../../evil.txt`）被拒/取 basename；同名覆盖。
- **会话隔离**：sid A 上传的文件不出现在 sid B 的列表；sid B 下载 sid A 的文件名 → 404（各自目录）。
- **下载**：正确返回文件内容；穿越 name 拒绝；不存在 404。
- **工具绑定**：`_safe_join` 相对路径解析到会话目录、`../` 逃逸拒绝；`bound_execute_python_code` 执行写相对路径文件的代码 → 产物落在会话目录（验证 cwd）。
- **对话注入**：RecordingModel 断言 prompt 含文件注记与工作目录指引；会话 Toolkit 的 `skills` 与全局一致、`get_agent_skill_prompt()` 非空。
- **向后兼容**：现有全部用例不回归（无 sid 走 default）。

## 范围边界

**本期做**：会话身份、每会话 workspace 与工具沙箱、文件上传/列表/下载接口、对话注入与下载链接指引、前端附件与文件面板、上述测试。

**本期不做（YAGNI）**：
- 会话目录自动清理/TTL（A 持久会话；README 说明手动清理 `workspace/`）。
- OS 级容器/沙箱进程隔离。
- 服务端预解析（PDF/Excel 文本提取）——解析交给 Agent 工具与镜像依赖。
- 多文件并发上传优化、断点续传、上传进度条。

## 涉及文件

- `main.py`：`ChatRequest` 增字段；`_safe_join`、`_run_in_dir`、4 个 bound 工具、`build_session_toolkit`；`stream_chat` 改造；3 个 `/api/files*` 接口；工作目录指引常量。
- `static/index.html`：sid 管理、附件上传、会话文件面板、send 流程。
- `tests/test_app.py`：新增文件接口/隔离/工具绑定/注入用例；fixture 增 WORKSPACE_DIR 隔离。
- `README.md`：用户接口表增 `/api/files*`；使用说明增文件能力与会话隔离；环境变量/安全说明补充 workspace 清理。