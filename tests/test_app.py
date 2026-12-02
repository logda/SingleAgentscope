"""SingleAgentscope 接口测试：鉴权 / 静态页 / SSE 协议 / 技能上传与热加载。

鉴权相关环境变量在导入 main 之前设置（main 在导入时读取 .env）。
"""

import io
import json
import os
import zipfile
import asyncio
import time

import pytest

os.environ["USER_TOKEN"] = "user123"
os.environ["ADMIN_PASSWORD"] = "adminpw"
os.environ.pop("LLM_API_KEY", None)

import main  # noqa: E402
from agentscope.message import TextBlock, ToolUseBlock  # noqa: E402
from agentscope.model._model_response import ChatResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Admin-Token": "adminpw"}
USER = {"X-User-Token": "user123"}

GOOD_SKILL = "---\nname: demo-skill\ndescription: A demo skill for tests.\n---\n# Demo\n"
GOOD_SKILL_2 = "---\nname: another-skill\ndescription: Another one.\n---\n# Another\n"
BAD_SKILL = "---\nname: bad-skill\n---\n# 缺少 description\n"


class FakeModel:
    """按顺序返回预设内容的假模型，用于验证 SSE 协议。

    遵循 AgentScope 的流式契约：同一轮推理内每个分片的 text 是**累积文本**。
    turns: 每个元素是一轮推理，内部是该轮依次产出的分片快照（block 列表）。
    """

    stream = True

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0

    async def __call__(self, prompt, tools=None, tool_choice=None):
        snapshots = self.turns[min(self.calls, len(self.turns) - 1)]
        self.calls += 1

        async def gen():
            for blocks in snapshots:
                yield ChatResponse(content=list(blocks), id=f"fake-{self.calls}")

        return gen()


def T(text: str) -> TextBlock:
    return TextBlock(type="text", text=text)


def parse_sse(text: str) -> list[dict]:
    events = []
    for frame in text.split("\n\n"):
        for line in frame.split("\n"):
            if line.startswith("data:"):
                events.append(json.loads(line[5:]))
    return events


def make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    skills = tmp_path / "skills"
    skills.mkdir()
    monkeypatch.setattr(main, "SKILLS_DIR", skills)
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(main, "AGENT_FILE", tmp_path / "AGENT.yaml")
    # 隔离本机 .env 中的密钥，保证"未配置模型"场景可测
    monkeypatch.setattr(main, "LLM_API_KEY", "")
    monkeypatch.setattr(main, "WORKSPACE_DIR", tmp_path / "workspace")
    monkeypatch.setattr(main, "state", main._State())
    with TestClient(main.app) as c:
        yield c
    main.state.model = None


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


def test_user_token_required(client):
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me", params={"token": "wrong"}).status_code == 401
    r = client.get("/api/me", headers=USER)
    assert r.status_code == 200 and r.json()["requires_auth"] is True
    assert client.get("/api/me", params={"token": "user123"}).status_code == 200


def test_admin_token_required(client):
    assert client.get("/api/admin/skills").status_code == 401
    assert client.get("/api/admin/skills", headers=USER).status_code == 401
    assert client.get("/api/admin/skills", headers=ADMIN).status_code == 200


def test_static_pages_served(client):
    assert "Assistant" in client.get("/").text
    assert "管理后台" in client.get("/admin").text
    assert client.get("/static/index.html").status_code == 200


def test_chat_without_api_key_returns_503(client):
    r = client.post("/api/chat", json={"message": "hi"}, headers=USER)
    assert r.status_code == 503


# ---------------------------------------------------------------------------
# SSE 协议
# ---------------------------------------------------------------------------


def test_chat_streams_text_deltas(client):
    # 两个累积快照："你好" -> "你好！"，端上应只收到差分
    main.state.model = FakeModel([[[T("你好")], [T("你好！")]]])
    r = client.post("/api/chat", json={"message": "hi", "history": []}, headers=USER)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert [e["type"] for e in events] == ["delta", "delta", "done"]
    assert [e["text"] for e in events[:2]] == ["你好", "！"]
    assert events[-1]["text"] == "你好！"


def test_chat_tool_call_emits_reset_and_status(client):
    tool_call = ToolUseBlock(type="tool_use", id="call_1", name="view_text_file", input={"file_path": "/no/such/file.txt"})
    turn1 = [[T("让我看看")], [T("让我看看"), tool_call]]
    turn2 = [[T("最终答案")]]
    main.state.model = FakeModel([turn1, turn2])
    r = client.post("/api/chat", json={"message": "hi"}, headers=USER)
    events = parse_sse(r.text)
    assert events == [
        {"type": "delta", "text": "让我看看"},
        {"type": "reset"},
        {"type": "status", "text": "正在调用工具: view_text_file"},
        {"type": "delta", "text": "最终答案"},
        {"type": "done", "text": "最终答案"},
    ]


def test_chat_history_is_replayed_to_agent(client):
    seen = {}

    class RecordingModel(FakeModel):
        async def __call__(self, prompt, tools=None, tool_choice=None):
            seen["prompt"] = prompt
            return await super().__call__(prompt, tools, tool_choice)

    main.state.model = RecordingModel([[[T("ok")]]])
    history = [
        {"role": "user", "content": "上一轮问题"},
        {"role": "assistant", "content": "上一轮回答"},
    ]
    client.post("/api/chat", json={"message": "新问题", "history": history}, headers=USER)
    assert "上一轮问题" in json.dumps(seen["prompt"], ensure_ascii=False)
    assert "上一轮回答" in json.dumps(seen["prompt"], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 技能上传与热加载
# ---------------------------------------------------------------------------


def test_reload_tolerates_broken_skill(client):
    skills = main.SKILLS_DIR
    (skills / "demo").mkdir()
    (skills / "demo" / "SKILL.md").write_text(GOOD_SKILL)
    (skills / "bad").mkdir()
    (skills / "bad" / "SKILL.md").write_text(BAD_SKILL)
    (skills / "no-md").mkdir()

    loaded, errors = main.reload_toolkit()
    assert [s.name for s in loaded] == ["demo-skill"]
    assert len(errors) == 2
    assert any("bad" in e for e in errors)
    assert any("no-md" in e for e in errors)
    assert main.state.toolkit.get_agent_skill_prompt() is not None


def test_shell_switch_controls_toolkit_tools(client):
    client.put("/api/admin/config", json={"sys_prompt": "x", "enable_shell": True}, headers=ADMIN)
    names = [t["function"]["name"] for t in main.state.toolkit.get_json_schemas()]
    assert "execute_shell_command" in names
    client.put("/api/admin/config", json={"sys_prompt": "x", "enable_shell": False}, headers=ADMIN)
    names = [t["function"]["name"] for t in main.state.toolkit.get_json_schemas()]
    assert "execute_shell_command" not in names
    assert "execute_python_code" in names
    assert main.CONFIG_PATH.is_file()


def test_upload_single_skill_md(client):
    r = client.post(
        "/api/admin/skills",
        files={"file": ("SKILL.md", GOOD_SKILL.encode(), "text/markdown")},
        headers=ADMIN,
    )
    assert r.status_code == 200, r.text
    assert r.json()["installed"] == "demo-skill"
    assert (main.SKILLS_DIR / "demo-skill" / "SKILL.md").is_file()
    assert [s["name"] for s in r.json()["skills"]] == ["demo-skill"]


def test_upload_zip_and_overwrite_same_skill(client):
    data = make_zip({"my-skill/SKILL.md": GOOD_SKILL, "my-skill/scripts/run.py": "print(1)\n", "__MACOSX/junk": "x"})
    r = client.post("/api/admin/skills", files={"file": ("pkg.zip", data, "application/zip")}, headers=ADMIN)
    assert r.status_code == 200, r.text
    target = main.SKILLS_DIR / "demo-skill"
    assert (target / "SKILL.md").is_file()
    assert (target / "scripts" / "run.py").is_file()
    assert not (target / "__MACOSX").exists()

    # 同名再传一个更精简的包：覆盖后旧 scripts 目录被清除
    data2 = make_zip({"SKILL.md": GOOD_SKILL.replace("A demo skill", "v2 skill")})
    r = client.post("/api/admin/skills", files={"file": ("pkg.zip", data2, "application/zip")}, headers=ADMIN)
    assert r.status_code == 200
    assert not (target / "scripts").exists()
    assert r.json()["skills"][0]["description"] == "v2 skill for tests."


def test_upload_zip_rejects_path_traversal(client):
    data = make_zip({"SKILL.md": GOOD_SKILL, "../../evil.txt": "pwn"})
    r = client.post("/api/admin/skills", files={"file": ("pkg.zip", data, "application/zip")}, headers=ADMIN)
    assert r.status_code == 400
    assert "非法路径" in r.json()["detail"]
    assert not (main.SKILLS_DIR.parent / "evil.txt").exists()


def test_upload_zip_rejects_symlink(client):
    info = zipfile.ZipInfo("SKILL.md")
    info.create_system = 3
    info.external_attr = (0o120777 << 16)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(info, GOOD_SKILL)
    r = client.post("/api/admin/skills", files={"file": ("pkg.zip", buf.getvalue(), "application/zip")}, headers=ADMIN)
    assert r.status_code == 400
    assert "软链接" in r.json()["detail"]


def test_upload_rejects_zip_without_skill_md(client):
    data = make_zip({"README.md": "nothing"})
    r = client.post("/api/admin/skills", files={"file": ("pkg.zip", data, "application/zip")}, headers=ADMIN)
    assert r.status_code == 400


def test_upload_rejects_bad_frontmatter(client):
    r = client.post(
        "/api/admin/skills",
        files={"file": ("SKILL.md", BAD_SKILL.encode(), "text/markdown")},
        headers=ADMIN,
    )
    assert r.status_code == 400
    assert "description" in r.json()["detail"]


def test_upload_rejects_unsupported_type(client):
    r = client.post("/api/admin/skills", files={"file": ("a.txt", b"hello", "text/plain")}, headers=ADMIN)
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# AGENT.yaml 配置源 / 上传开关
# ---------------------------------------------------------------------------

AGENT_YAML = (
    "name: pdf-agent\n"
    "description: PDF 处理助手\n"
    "sys_prompt: 你是 PDF 助手。\n"
    "enable_shell: false\n"
)


def test_config_from_agent_yaml_when_no_config_json(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "missing.json")
    agent = tmp_path / "AGENT.yaml"
    agent.write_text(AGENT_YAML, encoding="utf-8")
    monkeypatch.setattr(main, "AGENT_FILE", agent)

    cfg = main.load_config()
    assert cfg.name == "pdf-agent"
    assert cfg.sys_prompt == "你是 PDF 助手。"
    assert cfg.enable_shell is False


def test_agent_yaml_missing_fields_fall_back_to_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "missing.json")
    agent = tmp_path / "AGENT.yaml"
    agent.write_text("name: pdf-agent\n", encoding="utf-8")
    monkeypatch.setattr(main, "AGENT_FILE", agent)

    cfg = main.load_config()
    assert cfg.name == "pdf-agent"
    assert cfg.sys_prompt == main.DEFAULT_SYS_PROMPT
    assert cfg.enable_shell is True


def test_agent_yaml_malformed_falls_back_to_default(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "missing.json")
    agent = tmp_path / "AGENT.yaml"
    agent.write_text("name: [unclosed\n", encoding="utf-8")
    monkeypatch.setattr(main, "AGENT_FILE", agent)

    assert main.load_config() == main.AppConfig()


def test_config_json_takes_precedence_over_agent_yaml(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CONFIG_PATH", tmp_path / "config.json")
    agent = tmp_path / "AGENT.yaml"
    agent.write_text(AGENT_YAML, encoding="utf-8")
    monkeypatch.setattr(main, "AGENT_FILE", agent)
    main.save_config(main.AppConfig(name="from-json", sys_prompt="x", enable_shell=True))

    cfg = main.load_config()
    assert cfg.name == "from-json"
    assert cfg.enable_shell is True


def test_me_returns_agent_name_from_config(client):
    main.state.config = main.AppConfig(name="pdf-agent")
    r = client.get("/api/me", headers=USER)
    assert r.json()["agent_name"] == "pdf-agent"


def test_update_config_keeps_agent_name(client):
    main.state.config = main.AppConfig(name="pdf-agent")
    r = client.put("/api/admin/config", json={"sys_prompt": "x", "enable_shell": False}, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert main.state.config.name == "pdf-agent"
    assert main.load_config().name == "pdf-agent"


def test_skill_upload_disabled_returns_403(client, monkeypatch):
    monkeypatch.setattr(main, "ALLOW_SKILL_UPLOAD", False)
    r = client.post(
        "/api/admin/skills",
        files={"file": ("SKILL.md", GOOD_SKILL.encode(), "text/markdown")},
        headers=ADMIN,
    )
    assert r.status_code == 403
    assert "禁用" in r.json()["detail"]
    assert not (main.SKILLS_DIR / "demo-skill").exists()


# ---------------------------------------------------------------------------
# 会话身份与路径安全
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 会话文件接口：上传 / 列表 / 下载
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 会话工具沙箱
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 对话流程接入：会话工作目录与文件注记
# ---------------------------------------------------------------------------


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


def test_index_has_file_ui(client):
    html = client.get("/").text
    assert "/api/files" in html
    assert "ga_sid" in html


def test_bound_python_large_output_completes(tmp_path):
    # 回归：>64KB 输出不得因管道背压在 wait() 上假死到超时
    d = tmp_path / "sess"; d.mkdir()
    t0 = time.monotonic()
    resp = asyncio.run(main.bound_execute_python_code("print('x' * 200000)", timeout=5, work_dir=str(d)))
    elapsed = time.monotonic() - t0
    text = resp.content[0]["text"]
    assert "<returncode>0</returncode>" in text
    assert "x" * 100 in text
    assert elapsed < 4


def test_bound_shell_timeout_kills_grandchildren(tmp_path):
    # 回归：超时必须杀掉整个进程组，孙进程持有管道不得让工具挂起超过 timeout
    d = tmp_path / "sess"; d.mkdir()
    t0 = time.monotonic()
    resp = asyncio.run(main.bound_execute_shell_command("sleep 6; echo done", timeout=2, work_dir=str(d)))
    elapsed = time.monotonic() - t0
    assert "TimeoutError" in resp.content[0]["text"]
    assert elapsed < 5


def test_upload_reads_in_bounded_chunks(client, monkeypatch):
    # 回归：上传必须分块读取并提前熔断，不得无界 read() 全量入内存
    from starlette.datastructures import UploadFile
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 8)
    calls = []
    orig = UploadFile.read
    async def spy(self, size=-1):
        calls.append(size)
        return await orig(self, size)
    monkeypatch.setattr(UploadFile, "read", spy)
    r = client.post("/api/files", files={"file": ("a.txt", b"0123456789", "text/plain")},
                    data={"session_id": "sess-a"}, headers=USER)
    assert r.status_code == 413
    assert calls and all(s > 0 for s in calls)


def test_index_sid_fallback_for_non_secure_context(client):
    # 回归：HTTP 局域网部署无 crypto.randomUUID，须有 getRandomValues 兜底
    html = client.get("/").text
    assert "getRandomValues" in html


def test_index_sanitizes_markdown_output(client):
    # 回归：Agent 回复（可能含上传文件诱导的恶意 HTML）渲染前须消毒
    html = client.get("/").text
    assert "DOMPurify" in html
