"""SingleAgentscope：AgentScope ReActAgent + FastAPI + 单页 HTML 的极简 Skill Agent 服务。

一个 Python 进程同时托管：
- 后端：原生 SKILL.md 热加载、按会话隔离的 ReActAgent、SSE 流式接口、双层鉴权
- 前端：static/index.html（用户对话页）、static/admin.html（管理后台）

启动：uvicorn main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import zipfile
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any, Literal

import frontmatter
import yaml
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from urllib.parse import quote

from agentscope.agent import ReActAgent
from agentscope.formatter import OpenAIChatFormatter
from agentscope.memory import InMemoryMemory
from agentscope.message import Msg, TextBlock
from agentscope.model import OpenAIChatModel
from agentscope.tool import (
    Toolkit,
    ToolResponse,
    execute_python_code,
    execute_shell_command,
    view_text_file,
    write_text_file,
)

# ---------------------------------------------------------------------------
# 路径与配置
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
SKILLS_DIR = BASE_DIR / "skills"
STATIC_DIR = BASE_DIR / "static"
WORKSPACE_DIR = BASE_DIR / "workspace"
# 随镜像分发的智能体定义；config.json（后台修改结果）优先级更高
AGENT_FILE = BASE_DIR / "AGENT.yaml"
# 容器内以非 root 运行时代码目录不可写，可通过环境变量指向挂载卷
CONFIG_PATH = Path(os.getenv("CONFIG_PATH", str(BASE_DIR / "config.json")))

load_dotenv(BASE_DIR / ".env")

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat").strip()
USER_TOKEN = os.getenv("USER_TOKEN", "").strip()
ADMIN_TOKEN = os.getenv("ADMIN_PASSWORD", "").strip() or secrets.token_urlsafe(16)
MAX_ITERS = int(os.getenv("MAX_ITERS", "10"))
# 生产镜像中技能随镜像分发，可关闭后台上传
ALLOW_SKILL_UPLOAD = os.getenv("ALLOW_SKILL_UPLOAD", "true").strip().lower() in {"1", "true", "yes"}

DEFAULT_AGENT_NAME = "Assistant"

MAX_HISTORY = 40  # 回传给 Agent 的最大历史消息条数
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
SKIP_NAMES = {".DS_Store", "__MACOSX", ".git", "__pycache__"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("singleagentscope")

DEFAULT_SYS_PROMPT = (
    "你是一个专注于单一任务的助手。请根据用户的问题和已注册的技能（Agent Skills）给出准确、"
    "简洁的回答。需要使用技能时，先阅读对应的 SKILL.md 再按其说明操作。"
)


# ---------------------------------------------------------------------------
# 会话身份与路径安全
# ---------------------------------------------------------------------------
SID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _safe_join(base: Path, user_path: str) -> Path:
    """把 user_path 解析到 base 目录内；越界（.. 穿越或外部绝对路径）抛 ValueError。"""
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


class AppConfig(BaseModel):
    """可由管理后台在线修改的全局配置，持久化到 config.json。"""

    name: str = DEFAULT_AGENT_NAME
    sys_prompt: str = DEFAULT_SYS_PROMPT
    enable_shell: bool = True


class SkillInfo(BaseModel):
    name: str
    description: str
    dir: str


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


WORKSPACE_GUIDE = (
    "\n\n[工作目录] 你的文件工作目录是当前会话专属目录，所有相对路径都相对于它；读写文件请用相对路径。"
    "你生成的文件产物会保存在该目录，用户可下载。生成文件后请在回复中提供下载链接："
    "[文件名](/api/files/{{name}}?session_id={sid})"
)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    history: list[ChatMessage] = Field(default_factory=list)
    session_id: str = Field(default="default", pattern=r"^[A-Za-z0-9_-]{4,64}$")
    files: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 运行时状态
# ---------------------------------------------------------------------------


class _State:
    def __init__(self) -> None:
        self.toolkit: Toolkit = Toolkit()
        self.skills: list[SkillInfo] = []
        self.errors: list[str] = []
        self.config: AppConfig = AppConfig()
        self.model: OpenAIChatModel | None = None
        self.formatter = OpenAIChatFormatter()


state = _State()


def load_config() -> AppConfig:
    """配置优先级：config.json（后台修改结果）> AGENT.yaml（随镜像分发）> 默认值。"""
    if CONFIG_PATH.is_file():
        try:
            return AppConfig.model_validate_json(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            logger.warning("config.json 解析失败，尝试 AGENT.yaml: %s", e)
    if AGENT_FILE.is_file():
        try:
            data = yaml.safe_load(AGENT_FILE.read_text(encoding="utf-8")) or {}
            return AppConfig.model_validate({k: data[k] for k in AppConfig.model_fields if k in data})
        except Exception as e:  # noqa: BLE001
            logger.warning("AGENT.yaml 解析失败，使用默认配置: %s", e)
    return AppConfig()


def save_config(cfg: AppConfig) -> None:
    CONFIG_PATH.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Toolkit 热加载
# ---------------------------------------------------------------------------


def build_toolkit(cfg: AppConfig) -> tuple[Toolkit, list[SkillInfo], list[str]]:
    """新建 Toolkit：注册基础工具 + 扫描 skills/ 下所有 SKILL.md。

    单个技能格式错误只记入 errors，不影响其他技能加载。
    """
    toolkit = Toolkit()
    toolkit.register_tool_function(view_text_file)
    toolkit.register_tool_function(write_text_file)
    toolkit.register_tool_function(execute_python_code)
    if cfg.enable_shell:
        toolkit.register_tool_function(execute_shell_command)

    skills: list[SkillInfo] = []
    errors: list[str] = []
    for child in sorted(SKILLS_DIR.iterdir()) if SKILLS_DIR.is_dir() else []:
        if not child.is_dir():
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"{child.name}: 缺少 SKILL.md，已跳过")
            continue
        try:
            toolkit.register_agent_skill(str(skill_md.parent))
            post = frontmatter.load(skill_md)
            skills.append(
                SkillInfo(
                    name=str(post.get("name")),
                    description=str(post.get("description")),
                    dir=str(skill_md.parent),
                ),
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{child.name}: {e}")

    if errors:
        logger.warning("技能加载问题: %s", errors)
    logger.info(
        "Toolkit 已加载: %d 个工具, %d 个技能 (%s)",
        len(toolkit.tools),
        len(skills),
        ", ".join(s.name for s in skills) or "无",
    )
    return toolkit, skills, errors


def reload_toolkit() -> tuple[list[SkillInfo], list[str]]:
    """重新扫描 skills/ 并原子替换全局 Toolkit 引用。"""
    state.config = load_config()
    toolkit, skills, errors = build_toolkit(state.config)
    state.toolkit = toolkit
    state.skills = skills
    state.errors = errors
    return skills, errors


# ---------------------------------------------------------------------------
# 会话工具沙箱：把文件/执行工具绑定到会话目录，硬隔离
# ---------------------------------------------------------------------------


def _err_response(text: str) -> ToolResponse:
    return ToolResponse(content=[TextBlock(type="text", text=text)])


async def _capture(proc: asyncio.subprocess.Process, timeout: float) -> ToolResponse:
    """等待子进程结束并捕获输出，超时则终止整个进程组。

    直接对 communicate() 计时（边读边等），避免先 wait() 时大输出触发管道背压假死；
    子进程以 start_new_session 启动，超时杀进程组以防孙进程持有管道继续挂起。
    """
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        out, err, rc = stdout.decode("utf-8"), stderr.decode("utf-8"), proc.returncode
    except asyncio.TimeoutError:
        rc = -1
        out, err = "", ""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(os.getpgid(proc.pid), sig)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
                out, err = stdout.decode("utf-8"), stderr.decode("utf-8")
                break
            except asyncio.TimeoutError:
                continue
            except ProcessLookupError:
                break
        err += f"\nTimeoutError: The execution exceeded the timeout of {timeout} seconds."
    return _err_response(
        f"<returncode>{rc}</returncode><stdout>{out}</stdout><stderr>{err}</stderr>",
    )


async def bound_view_text_file(
    file_path: str, ranges: list[int] | None = None, *, work_dir: str,
) -> ToolResponse:
    """View the file content in the specified range with line numbers. If `ranges` is not provided, the entire file will be returned.

    Args:
        file_path (`str`): The target file path, relative to the session working directory.
        ranges: The range of lines to be viewed (e.g. [1, 100]), inclusive. If not provided, the entire file will be returned.
    """
    try:
        p = _safe_join(Path(work_dir), file_path)
    except ValueError as e:
        return _err_response(str(e))
    return await view_text_file(str(p), ranges)


async def bound_write_text_file(
    file_path: str, content: str, ranges: list[int] | None = None, *, work_dir: str,
) -> ToolResponse:
    """Create/Replace/Overwrite content in a text file. When `ranges` is provided, the content will be replaced in the specified range. Otherwise, the entire file (if exists) will be overwritten.

    Args:
        file_path (`str`): The target file path, relative to the session working directory.
        content (`str`): The content to be written.
        ranges (`list[int] | None`): The range of lines to be replaced. If `None`, the entire file will be overwritten.
    """
    try:
        p = _safe_join(Path(work_dir), file_path)
    except ValueError as e:
        return _err_response(str(e))
    return await write_text_file(str(p), content, ranges)


async def bound_execute_python_code(
    code: str, timeout: float = 300, *, work_dir: str,
) -> ToolResponse:
    """Execute the given python code and capture the return code, standard output and error. Note you must `print` the output to get the result. The code runs with the session working directory as its current directory.

    Args:
        code (`str`): The Python code to be executed.
        timeout (`float`, defaults to `300`): The maximum time (in seconds) allowed for the code to run.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_file = os.path.join(temp_dir, f"tmp_{secrets.token_hex(8)}.py")
        with open(temp_file, "w", encoding="utf-8") as f:
            f.write(code)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", temp_file,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=env, cwd=work_dir, start_new_session=True,
        )
        return await _capture(proc, timeout)


async def bound_execute_shell_command(
    command: str, timeout: int = 300, *, work_dir: str,
) -> ToolResponse:
    """Execute given command and return the return code, standard output and error. The command runs with the session working directory as its current directory.

    Args:
        command (`str`): The shell command to execute.
        timeout (`float`, defaults to `300`): The maximum time (in seconds) allowed for the command to run.
    """
    proc = await asyncio.create_subprocess_shell(
        command,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        bufsize=0, cwd=work_dir, start_new_session=True,
    )
    return await _capture(proc, timeout)


def build_session_toolkit(base: Toolkit, session_dir: Path, enable_shell: bool) -> Toolkit:
    """按会话构造 Toolkit：复用全局技能元数据（免重扫），重绑 4 个文件/执行工具到会话目录。"""
    tk = Toolkit()
    tk.skills = dict(base.skills)
    wd = str(session_dir)
    # func_name 保留原生工具名，确保技能/提示词与 Agent 看到的名称不变
    tk.register_tool_function(partial(bound_view_text_file, work_dir=wd), func_name="view_text_file")
    tk.register_tool_function(partial(bound_write_text_file, work_dir=wd), func_name="write_text_file")
    tk.register_tool_function(partial(bound_execute_python_code, work_dir=wd), func_name="execute_python_code")
    if enable_shell:
        tk.register_tool_function(partial(bound_execute_shell_command, work_dir=wd), func_name="execute_shell_command")
    return tk


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


def verify_user(
    token: str | None = Query(default=None),
    x_user_token: str | None = Header(default=None, alias="X-User-Token"),
) -> None:
    """普通用户层：USER_TOKEN 未配置则开放。"""
    if not USER_TOKEN:
        return
    if token != USER_TOKEN and x_user_token != USER_TOKEN:
        raise HTTPException(status_code=401, detail="访问码无效，请重新输入")


def verify_admin(x_admin_token: str | None = Header(default=None, alias="X-Admin-Token")) -> None:
    """管理员层：/admin 与 /api/admin/* 强制校验。"""
    if x_admin_token != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="管理员密码错误")


# ---------------------------------------------------------------------------
# 应用
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    SKILLS_DIR.mkdir(exist_ok=True)
    WORKSPACE_DIR.mkdir(exist_ok=True)
    state.config = load_config()
    reload_toolkit()
    if LLM_API_KEY:
        client_kwargs = {"base_url": LLM_BASE_URL} if LLM_BASE_URL else None
        state.model = OpenAIChatModel(
            model_name=LLM_MODEL,
            api_key=LLM_API_KEY,
            stream=True,
            client_kwargs=client_kwargs,
        )
        logger.info("模型已就绪: %s @ %s", LLM_MODEL, LLM_BASE_URL or "openai 默认地址")
    else:
        logger.warning("未配置 LLM_API_KEY，/api/chat 将返回 503，后台管理功能不受影响")
    if not os.getenv("ADMIN_PASSWORD", "").strip():
        logger.info("未配置 ADMIN_PASSWORD，本次管理员密码（X-Admin-Token）: %s", ADMIN_TOKEN)
    if not USER_TOKEN:
        logger.info("未配置 USER_TOKEN，用户页面对所有人开放")
    yield


app = FastAPI(title="SingleAgentscope", lifespan=lifespan)


def sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _text_of(msg: Msg) -> str:
    text = msg.get_text_content()
    return text or ""


async def stream_chat(req: ChatRequest) -> Any:
    """现场构造轻量 ReActAgent，消费其 msg_queue 转为 SSE 事件。

    事件：status（工具调用提示）/ delta（正文增量）/ reset（本轮文字属中间推理，前端清空）
          / done / error。Thought 与工具入参仅记服务端日志。
    """
    agent_name = state.config.name
    session_dir = _session_dir(req.session_id)
    toolkit = build_session_toolkit(state.toolkit, session_dir, state.config.enable_shell)
    sys_prompt = state.config.sys_prompt + WORKSPACE_GUIDE.format(sid=req.session_id)
    message = req.message
    if req.files:
        message += "\n\n[系统] 本轮用户上传了以下文件（位于你的工作目录，相对路径）：\n"
        message += "\n".join(f"- {n}" for n in req.files)
        message += "\n请使用工具读取并解析这些文件来回答。"
    agent = ReActAgent(
        name=agent_name,
        sys_prompt=sys_prompt,
        model=state.model,
        formatter=state.formatter,
        toolkit=toolkit,
        memory=InMemoryMemory(),
        max_iters=MAX_ITERS,
        enable_rewrite_query=False,
    )
    agent.set_console_output_enabled(False)
    agent.set_msg_queue_enabled(True)

    for m in req.history[-MAX_HISTORY:]:
        role = "user" if m.role == "user" else "assistant"
        await agent.memory.add(Msg("user" if role == "user" else agent_name, m.content, role))

    task = asyncio.create_task(agent.reply(Msg("user", message, "user")))
    queue_get: asyncio.Task | None = None
    cur_msg_id: str | None = None  # 当前正在流式输出的那条消息
    cur_prefix = ""  # 该消息已推送给端上的文本前缀（消息内容为累积文本，需差分）
    try:
        while True:
            queue_get = asyncio.ensure_future(agent.msg_queue.get())
            done, _ = await asyncio.wait({queue_get, task}, return_when=asyncio.FIRST_COMPLETED)

            if queue_get in done:
                msg, last, _ = queue_get.result()
                queue_get = None

                if msg.id != cur_msg_id:
                    cur_msg_id, cur_prefix = msg.id, ""

                if msg.role == "assistant" and msg.name == agent_name:
                    if msg.has_content_blocks("tool_use"):
                        # 这一轮是工具调用：之前流出的文字属于中间推理，让前端丢弃
                        if last:
                            if cur_prefix:
                                yield sse({"type": "reset"})
                                cur_prefix = ""
                            calls = msg.get_content_blocks("tool_use")
                            for c in calls:
                                logger.info("[Thought/Action] %s %s", c.get("name"), c.get("input"))
                            yield sse(
                                {
                                    "type": "status",
                                    "text": "正在调用工具: "
                                    + ", ".join(str(c.get("name")) for c in calls),
                                },
                            )
                        continue
                    text = _text_of(msg)
                    if text.startswith(cur_prefix):
                        if len(text) > len(cur_prefix):
                            delta = text[len(cur_prefix):]
                            cur_prefix = text
                            yield sse({"type": "delta", "text": delta})
                    elif text:  # 内容与已发送前缀不一致（极少见），整体重发
                        yield sse({"type": "reset"})
                        cur_prefix = text
                        yield sse({"type": "delta", "text": text})

            if task.done():
                if queue_get is not None:
                    queue_get.cancel()
                break

        reply = task.result()
        yield sse({"type": "done", "text": _text_of(reply)})
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("对话处理失败")
        yield sse({"type": "error", "text": str(e)})
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


@app.post("/api/chat")
async def chat(req: ChatRequest, _: None = Depends(verify_user)):
    if state.model is None:
        raise HTTPException(status_code=503, detail="服务端未配置 LLM_API_KEY")
    return StreamingResponse(
        stream_chat(req),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# 用户文件接口（会话级隔离）
# ---------------------------------------------------------------------------


def _file_url(name: str, sid: str) -> str:
    return f"/api/files/{quote(name)}?session_id={sid}"


@app.post("/api/files")
async def upload_file(
    file: UploadFile = File(...),
    session_id: str = Form(...),
    _: None = Depends(verify_user),
):
    sid = _require_sid(session_id)
    name = Path(file.filename or "").name
    if not name:
        raise HTTPException(status_code=400, detail="非法的文件名")
    chunks, size = [], 0
    while chunk := await file.read(1024 * 1024):
        size += len(chunk)
        if size > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="文件超过大小限制")
        chunks.append(chunk)
    raw = b"".join(chunks)
    d = _session_dir(sid)
    try:
        dest = _safe_join(d, name)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法路径") from None
    dest.write_bytes(raw)
    logger.info("会话 %s 上传文件: %s (%d bytes)", sid, name, len(raw))
    return {"name": name, "size": len(raw), "url": _file_url(name, sid)}


@app.get("/api/files")
async def list_files(session_id: str = Query(...), _: None = Depends(verify_user)):
    sid = _require_sid(session_id)
    d = _session_dir(sid)
    out = []
    for p in sorted(d.iterdir()):
        if p.is_file():
            st = p.stat()
            out.append(
                {"name": p.name, "size": st.st_size, "mtime": st.st_mtime, "url": _file_url(p.name, sid)},
            )
    return out


@app.get("/api/files/{name}")
async def download_file(name: str, session_id: str = Query(...), _: None = Depends(verify_user)):
    sid = _require_sid(session_id)
    d = _session_dir(sid)
    try:
        p = _safe_join(d, name)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法路径") from None
    if not p.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(p, filename=name, media_type="application/octet-stream")


# ---------------------------------------------------------------------------
# 管理接口
# ---------------------------------------------------------------------------


def _skills_payload() -> dict[str, Any]:
    return {"skills": [s.model_dump() for s in state.skills], "errors": state.errors}


@app.get("/api/me")
async def me(_: None = Depends(verify_user)):
    """前端启动时用它校验本地保存的访问码。"""
    return {"ok": True, "requires_auth": bool(USER_TOKEN), "agent_name": state.config.name}


@app.get("/api/admin/skills")
async def list_skills(_: None = Depends(verify_admin)):
    return _skills_payload()


@app.get("/api/admin/config")
async def get_config(_: None = Depends(verify_admin)):
    return state.config.model_dump()


class ConfigUpdate(BaseModel):
    sys_prompt: str
    enable_shell: bool


@app.put("/api/admin/config")
async def update_config(body: ConfigUpdate, _: None = Depends(verify_admin)):
    cfg = AppConfig(name=state.config.name, sys_prompt=body.sys_prompt.strip() or DEFAULT_SYS_PROMPT, enable_shell=body.enable_shell)
    save_config(cfg)
    skills, errors = reload_toolkit()
    return {**cfg.model_dump(), "skills": [s.model_dump() for s in skills], "errors": errors}


def _slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_\-]+", "-", name).strip("-").lower()
    return slug or "skill"


def _require_frontmatter(text: str) -> tuple[str, str]:
    try:
        post = frontmatter.loads(text)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"SKILL.md front matter 解析失败: {e}") from None
    name, desc = post.get("name"), post.get("description")
    if not name or not desc:
        raise HTTPException(status_code=400, detail="SKILL.md 必须包含 YAML front matter 的 name 与 description 字段")
    return str(name), str(desc)


def install_single_skill_md(raw: bytes) -> str:
    name, _ = _require_frontmatter(raw.decode("utf-8"))
    target = SKILLS_DIR / _slug(name)
    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_bytes(raw)
    return name


def install_zip(raw: bytes) -> str:
    """安全解压技能压缩包：拦截路径穿越 / 软链接 / 超限文件，同名技能覆盖。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="不是有效的 zip 压缩包") from None

    with zf:
        names = [
            n
            for n in zf.namelist()
            if not n.endswith("/") and Path(n).name not in SKIP_NAMES and not n.startswith("__MACOSX")
        ]
        skill_md = next((n for n in names if n == "SKILL.md"), None) or next(
            (n for n in names if n.count("/") == 1 and n.endswith("/SKILL.md")),
            None,
        )
        if skill_md is None:
            raise HTTPException(status_code=400, detail="压缩包根目录（或一级子目录）下必须包含 SKILL.md")
        prefix = "" if skill_md == "SKILL.md" else skill_md.rsplit("/", 1)[0] + "/"

        try:
            name, _ = _require_frontmatter(zf.read(skill_md).decode("utf-8"))
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="SKILL.md 必须是 UTF-8 编码") from None

        target = (SKILLS_DIR / _slug(name)).resolve()
        if not str(target).startswith(str(SKILLS_DIR.resolve()) + os.sep):
            raise HTTPException(status_code=400, detail="非法的技能名称")

        # 先整体校验所有成员，再落盘
        plan: list[tuple[zipfile.ZipInfo, Path]] = []
        total = 0
        for info in zf.infolist():
            if info.is_dir() or not info.filename.startswith(prefix):
                continue
            rel = info.filename[len(prefix):]
            if not rel or Path(rel).name in SKIP_NAMES:
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise HTTPException(status_code=400, detail=f"压缩包含软链接，已拒绝: {rel}")
            dest = (target / rel).resolve()
            if target not in dest.parents:
                raise HTTPException(status_code=400, detail=f"检测到非法路径，已拒绝: {rel}")
            total += info.file_size
            if total > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=400, detail="压缩包解压后超过大小限制")
            plan.append((info, dest))

        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        for info, dest in plan:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(info))
        return name


@app.post("/api/admin/skills")
async def upload_skill(file: UploadFile = File(...), _: None = Depends(verify_admin)):
    if not ALLOW_SKILL_UPLOAD:
        raise HTTPException(status_code=403, detail="技能上传已禁用，技能随镜像分发")
    raw = await file.read()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过大小限制")
    filename = (file.filename or "").lower()

    if filename.endswith(".zip") or filename.endswith(".skill"):
        name = install_zip(raw)
    elif filename == "skill.md" or filename.endswith(".md"):
        name = install_single_skill_md(raw)
    else:
        raise HTTPException(status_code=400, detail="仅支持 .zip 压缩包或 SKILL.md 文件")

    logger.info("管理员安装技能: %s", name)
    skills, errors = reload_toolkit()
    return {"installed": name, "skills": [s.model_dump() for s in skills], "errors": errors}


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# ---------------------------------------------------------------------------
# 静态页面
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/admin", include_in_schema=False)
async def admin():
    return FileResponse(STATIC_DIR / "admin.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=True)
