# 会话级文件上传 / 解析 / 下载 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在问答交互区增加会话级隔离的文件上传、Agent 自主解析与下载能力。

**Architecture:** 前端持有持久 `session_id`（localStorage），后端映射到 `workspace/{sid}/`；每请求构造绑定到该目录的 Toolkit（拷贝全局技能元数据 + 4 个路径校验/subprocess `cwd=` 的工具包装）；新增 `/api/files*` 上传/列表/下载接口；对话注入工作目录指引与瞬时文件注记；前端附件上传 + 会话文件面板 + Agent markdown 下载链接。

**Tech Stack:** Python 3.10+、FastAPI、AgentScope 1.0.19dev（ReActAgent/Toolkit）、Alpine.js 3 + Tailwind + marked（CDN，零构建）、pytest + FastAPI TestClient。

**Spec:** `docs/superpowers/specs/2026-12-01-session-file-upload-parse-download-design.md`

## Global Constraints

- `session_id` 格式 `^[A-Za-z0-9_-]{4,64}$`；`ChatRequest.session_id` 默认 `"default"`（向后兼容）。
- 上传大小限制复用 `MAX_UPLOAD_BYTES = 20 * 1024 * 1024`（20MB），超限 413。
- 上传文件名仅取 `Path(file.filename).name`；一切路径经 `_safe_join` 校验，逃逸拒绝。
- 执行工具用 subprocess `cwd=会话目录`；**禁止进程级 `os.chdir`，禁止给代码前置 `chdir`**。
- 技能复用：拷贝 `base.skills` 字典，**不重扫磁盘**。
- 文件注记瞬时：只注入本轮 live 消息，不写回前端历史。
- 沿用 `main.py` 单文件单体模式，新增代码以分节注释组织，不擅自拆模块。
- 前端零构建，Tailwind/Alpine/marked 走 CDN。
- 测试不新增运行依赖；直接调用 async 工具用 `asyncio.run()`（不引入 pytest-asyncio）。
- 工具包装逃逸返回错误 `ToolResponse`（不抛 HTTP）；HTTP 接口逃逸抛 `HTTPException(400)`。

## Review Focus

- **并发会话串扰**：两个会话同时执行工具，产物必须各落各自目录（subprocess `cwd=` 隔离，无全局 chdir）。→ Task 3 `test_bound_python_writes_to_session_dir` + `test_session_toolkit_isolated_dirs`。
- **下载路径穿越**：`/api/files/{name}` 传 `..` 或编码分隔符不得读出会话目录外文件，应 400/404。→ Task 2 `test_download_rejects_traversal`。
- **上传文件名覆盖**：`../../evil.txt` 必须取 basename 落在本会话目录，不得逃逸。→ Task 2 `test_upload_filename_basename_only`。
- **无 sid / 非法 sid 旧调用**：无 sid 走 default 不报错；非法 sid 文件接口 400、chat 422，不得 500。→ Task 1 `test_sid_pattern` + Task 4 `test_chat_without_sid_uses_default`。
- **Agent 绝对路径越权**：bound view/write 对会话目录外绝对路径必须拒绝（错误 ToolResponse）。→ Task 3 `test_bound_view_rejects_absolute_escape`。

---

### Task 1: 路径安全与会话身份基础

**Files:**
- Modify: `main.py`（新增常量与 helper，置于"路径与配置"分节后）
- Test: `tests/test_app.py`（新增 helper 测试 + `client` fixture 增 WORKSPACE_DIR 隔离）

**Interfaces:**
- Consumes: 现有 `WORKSPACE_DIR`、`re`、`Path`、`HTTPException`。
- Produces:
  - `SID_PATTERN: re.Pattern`（`^[A-Za-z0-9_-]{4,64}$`）
  - `_safe_join(base: Path, user_path: str) -> Path`（逃逸抛 `ValueError`）
  - `_require_sid(sid: str) -> str`（非法抛 `HTTPException(400, "非法的 session_id")`，合法原样返回）
  - `_session_dir(sid: str) -> Path`（`WORKSPACE_DIR / sid`，`mkdir(parents=True, exist_ok=True)` 后返回；假定 sid 已校验）

- [ ] **Step 1: 写失败测试**

在 `tests/test_app.py` 追加（`import asyncio` 已在后续任务用，此处先加 `import pytest` 已有）：

```python
def test_safe_join_relative_resolves_within_base(tmp_path):
    p = main._safe_join(tmp_path, "a/b.txt")
    assert p == (tmp_path / "a" / "b.txt").resolve()

def test_safe_join_rejects_parent_escape(tmp_path):
    with pytest.raises(ValueError):
        main._safe_join(tmp_path, "../evil.txt")

def test_safe_join_rejects_absolute_outside(tmp_path):
    with pytest.raises(ValueError):
        main._safe_join(tmp_path, "/etc/passwd")

def test_sid_pattern():
    assert main.SID_PATTERN.match("default")
    assert main.SID_PATTERN.match("sess-a")
    assert main.SID_PATTERN.match("a" * 64)
    assert not main.SID_PATTERN.match("abc")          # 过短
    assert not main.SID_PATTERN.match("../evil")      # 非法字符
    assert not main.SID_PATTERN.match("a" * 65)       # 过长

def test_require_sid_rejects_invalid():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        main._require_sid("../evil")
    assert ei.value.status_code == 400
    assert main._require_sid("sess-a") == "sess-a"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_app.py::test_safe_join_relative_resolves_within_base -v`
Expected: FAIL（`AttributeError: module 'main' has no attribute '_safe_join'`）

- [ ] **Step 3: 实现常量与 helper**

在 `main.py` 配置分节后新增。`_safe_join` 是安全关键，逻辑如下：

```python
SID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

def _safe_join(base: Path, user_path: str) -> Path:
    base = base.resolve()
    p = Path(user_path)
    p = (p if p.is_absolute() else base / p).resolve()
    if p != base and base not in p.parents:
        raise ValueError(f"非法路径: {user_path}")
    return p

def _require_sid(sid: str) -> str:
    if not SID_PATTERN.match(sid or ""):
        raise HTTPException(status_code=400, detail="非法的 session_id")
    return sid

def _session_dir(sid: str) -> Path:
    d = WORKSPACE_DIR / sid
    d.mkdir(parents=True, exist_ok=True)
    return d
```

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/pytest tests/test_app.py -k "safe_join or sid_pattern or require_sid" -v`
Expected: PASS（5 个）

- [ ] **Step 5: 更新 client fixture 隔离 WORKSPACE_DIR**

在 `tests/test_app.py` 的 `client` fixture 内（`monkeypatch.setattr(main, "state", ...)` 之前）追加：

```python
    monkeypatch.setattr(main, "WORKSPACE_DIR", tmp_path / "workspace")
```

Run: `.venv/bin/pytest tests/test_app.py -q`
Expected: 现有用例全 PASS（fixture 改动不回归）。

- [ ] **Step 6: 提交**

```bash
git add main.py tests/test_app.py
git commit -m "feat: add session id validation and path-safe join helpers"
```

---

### Task 2: 文件上传 / 列表 / 下载接口

**Files:**
- Modify: `main.py`（新增"用户文件接口"分节，置于管理接口分节前；`from fastapi import Form`；`from urllib.parse import quote`）
- Test: `tests/test_app.py`

**Interfaces:**
- Consumes: `_require_sid`、`_session_dir`、`_safe_join`（Task 1）；`MAX_UPLOAD_BYTES`、`verify_user`。
- Produces:
  - `POST /api/files`（multipart `file` + Form `session_id`）→ `{"name": str, "size": int, "url": str}`
  - `GET /api/files?session_id=`→ `[{"name": str, "size": int, "mtime": float, "url": str}]`
  - `GET /api/files/{name}?session_id=`→ `FileResponse`（attachment）
  - `url` 形如 `/api/files/{quote(name)}?session_id={sid}`

- [ ] **Step 1: 写失败测试**

```python
def test_upload_file_saves_to_session(client):
    r = client.post("/api/files", files={"file": ("a.txt", b"hello", "text/plain")},
                    data={"session_id": "sess-a"}, headers=USER)
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "a.txt" and r.json()["size"] == 5
    assert (main.WORKSPACE_DIR / "sess-a" / "a.txt").read_bytes() == b"hello"

def test_upload_requires_user_token(client):
    r = client.post("/api/files", files={"file": ("a.txt", b"x", "text/plain")},
                    data={"session_id": "sess-a"})
    assert r.status_code == 401

def test_upload_filename_basename_only(client):
    client.post("/api/files", files={"file": ("../../evil.txt", b"pwn", "text/plain")},
                data={"session_id": "sess-a"}, headers=USER)
    assert (main.WORKSPACE_DIR / "sess-a" / "evil.txt").read_bytes() == b"pwn"
    assert not (main.WORKSPACE_DIR.parent / "evil.txt").exists()

def test_upload_oversize_returns_413(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 4)
    r = client.post("/api/files", files={"file": ("a.txt", b"toolong", "text/plain")},
                    data={"session_id": "sess-a"}, headers=USER)
    assert r.status_code == 413

def test_list_files_isolated_per_session(client):
    client.post("/api/files", files={"file": ("a.txt", b"x", "text/plain")},
                data={"session_id": "sess-a"}, headers=USER)
    r = client.get("/api/files", params={"session_id": "sess-b"}, headers=USER)
    assert r.status_code == 200 and r.json() == []
    r2 = client.get("/api/files", params={"session_id": "sess-a"}, headers=USER)
    assert [f["name"] for f in r2.json()] == ["a.txt"]

def test_download_file_content(client):
    client.post("/api/files", files={"file": ("a.txt", b"hello", "text/plain")},
                data={"session_id": "sess-a"}, headers=USER)
    r = client.get("/api/files/a.txt", params={"session_id": "sess-a"}, headers=USER)
    assert r.status_code == 200 and r.content == b"hello"

def test_download_missing_returns_404(client):
    r = client.get("/api/files/nope.txt", params={"session_id": "sess-a"}, headers=USER)
    assert r.status_code == 404

def test_download_rejects_traversal(client):
    # 用编码点号避免 httpx 对字面 ".." 做 URL 规范化；服务端解码为 ".." 触发 _safe_join 逃逸
    r = client.get("/api/files/%2e%2e", params={"session_id": "sess-a"}, headers=USER)
    assert r.status_code == 400

def test_file_invalid_sid_returns_400(client):
    assert client.get("/api/files", params={"session_id": "../evil"}, headers=USER).status_code == 400
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_app.py::test_upload_file_saves_to_session -v`
Expected: FAIL（404，路由未注册）

- [ ] **Step 3: 实现三个接口**

签名与关键行为（body 由实现者按测试补全）：

```python
@app.post("/api/files")
async def upload_file(file: UploadFile = File(...), session_id: str = Form(...),
                      _: None = Depends(verify_user)) -> dict:
    # _require_sid -> _session_dir；name = Path(file.filename or "").name，空则 400；
    # raw = await file.read()；len > MAX_UPLOAD_BYTES -> 413；
    # _safe_join(d, name) 防穿越后 write_bytes；返回 {name, size, url}

@app.get("/api/files")
async def list_files(session_id: str = Query(...), _: None = Depends(verify_user)) -> list[dict]:
    # _require_sid -> _session_dir；遍历 d.iterdir() 仅文件（非递归）；
    # 每项 {name, size=stat.st_size, mtime=stat.st_mtime, url}

@app.get("/api/files/{name}")
async def download_file(name: str, session_id: str = Query(...),
                        _: None = Depends(verify_user)) -> FileResponse:
    # _require_sid -> _session_dir；_safe_join(d, name) 捕获 ValueError -> 400；
    # 不存在/非文件 -> 404；FileResponse(path, filename=name, media_type="application/octet-stream")
```

`url` 统一用 `f"/api/files/{quote(name)}?session_id={sid}"`。`_safe_join` 的 `ValueError` 在接口层转 `HTTPException(400, "非法路径")`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/pytest tests/test_app.py -k "upload or list_files or download or file_invalid_sid" -v`
Expected: PASS（9 个）

- [ ] **Step 5: 提交**

```bash
git add main.py tests/test_app.py
git commit -m "feat: add session-scoped file upload/list/download endpoints"
```

---

### Task 3: 会话工具沙箱

**Files:**
- Modify: `main.py`（新增"会话工具沙箱"分节；`import sys`、`import tempfile`、`from functools import partial`；`from agentscope.tool import ToolResponse`；`from agentscope.message import TextBlock`）
- Test: `tests/test_app.py`

**Interfaces:**
- Consumes: `_safe_join`（Task 1）；原生 `view_text_file`/`write_text_file`（已 import）；`Toolkit`。
- Produces:
  - `_capture(proc: asyncio.subprocess.Process, timeout: float) -> ToolResponse`
  - `bound_view_text_file(file_path: str, ranges: list[int] | None = None, *, work_dir: str) -> ToolResponse`
  - `bound_write_text_file(file_path: str, content: str, ranges: list[int] | None = None, *, work_dir: str) -> ToolResponse`
  - `bound_execute_python_code(code: str, timeout: float = 300, *, work_dir: str) -> ToolResponse`
  - `bound_execute_shell_command(command: str, timeout: int = 300, *, work_dir: str) -> ToolResponse`
  - `build_session_toolkit(base: Toolkit, session_dir: Path, enable_shell: bool) -> Toolkit`

- [ ] **Step 1: 写失败测试**

```python
def test_bound_view_resolves_relative(tmp_path):
    d = tmp_path / "sess"; d.mkdir()
    (d / "a.txt").write_text("hello")
    resp = asyncio.run(main.bound_view_text_file("a.txt", work_dir=str(d)))
    assert "hello" in resp.content[0]["text"]

def test_bound_view_rejects_parent_escape(tmp_path):
    d = tmp_path / "sess"; d.mkdir()
    resp = asyncio.run(main.bound_view_text_file("../secret.txt", work_dir=str(d)))
    assert "非法路径" in resp.content[0]["text"]

def test_bound_view_rejects_absolute_escape(tmp_path):
    d = tmp_path / "sess"; d.mkdir()
    resp = asyncio.run(main.bound_view_text_file("/etc/passwd", work_dir=str(d)))
    assert "非法路径" in resp.content[0]["text"]

def test_bound_write_creates_in_session_dir(tmp_path):
    d = tmp_path / "sess"; d.mkdir()
    asyncio.run(main.bound_write_text_file("out.txt", "data", work_dir=str(d)))
    assert (d / "out.txt").read_text() == "data"

def test_bound_python_writes_to_session_dir(tmp_path):
    d = tmp_path / "sess"; d.mkdir()
    resp = asyncio.run(main.bound_execute_python_code(
        "open('out.txt','w').write('hi')", work_dir=str(d)))
    assert "<returncode>0</returncode>" in resp.content[0]["text"]
    assert (d / "out.txt").read_text() == "hi"

def test_bound_shell_cwd_is_session_dir(tmp_path):
    d = tmp_path / "sess"; d.mkdir()
    resp = asyncio.run(main.bound_execute_shell_command("pwd", work_dir=str(d)))
    assert str(d) in resp.content[0]["text"]

def test_session_toolkit_reuses_skills_and_hides_work_dir(client):
    (main.SKILLS_DIR / "demo").mkdir()
    (main.SKILLS_DIR / "demo" / "SKILL.md").write_text(GOOD_SKILL)
    main.reload_toolkit()
    tk = main.build_session_toolkit(main.state.toolkit, main.WORKSPACE_DIR / "sess-a", True)
    assert tk.get_agent_skill_prompt() is not None
    schemas = tk.get_json_schemas()
    names = [t["function"]["name"] for t in schemas]
    assert {"view_text_file", "write_text_file", "execute_python_code", "execute_shell_command"} <= set(names)
    for t in schemas:
        assert "work_dir" not in t["function"]["parameters"].get("properties", {})

def test_session_toolkit_shell_off(client):
    tk = main.build_session_toolkit(main.state.toolkit, main.WORKSPACE_DIR / "sess-a", False)
    names = [t["function"]["name"] for t in tk.get_json_schemas()]
    assert "execute_shell_command" not in names
    assert "execute_python_code" in names

def test_session_toolkit_isolated_dirs(tmp_path):
    a = tmp_path / "a"; b = tmp_path / "b"; a.mkdir(); b.mkdir()
    asyncio.run(main.bound_execute_python_code("open('f.txt','w').write('A')", work_dir=str(a)))
    asyncio.run(main.bound_execute_python_code("open('f.txt','w').write('B')", work_dir=str(b)))
    assert (a / "f.txt").read_text() == "A"
    assert (b / "f.txt").read_text() == "B"
```

在 `tests/test_app.py` 顶部 import 区追加 `import asyncio`。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_app.py::test_bound_view_resolves_relative -v`
Expected: FAIL（`AttributeError: ... bound_view_text_file`）

- [ ] **Step 3: 实现 `_capture` 与文件工具包装**

`_capture` 复用原生超时/输出契约（算法固定，给出 body）：

```python
async def _capture(proc, timeout: float) -> ToolResponse:
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
        stdout, stderr = await proc.communicate()
        out, err, rc = stdout.decode("utf-8"), stderr.decode("utf-8"), proc.returncode
    except asyncio.TimeoutError:
        rc = -1
        try:
            proc.terminate()
            stdout, stderr = await proc.communicate()
            out, err = stdout.decode("utf-8"), stderr.decode("utf-8")
        except ProcessLookupError:
            out, err = "", ""
        err += f"\nTimeoutError: exceeded {timeout}s."
    return ToolResponse(content=[TextBlock(type="text",
        text=f"<returncode>{rc}</returncode><stdout>{out}</stdout><stderr>{err}</stderr>")])
```

文件包装：`_safe_join(Path(work_dir), file_path)` 捕获 `ValueError` → 返回错误 `ToolResponse`（text 含"非法路径"）；否则以解析后的绝对路径 `str(p)` 调用原生 `view_text_file`/`write_text_file` 并返回。docstring 镜像原生工具描述。

- [ ] **Step 4: 实现执行工具包装与 `build_session_toolkit`**

`bound_execute_python_code`：`tempfile.TemporaryDirectory()` 写脚本（镜像原生），`asyncio.create_subprocess_exec(sys.executable, "-u", temp_file, stdout=PIPE, stderr=PIPE, cwd=work_dir, env=...)`，`return await _capture(proc, timeout)`。
`bound_execute_shell_command`：`asyncio.create_subprocess_shell(command, stdout=PIPE, stderr=PIPE, cwd=work_dir, bufsize=0)`，`return await _capture(proc, timeout)`。

```python
def build_session_toolkit(base: Toolkit, session_dir: Path, enable_shell: bool) -> Toolkit:
    tk = Toolkit()
    tk.skills = dict(base.skills)
    wd = str(session_dir)
    tk.register_tool_function(partial(bound_view_text_file, work_dir=wd))
    tk.register_tool_function(partial(bound_write_text_file, work_dir=wd))
    tk.register_tool_function(partial(bound_execute_python_code, work_dir=wd))
    if enable_shell:
        tk.register_tool_function(partial(bound_execute_shell_command, work_dir=wd))
    return tk
```

- [ ] **Step 5: 运行测试确认通过**

Run: `.venv/bin/pytest tests/test_app.py -k "bound or session_toolkit" -v`
Expected: PASS（9 个）

- [ ] **Step 6: 提交**

```bash
git add main.py tests/test_app.py
git commit -m "feat: add session-bound tool sandbox with cwd isolation"
```

---

### Task 4: 对话流程接入

**Files:**
- Modify: `main.py`（`ChatRequest` 增字段；新增 `WORKSPACE_GUIDE` 常量；`stream_chat` 改造）
- Test: `tests/test_app.py`

**Interfaces:**
- Consumes: `build_session_toolkit`（Task 3）、`_session_dir`（Task 1）、`state.toolkit`/`state.config`。
- Produces:
  - `ChatRequest.session_id: str = Field(default="default", pattern=r"^[A-Za-z0-9_-]{4,64}$")`
  - `ChatRequest.files: list[str] = Field(default_factory=list)`
  - `WORKSPACE_GUIDE: str`（含 `{sid}` 与转义 `{{name}}`，用 `.format(sid=...)`）
  - `stream_chat` 使用会话 Toolkit、注入工作目录指引与瞬时文件注记

- [ ] **Step 1: 写失败测试**

```python
def test_chat_injects_file_note_and_workspace(client):
    seen = {}
    class RecordingModel(FakeModel):
        async def __call__(self, prompt, tools=None, tool_choice=None):
            seen["prompt"] = prompt
            return await super().__call__(prompt, tools, tool_choice)
    main.state.model = RecordingModel([[[T("ok")]]])
    client.post("/api/chat", json={"message": "解析这个", "session_id": "sess-a",
                                   "files": ["report.pdf"]}, headers=USER)
    blob = json.dumps(seen["prompt"], ensure_ascii=False)
    assert "report.pdf" in blob and "工作目录" in blob and "sess-a" in blob

def test_chat_without_sid_uses_default(client):
    main.state.model = FakeModel([[[T("ok")]]])
    r = client.post("/api/chat", json={"message": "hi"}, headers=USER)
    assert r.status_code == 200
    assert (main.WORKSPACE_DIR / "default").is_dir()

def test_chat_invalid_sid_returns_422(client):
    main.state.model = FakeModel([[[T("ok")]]])
    r = client.post("/api/chat", json={"message": "hi", "session_id": "../evil"}, headers=USER)
    assert r.status_code == 422
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/pytest tests/test_app.py::test_chat_injects_file_note_and_workspace -v`
Expected: FAIL（prompt 不含"工作目录"/文件注记）

- [ ] **Step 3: 实现 ChatRequest 字段与 WORKSPACE_GUIDE**

```python
WORKSPACE_GUIDE = (
    "\n\n[工作目录] 你的文件工作目录是当前会话专属目录，所有相对路径都相对于它；读写文件请用相对路径。"
    "你生成的文件产物会保存在该目录，用户可下载。生成文件后请在回复中提供下载链接："
    "[文件名](/api/files/{{name}}?session_id={sid})"
)
```

`ChatRequest` 增 `session_id`（default="default"，pattern 同上）与 `files`（default_factory=list）。

- [ ] **Step 4: 改造 stream_chat**

在构造 agent 前：
```python
session_dir = _session_dir(req.session_id)
toolkit = build_session_toolkit(state.toolkit, session_dir, state.config.enable_shell)
sys_prompt = state.config.sys_prompt + WORKSPACE_GUIDE.format(sid=req.session_id)
message = req.message
if req.files:
    message += "\n\n[系统] 本轮用户上传了以下文件（位于你的工作目录，相对路径）：\n"
    message += "\n".join(f"- {n}" for n in req.files)
    message += "\n请使用工具读取并解析这些文件来回答。"
```
ReActAgent 用 `sys_prompt=sys_prompt`、`toolkit=toolkit`；`agent.reply(Msg("user", message, "user"))`。历史回放逻辑不变。

- [ ] **Step 5: 运行测试确认通过 + 全量回归**

Run: `.venv/bin/pytest tests/test_app.py -q`
Expected: 全部 PASS（含现有 SSE/历史/技能用例不回归）。

- [ ] **Step 6: 提交**

```bash
git add main.py tests/test_app.py
git commit -m "feat: wire session workspace and file context into chat flow"
```

---

### Task 5: 前端交互（附件 + 会话文件面板）

**Files:**
- Modify: `static/index.html`（`chat()` 增 sid/附件/面板状态与方法；输入区与消息流模板增 UI）

**Interfaces:**
- Consumes: `POST/GET /api/files`（Task 2）、`/api/chat` 带 `session_id`+`files`（Task 4）。
- Produces: 前端零构建 UI；`chat()` 新增 `sid`、`pendingFiles`、`files`、`panelOpen` 状态与 `pickFiles`/`uploadPending`/`refreshFiles`/`removeFile` 方法。

- [ ] **Step 1: sid 管理**

`chat()` 增 `sid: localStorage.getItem('ga_sid') || crypto.randomUUID()`，`init()` 中 `localStorage.setItem('ga_sid', this.sid)`。`clearChat()` 改为：`this.sid = crypto.randomUUID(); localStorage.setItem('ga_sid', this.sid); this.messages = []; this.refreshFiles();`。

- [ ] **Step 2: 附件选择与上传**

输入区加 📎 按钮触发隐藏 `<input type="file" multiple x-ref="fileInput" @change="pickFiles($event)">`；已选文件以 chips 展示（`pendingFiles`，可 `removeFile(i)`）。`send()` 开头：若有 `pendingFiles`，先逐个 `POST /api/files`（FormData：file + session_id=this.sid，带 headers），收集返回 name 到 `files`；上传失败则 assistant 气泡显示错误并 return。随后 `/api/chat` body 增 `session_id: this.sid, files`。发送后清空 `pendingFiles`。

- [ ] **Step 3: 会话文件面板**

输入区上方加可折叠面板（`panelOpen`），`refreshFiles()` 调 `GET /api/files?session_id=this.sid` 填充 `files` 列表；每项显示 name + size + `<a :href="f.url" target="_blank">下载</a>`。`init()`、上传后、每轮 `done` 后调 `refreshFiles()`。

- [ ] **Step 4: 静态冒烟测试**

在 `tests/test_app.py` 追加（验证页面 wiring 存在，零构建无 JS 测试框架）：

```python
def test_index_has_file_ui(client):
    html = client.get("/").text
    assert "/api/files" in html
    assert "ga_sid" in html
```

Run: `.venv/bin/pytest tests/test_app.py::test_index_has_file_ui -v`
Expected: PASS

- [ ] **Step 5: 浏览器手动验证**

启动 `.venv/bin/uvicorn main:app --port 8000`（需 `.env` 有 LLM_API_KEY），用 RunPreview 打开页面，验证：上传一个 txt → 面板出现该文件 → 发消息让 Agent 读取 → 回复含内容 → 点面板下载按钮取回原件 → 让 Agent 生成一个文件 → 回复出现下载链接且可下载 → 清空对话后面板清空（新会话）。

- [ ] **Step 6: 提交**

```bash
git add static/index.html tests/test_app.py
git commit -m "feat: add attachment upload and session file panel to chat UI"
```

---

### Task 6: 文档与全量回归

**Files:**
- Modify: `README.md`（用户接口表、使用说明、安全/环境变量补充）

**Interfaces:**
- Consumes: Task 2/4 的接口与行为。
- Produces: 与实现一致的文档。

- [ ] **Step 1: 更新 README**

- 用户接口表增 `POST /api/files`、`GET /api/files`、`GET /api/files/{name}`（均用户鉴权，带 `session_id`）。
- "用户对话"使用说明增：附件上传、Agent 自主解析、会话文件面板下载、Agent 下载链接；会话隔离（每浏览器持久 sid，清空对话开新会话，文件落 `workspace/{sid}/`）。
- "部署与安全建议"增：`workspace/` 按会话累积，需手动清理；公网多用户务必设 `USER_TOKEN`。
- 测试覆盖清单增文件接口/会话隔离/工具沙箱。

- [ ] **Step 2: 全量回归**

Run: `.venv/bin/pytest tests/test_app.py -q`
Expected: 全部 PASS。

- [ ] **Step 3: 提交**

```bash
git add README.md
git commit -m "docs: document session file upload/parse/download and isolation"
```