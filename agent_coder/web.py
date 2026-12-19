from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

from agent_coder.agent.loop import AgentLoop, LoopEvents, summarize_result
from agent_coder.agent.session import Session
from agent_coder.codex.changes import inspect_git
from agent_coder.codex.local_rpc import RpcError, call
from agent_coder.config import WEB_HOST, WEB_PORT, config
from agent_coder.llm.client import LLMClient
from agent_coder.llm.router import router
from agent_coder.llm.types import ToolCall
from agent_coder.log_safety import mask_secrets
from agent_coder.model_catalog import catalog
from agent_coder.models import (
    default_reasoning_for,
    default_verbosity_for,
    effective_service_tier,
    reasoning_levels_for,
    service_tiers_for,
    verbosity_levels_for,
)
from agent_coder.scaffold import OPTIONS, ProjectProfile, scaffold_project
from agent_coder.standard.paths import bots_dir
from agent_coder.telegram.handlers.shared import _list_projects
from agent_coder.tools import build_registry
from agent_coder.tools.registry import ToolStatus
from agent_coder.ui.tool_activity import tool_detail, tool_phase
from agent_coder.web_auth import (
    csrf_token,
    issue_session,
    verify_access_key,
    verify_csrf,
    verify_session,
    verify_telegram_login,
)
from agent_coder.workspace_lock import acquire

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).with_name("web")
MAX_BODY = 64 * 1024
SESSION_COOKIE = "agent_coder_session"
CSRF_HEADER = "X-CSRF-Token"


@dataclass
class PendingApproval:
    request_id: str
    tool_name: str
    arguments: dict[str, Any]
    future: asyncio.Future[bool]
    created_at: float = field(default_factory=time.time)


@dataclass
class WebTask:
    task_id: str
    session_id: str
    status: str = "running"
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=500))
    approvals: dict[str, PendingApproval] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    next_event_id: int = 1

    def emit(self, kind: str, **payload: Any) -> None:
        self.events.append({"id": self.next_event_id, "type": kind, **payload})
        self.next_event_id += 1


class WebState:
    def __init__(self) -> None:
        self.tasks: dict[str, WebTask] = {}
        self.lock = asyncio.Lock()
        self.key_login_attempts: deque[float] = deque()


APP_STATE = web.AppKey("state", WebState)
USER_ID = web.RequestKey("user_id", int)


def _telegram_allowed_ids() -> set[int]:
    raw = os.getenv("WEB_ALLOWED_USER_IDS", "")
    ids: set[int] = set()
    for item in raw.split(","):
        try:
            if item.strip():
                ids.add(int(item.strip()))
        except ValueError:
            logger.warning("Ignoring invalid WEB_ALLOWED_USER_IDS value")
    if config.TELEGRAM_USER_ID:
        ids.add(config.TELEGRAM_USER_ID)
    return {value for value in ids if value > 0}


def _web_secret() -> str:
    return os.getenv("WEB_SESSION_SECRET", "").strip()


def _bot_token() -> str:
    return config.TELEGRAM_TOKEN.strip()


def _projects() -> list[dict[str, str]]:
    projects: list[dict[str, str]] = []
    for path in _list_projects():
        try:
            resolved = path.resolve(strict=True)
            if path.is_symlink() or not resolved.is_dir():
                continue
            projects.append({"name": path.name, "path": str(resolved)})
        except OSError:
            continue
    return projects


def _project_for_path(path_value: str) -> dict[str, str] | None:
    resolved = Path(path_value).resolve(strict=True)
    return next(
        (project for project in _projects() if project["path"] == str(resolved)), None
    )


def _session_json(session: Session) -> dict[str, Any]:
    from agent_coder.llm.providers import executor_for

    model_info = catalog.get(session.model)
    reasoning, verbosity, tier = session.effective_model_settings()
    return {
        "id": session.id,
        "project": session.project,
        "workspace": session.workspace,
        "model": session.model,
        "executor": executor_for(session.model),
        "model_manual": session.model_manual,
        "web_search": session.web_search,
        "reasoning_effort": reasoning,
        "reasoning_override": reasoning if session.reasoning_user_set else "",
        "verbosity": verbosity,
        "verbosity_override": verbosity if session.verbosity_user_set else "",
        "service_tier_override": session.service_tier,
        "service_tier": tier,
        "title": session.title or session.preview(),
        "preview": session.preview(),
        "total_usage": {
            "input_tokens": session.total_usage.input_tokens,
            "cache_read_tokens": session.total_usage.cache_read_tokens,
            "cache_write_tokens": session.total_usage.cache_write_tokens,
            "output_tokens": session.total_usage.output_tokens,
            "cost": session.total_usage.cost,
        },
        "context_tokens": session.last_input_tokens or 0,
        "context_limit": model_info.context if model_info else 0,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
    }


def _session_owned(session_id: str, user_id: int) -> Session | None:
    session = Session.load(session_id)
    if session is None or session.chat_id != user_id:
        return None
    if _project_for_path(session.workspace) is None:
        return None
    return session


def _json_response(data: Any, status: int = 200) -> web.Response:
    return web.json_response(
        data, status=status, dumps=lambda value: json.dumps(value, ensure_ascii=False)
    )


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if request.path in {
        "/",
        "/app.js",
        "/style.css",
        "/manifest.webmanifest",
        "/sw.js",
        "/icons/icon.svg",
        "/icons/icon-192.png",
        "/icons/icon-512.png",
        "/api/auth/telegram",
        "/api/auth/key",
        "/api/health",
        "/api/public-config",
    }:
        return await handler(request)
    secret = _web_secret()
    token = request.cookies.get(SESSION_COOKIE)
    user_id = verify_session(secret, token)
    if user_id is None or user_id not in _telegram_allowed_ids():
        return _json_response({"error": "unauthorized"}, 401)
    request[USER_ID] = user_id
    if request.method not in {"GET", "HEAD", "OPTIONS"} and not verify_csrf(
        secret, token, request.headers.get(CSRF_HEADER)
    ):
        return _json_response({"error": "csrf"}, 403)
    return await handler(request)


async def _body(request: web.Request) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_BODY, actual_size=request.content_length
        )
    try:
        value = await request.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise web.HTTPBadRequest(text="Expected JSON body") from exc
    if not isinstance(value, dict):
        raise web.HTTPBadRequest(text="Expected JSON object")
    return value


async def index(_: web.Request) -> web.FileResponse:
    response = web.FileResponse(WEB_DIR / "index.html")
    # 'unsafe-eval' нужен для telegram-widget.js (он использует eval).
    # Без него виджет входа не загружается (CSP violation в консоли).
    # Компромисс: сайт — личный, доступ по allowlist (TELEGRAM_USER_ID),
    # поэтому риск от 'unsafe-eval' ограничен.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-eval' https://telegram.org; "
        "style-src 'self'; img-src 'self' data:; connect-src 'self'; "
        "frame-src https://oauth.telegram.org; base-uri 'self'; frame-ancestors 'none'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


async def asset(request: web.Request) -> web.FileResponse:
    name = request.match_info["name"]
    if request.path.startswith("/icons/"):
        name = f"icons/{name}"
    if name not in {
        "app.js",
        "style.css",
        "manifest.webmanifest",
        "sw.js",
        "icons/icon.svg",
        "icons/icon-192.png",
        "icons/icon-512.png",
    }:
        raise web.HTTPNotFound()
    return web.FileResponse(WEB_DIR / name)


async def health(_: web.Request) -> web.Response:
    return _json_response({"ok": True})


async def web_config(_: web.Request) -> web.Response:
    username = os.getenv("WEB_TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    return _json_response({"telegram_bot_username": username})


async def key_login(request: web.Request) -> web.Response:
    expected = os.getenv("WEB_ACCESS_KEY_HASH", "").strip()
    user_id = config.TELEGRAM_USER_ID
    if not expected or not _web_secret() or user_id <= 0:
        return _json_response({"error": "Key login unavailable"}, 503)
    attempts = request.app[APP_STATE].key_login_attempts
    now = time.monotonic()
    while attempts and now - attempts[0] >= 60:
        attempts.popleft()
    if len(attempts) >= 10:
        response = _json_response({"error": "Повторите вход через минуту"}, 429)
        response.headers["Retry-After"] = "60"
        return response
    attempts.append(now)
    data = await _body(request)
    key = data.get("key")
    if not isinstance(key, str) or not verify_access_key(key, expected):
        return _json_response({"error": "Неверный ключ доступа"}, 403)
    return _login_response(user_id)


async def telegram_login(request: web.Request) -> web.Response:
    if not _web_secret() or not _bot_token():
        return _json_response({"error": "web auth is not configured"}, 503)
    try:
        data = await _body(request)
    except web.HTTPException as exc:
        return _json_response({"error": exc.text}, exc.status)
    normalized = {str(key): str(value) for key, value in data.items()}
    user_id = verify_telegram_login(normalized, _bot_token())
    if user_id is None or user_id not in _telegram_allowed_ids():
        return _json_response({"error": "telegram login rejected"}, 403)
    return _login_response(user_id)


def _login_response(user_id: int) -> web.Response:
    token = issue_session(_web_secret(), user_id)
    response = _json_response({"ok": True, "csrf": csrf_token(_web_secret(), token)})
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=True,
        samesite="Lax",
        max_age=7 * 86400,
        path="/",
    )
    return response


async def logout(request: web.Request) -> web.Response:
    response = _json_response({"ok": True})
    response.del_cookie(SESSION_COOKIE, path="/")
    return response


async def me(request: web.Request) -> web.Response:
    return _json_response(
        {
            "user_id": request[USER_ID],
            "csrf": csrf_token(_web_secret(), request.cookies[SESSION_COOKIE]),
        }
    )


async def list_models(_: web.Request) -> web.Response:
    from agent_coder.llm.providers import executor_for, provider_models

    return _json_response(
        [
            {
                "id": model.id,
                "executor": executor_for(model.id),
                "name": model.name,
                "reasoning_levels": reasoning_levels_for(
                    model.id, model.reasoning_effort
                ),
                "reasoning_default": default_reasoning_for(model.id),
                "verbosity_default": default_verbosity_for(model.id),
                "verbosity_levels": verbosity_levels_for(model.id, model.verbosity),
                "service_tiers": service_tiers_for(model.id),
                "service_tier_default": effective_service_tier(
                    model.id, configured_tier=config.SERVICE_TIER
                ),
                "web_search": model.web_search_builtin,
            }
            for model in [*catalog.all(), *provider_models()]
        ]
    )


async def project_options(_: web.Request) -> web.Response:
    return _json_response(OPTIONS)


async def create_project(request: web.Request) -> web.Response:
    payload = await _body(request)
    root = bots_dir()
    if root.resolve() not in {p.resolve() for p in config.TELEGRAM_PROJECTS_DIRS}:
        return _json_response({"error": "Project root is not allowed"}, 403)
    name = payload.get("name")
    options = payload.get("profile", {})
    if (
        not isinstance(name, str)
        or not isinstance(options, dict)
        or options.keys() - OPTIONS.keys()
    ):
        return _json_response({"error": "Invalid project or profile"}, 400)
    try:
        report = await asyncio.to_thread(
            scaffold_project, name, profile=ProjectProfile(**options), workspace=root
        )
    except (ValueError, OSError) as exc:
        return _json_response({"error": str(exc)}, 400)
    return _json_response(report, 409 if "error" in report else 201)


async def list_projects(_: web.Request) -> web.Response:
    return _json_response(_projects())


async def _cx_call(request, op, **params):
    if request[USER_ID] != config.TELEGRAM_USER_ID:
        raise RpcError("Codex доступен только владельцу", 403)
    return await call(
        config.SESSIONS_DIR.resolve() / "codex" / "rpc" / "web.sock",
        {
            "op": op,
            "cookie": request.cookies.get(SESSION_COOKIE),
            "csrf": request.headers.get(CSRF_HEADER),
            **params,
        },
    )


async def _cx_response(request, op, *, status=200, **params):
    try:
        return _json_response(await _cx_call(request, op, **params), status)
    except RpcError as exc:
        return _json_response({"error": str(exc)}, exc.status)


async def cx_models(request: web.Request) -> web.Response:
    return await _cx_response(request, "models")


async def cx_settings(request: web.Request) -> web.Response:
    body = await _body(request)
    return await _cx_response(
        request,
        "settings",
        session_id=body.get("session_id"),
        profile=body.get("profile"),
        action=body.get("action"),
        model=body.get("model"),
        effort=body.get("effort"),
        expected_revision=body.get("expected_revision"),
        expected_settings=body.get("expected_settings"),
    )


async def cx_access(request: web.Request) -> web.Response:
    body = await _body(request)
    return await _cx_response(
        request,
        "write",
        session_id=body.get("session_id"),
        enabled=body.get("enabled"),
    )


async def project_operation(request: web.Request) -> web.Response:
    body = await _body(request)
    if request.match_info["action"] == "preview":
        return await _cx_response(
            request,
            "preview",
            session_id=body.get("session_id"),
            kind=body.get("kind"),
            args=body.get("args"),
        )
    return await _cx_response(request, "confirm", status=202, token=body.get("token"))


async def cx_cancel(request: web.Request) -> web.Response:
    return await _cx_response(request, "cancel", task_id=request.match_info["task_id"])


async def list_sessions(request: web.Request) -> web.Response:
    sessions = Session.list_all(chat_id=request[USER_ID])
    projects = {item["path"] for item in _projects()}
    items = [
        _session_json(session) for session in sessions if session.workspace in projects
    ]
    if request[USER_ID] == config.TELEGRAM_USER_ID:
        # The existing Agent UI stays usable if the bot is offline.
        with contextlib.suppress(RpcError):
            items.extend(await _cx_call(request, "sessions"))
    items.sort(key=lambda item: item.get("created_at", 0), reverse=True)
    return _json_response(items)


async def rename_session(request: web.Request) -> web.Response:
    session = _session_owned(request.match_info["session_id"], request[USER_ID])
    if session is None:
        return _json_response({"error": "session not found"}, 404)
    try:
        payload = await _body(request)
    except web.HTTPException as exc:
        return _json_response({"error": exc.text}, exc.status)
    title = str(payload.get("name", "")).strip()
    if not title or len(title) > 80:
        return _json_response({"error": "name must be 1..80 characters"}, 400)
    session.rename(title)
    session.save()
    return _json_response({"id": session.id, "title": session.title})


async def delete_session(request: web.Request) -> web.Response:
    session = _session_owned(request.match_info["session_id"], request[USER_ID])
    if session is None:
        return _json_response({"error": "session not found"}, 404)

    state: WebState = request.app[APP_STATE]
    async with state.lock:
        if any(
            task.session_id == session.id
            and task.status in {"running", "waiting_approval"}
            for task in state.tasks.values()
        ):
            return _json_response({"error": "session has an active task"}, 409)

        owned_sessions = Session.list_all(chat_id=request[USER_ID])
        project_paths = {item["path"] for item in _projects()}
        visible_sessions = [
            item for item in owned_sessions if item.workspace in project_paths
        ]
        if len(visible_sessions) <= 1:
            return _json_response({"error": "cannot delete the last session"}, 409)

        removed = session.delete()
        for task_id, task in list(state.tasks.items()):
            if task.session_id == session.id:
                state.tasks.pop(task_id, None)

    return _json_response({"ok": True, "removed": removed})


async def export_session(request: web.Request) -> web.Response:
    session = _session_owned(request.match_info["session_id"], request[USER_ID])
    if session is None:
        return _json_response({"error": "session not found"}, 404)

    from agent_coder.agent.session import content_to_text

    lines = [f"# {session.title or session.preview() or 'Сессия'}", ""]
    for message in session.messages:
        role = message.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = content_to_text(message.get("content")).strip()
        if not content:
            continue
        label = "Вы" if role == "user" else "agent-coder"
        lines.extend((f"## {label}", "", content, ""))

    return web.Response(
        text="\\n".join(lines),
        content_type="text/markdown",
        charset="utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="agent-coder-{session.id}.md"'
            )
        },
    )


async def create_session(request: web.Request) -> web.Response:
    try:
        payload = await _body(request)
        from agent_coder.llm.providers import EXECUTORS, default_model

        executor = payload.get("executor", "agent")
        if executor not in EXECUTORS:
            return _json_response({"error": "unknown executor"}, 400)
        if executor == "codex":
            return await _cx_response(
                request, "create", status=201, project=payload.get("project")
            )
        project_path = str(payload.get("project", ""))
        project = _project_for_path(project_path)
    except (web.HTTPException, OSError, RuntimeError) as exc:
        if isinstance(exc, web.HTTPException):
            return _json_response({"error": exc.text}, exc.status)
        project = None
    if project is None:
        return _json_response({"error": "unknown project"}, 400)
    provider_model = default_model(executor)
    if executor != "agent" and not provider_model:
        return _json_response({"error": "executor has no configured model"}, 400)
    model = provider_model or router.resolve() or config.DEFAULT_MODEL_ID
    session = Session.new(
        workspace=project["path"],
        model=model,
        model_manual=provider_model is not None,
        project=project["name"],
        chat_id=request[USER_ID],
    )
    session.save()
    return _json_response(_session_json(session), 201)


async def fork_session(request: web.Request) -> web.Response:
    session = Session.fork(
        request.match_info["session_id"],
        chat_id=request[USER_ID],
        workspace_allowed=lambda path: _project_for_path(str(path)) is not None,
    )
    if session is None:
        return _json_response({"error": "session not found"}, 404)
    return _json_response(_session_json(session), 201)


async def session_detail(request: web.Request) -> web.Response:
    sid = request.match_info["session_id"]
    if sid.startswith("cx:"):
        return await _cx_response(request, "detail", session_id=sid)
    session = _session_owned(request.match_info["session_id"], request[USER_ID])
    if session is None:
        return _json_response({"error": "session not found"}, 404)
    messages = []
    for item in session.messages:
        role = item.get("role")
        if role in {"user", "assistant"}:
            content = item.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict)
                )
            messages.append({"role": role, "content": str(content)[:20_000]})
    diff = await _git_diff(session.workspace)
    return _json_response(
        {"session": _session_json(session), "messages": messages[-100:], "diff": diff}
    )


async def _git_diff(workspace: str) -> str:
    try:
        path = Path(workspace).resolve(strict=True)
        lease = await acquire(path)
        try:
            return mask_secrets(await inspect_git(path, lease, diff=True))[:50_000]
        finally:
            lease.release()
    except (OSError, RuntimeError, ValueError):
        return "Git diff недоступен или рабочая копия занята"


async def start_task(request: web.Request) -> web.Response:
    session_id = request.match_info["session_id"]
    if session_id.startswith("cx:"):
        payload = await _body(request)
        return await _cx_response(
            request,
            "task",
            status=202,
            session_id=session_id,
            prompt=payload.get("prompt"),
        )
    session = _session_owned(session_id, request[USER_ID])
    if session is None:
        return _json_response({"error": "session not found"}, 404)
    try:
        payload = await _body(request)
    except web.HTTPException as exc:
        return _json_response({"error": exc.text}, exc.status)
    prompt = str(payload.get("prompt", "")).strip()
    if not prompt or len(prompt) > 12_000:
        return _json_response({"error": "prompt must be 1..12000 characters"}, 400)

    # Сначала валидируем весь payload, не меняя сессию при ошибке.
    selected_model = payload.get("model")
    if selected_model is not None:
        selected_model = str(selected_model).strip()
    model_info = (
        (
            next((item for item in catalog.all() if item.id == selected_model), None)
            if selected_model
            and not selected_model.startswith(("ollama/", "gigachat/"))
            else catalog.get(selected_model)
        )
        if selected_model
        else catalog.get(session.model)
    )
    from agent_coder.llm.providers import executor_for

    if (
        selected_model is not None
        and executor_for(session.model) != "agent"
        and not selected_model
    ):
        return _json_response({"error": "manual model required"}, 400)
    if selected_model and executor_for(selected_model) != executor_for(session.model):
        return _json_response({"error": "model belongs to another executor"}, 400)
    if selected_model and model_info is None:
        return _json_response({"error": "unknown model"}, 400)

    web_search = payload.get("web_search")
    if web_search is not None and not isinstance(web_search, bool):
        return _json_response({"error": "web_search must be boolean"}, 400)

    effort = payload.get("reasoning_effort")
    verbosity = payload.get("verbosity")
    tier = payload.get("service_tier")
    target_model = selected_model or session.model
    if effort is not None:
        allowed_efforts = reasoning_levels_for(
            target_model, bool(model_info and model_info.reasoning_effort)
        )
        if effort != "" and effort not in allowed_efforts:
            return _json_response({"error": "unsupported reasoning level"}, 400)
    allowed_verbosity = verbosity_levels_for(
        target_model, bool(model_info and model_info.verbosity)
    )
    if verbosity is not None and verbosity != "" and verbosity not in allowed_verbosity:
        return _json_response({"error": "unsupported verbosity"}, 400)
    if tier is not None and tier != "" and tier not in service_tiers_for(target_model):
        return _json_response({"error": "unsupported service tier"}, 400)

    state: WebState = request.app[APP_STATE]
    async with state.lock:
        if any(
            task.session_id == session_id
            and task.status in {"running", "waiting_approval"}
            for task in state.tasks.values()
        ):
            return _json_response({"error": "session already has an active task"}, 409)

        if selected_model is not None:
            if selected_model:
                session.set_model(selected_model)
            else:
                session.model_manual = False
        if web_search is not None:
            session.web_search = web_search
        if effort is not None:
            session.set_reasoning(
                effort or default_reasoning_for(session.model),
                user_selected=bool(effort),
            )
        if verbosity is not None:
            session.set_verbosity(
                verbosity or default_verbosity_for(session.model),
                user_selected=bool(verbosity),
            )
        if tier is not None:
            session.set_service_tier(tier)
        session.save()

        task_state = WebTask(task_id=secrets.token_urlsafe(12), session_id=session_id)
        state.tasks[task_state.task_id] = task_state
        decision = _route(session, prompt)
        if decision.notice:
            task_state.emit("status", text=decision.notice)
        runner = (
            _run_turnkey(request.app, task_state, session, prompt, decision)
            if decision.mode != "direct"
            else _run_task(request.app, task_state, session, prompt)
        )
        task_state.task = asyncio.create_task(runner)
    return _json_response(
        {"task_id": task_state.task_id, "status": task_state.status}, 202
    )


async def _run_task(
    app: web.Application,
    web_task: WebTask,
    session: Session,
    prompt: str,
    *,
    finish: bool = True,
    push_offer: bool = True,
) -> Any:
    def emit(kind: str, **data: Any) -> None:
        web_task.emit(kind, **data)

    async def approval(tool_call) -> bool:
        request_id = secrets.token_urlsafe(10)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        pending = PendingApproval(
            request_id=request_id,
            tool_name=tool_call.name,
            arguments=tool_call.arguments,
            future=future,
        )
        web_task.approvals[request_id] = pending
        web_task.status = "waiting_approval"
        emit(
            "approval_required",
            request_id=request_id,
            tool=pending.tool_name,
            arguments=pending.arguments,
            workspace=session.workspace,
        )
        try:
            return await asyncio.wait_for(future, timeout=10 * 60)
        except TimeoutError:
            emit("approval_expired", request_id=request_id)
            return False
        finally:
            web_task.approvals.pop(request_id, None)
            if web_task.status == "waiting_approval":
                web_task.status = "running"

    def tool_started(tc: ToolCall) -> None:
        emit("tool_phase", text=tool_phase(tc))

    def tool_finished(tc: ToolCall, status: ToolStatus, exit_code: int | None) -> None:
        emit("tool_detail", text=tool_detail(tc, status, exit_code))

    usage_model_info = catalog.get(session.model)
    events = LoopEvents(
        on_assistant_text=lambda text: emit("assistant", text=text),
        on_tool_call=tool_started,
        on_tool_result=lambda _tc, _result: None,
        on_tool_status=tool_finished,
        on_usage=lambda usage: emit(
            "usage",
            input_tokens=usage.input_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            cost=usage.cost,
            context_tokens=session.last_input_tokens or usage.input_tokens,
            context_limit=usage_model_info.context if usage_model_info else 0,
        ),
        on_error=lambda text: emit("error", text=text),
        request_approval=approval,
        on_reasoning=lambda text: emit("reasoning", text=text),
    )
    from agent_coder import turnkey as tk

    pushed_from = (
        Path(session.workspace)
        if push_offer
        and session.chat_id == config.TELEGRAM_USER_ID
        and tk.tracks_push(session.workspace)
        else None
    )
    try:
        before = (
            await asyncio.to_thread(tk.commits_ahead, pushed_from) if pushed_from else 0
        )
        session.add_message({"role": "user", "content": prompt})
        session.save()
        client = LLMClient()
        await client.start()
        try:
            loop = AgentLoop(
                client=client,
                session=session,
                registry=build_registry(include_web_search=session.web_search),
                events=events,
                yolo=False,
            )
            result = await loop.run(prompt)
        finally:
            await client.close()
        session.save()
        if not finish:
            return result
        if pushed_from is not None:
            after = await asyncio.to_thread(tk.commits_ahead, pushed_from)
            offer = tk.push_offer(pushed_from, before, after)
            if offer is not None:
                emit_reply(web_task, offer)
        web_task.status = "complete" if result.completed else "stopped"
        emit(
            "complete",
            summary=summarize_result(result) if result.completed else "",
            completed=result.completed,
            cost=result.task_cost,
            changed_paths=list(result.changed_paths),
            verification_required=result.verification_required,
            verification_passed=result.verification_passed,
        )
    except asyncio.CancelledError:
        web_task.status = "cancelled"
        emit("error", text="Task cancelled")
        raise
    except Exception as exc:
        logger.exception("Web task failed")
        web_task.status = "error"
        emit("error", text=str(exc))
    finally:
        with contextlib.suppress(Exception):
            session.save()


# --- «Задача под ключ» в вебе: тонкая обёртка над agent_coder.turnkey --------


def _route(session: Session, prompt: str) -> Any:
    from agent_coder import turnkey as tk

    if getattr(session, "chat_id", None) != config.TELEGRAM_USER_ID:
        return tk.Route("direct")
    return tk.route(prompt, getattr(session, "workspace", None))


def emit_reply(web_task: Any, reply: Any) -> None:
    """Отчёт ядра в поток событий (общий формат для Agent Coder и Codex)."""
    from agent_coder import turnkey as tk

    web_task.emit("turnkey_report", **tk.to_json(reply))


class _TaskUi:
    def __init__(self, web_task: Any) -> None:
        self.web_task = web_task

    async def status(self, text: str) -> None:
        self.web_task.emit("status", text=mask_secrets(text))


async def _run_turnkey(
    app: web.Application,
    web_task: WebTask,
    session: Session,
    prompt: str,
    decision: Any,
) -> None:
    from agent_coder import turnkey as tk

    async def open_turn(prepared: Any, new: bool) -> Any:
        work = session
        if new:
            work = Session.new(
                workspace=str(prepared.clone),
                model=session.model,
                project=prepared.clone.name,
                chat_id=session.chat_id,
            )
            work.title = prompt[:60]
            work.save()

        async def turn(text: str, attempt: int) -> None:
            await _run_task(app, web_task, work, text, finish=False)
            if web_task.status == "error":
                raise RuntimeError("исполнитель завершился с ошибкой")
            web_task.status = "running"

        return turn

    try:
        reply = await tk.run(
            prompt,
            decision,
            source=Path(session.workspace),
            ui=_TaskUi(web_task),
            open_turn=open_turn,
        )
        emit_reply(web_task, reply)
        web_task.status = "complete"
        web_task.emit("complete", turnkey=True, summary="", completed=True)
    except asyncio.CancelledError:
        web_task.status = "cancelled"
        web_task.emit("error", text="Task cancelled")
        raise
    except Exception as exc:
        logger.warning("Web turnkey task failed", exc_info=True)
        web_task.status = "error"
        web_task.emit(
            "error", text="Задача под ключ остановлена: " + mask_secrets(str(exc))[:800]
        )


async def turnkey_action(request: web.Request) -> web.Response:
    """Кнопки отчёта: те же действия ядра, что и в Telegram."""
    from agent_coder import turnkey as tk

    if request[USER_ID] != config.TELEGRAM_USER_ID:
        return _json_response({"error": "forbidden"}, 403)
    try:
        reply = await tk.act(request.match_info["slug"], request.match_info["action"])
    except LookupError as exc:
        return _json_response({"error": str(exc)}, 404)
    except Exception as exc:
        return _json_response({"error": mask_secrets(str(exc))[:800]}, 400)
    return _json_response(tk.to_json(reply))


async def task_events(request: web.Request) -> web.Response:
    task_id = request.match_info["task_id"]
    if task_id.startswith("cx:"):
        try:
            after = max(0, int(request.query.get("after", "0")))
        except ValueError:
            after = 0
        return await _cx_response(request, "events", task_id=task_id, after=after)
    task = request.app[APP_STATE].tasks.get(request.match_info["task_id"])
    if task is None or task.session_id not in {
        session.id for session in Session.list_all(chat_id=request[USER_ID])
    }:
        return _json_response({"error": "task not found"}, 404)
    try:
        after = max(0, int(request.query.get("after", "0")))
    except ValueError:
        after = 0
    return _json_response(
        {
            "status": task.status,
            "events": [event for event in task.events if event["id"] > after],
        }
    )


async def answer_approval(request: web.Request) -> web.Response:
    task_id = request.match_info["task_id"]
    if task_id.startswith("cx:"):
        body = await _body(request)
        return await _cx_response(
            request,
            "approval",
            task_id=task_id,
            request_id=body.get("request_id"),
            approve=body.get("approve"),
        )
    task = request.app[APP_STATE].tasks.get(request.match_info["task_id"])
    if task is None or task.session_id not in {
        session.id for session in Session.list_all(chat_id=request[USER_ID])
    }:
        return _json_response({"error": "task not found"}, 404)
    try:
        payload = await _body(request)
    except web.HTTPException as exc:
        return _json_response({"error": exc.text}, exc.status)
    pending = task.approvals.get(str(payload.get("request_id", "")))
    if pending is None or pending.future.done():
        return _json_response({"error": "approval request expired"}, 404)
    pending.future.set_result(bool(payload.get("approve", False)))
    return _json_response({"ok": True})


def create_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware], client_max_size=MAX_BODY)
    app[APP_STATE] = WebState()
    app.router.add_get("/", index)
    app.router.add_get("/icons/{name}", asset)
    app.router.add_get("/{name:app.js|style.css|manifest.webmanifest|sw.js}", asset)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/public-config", web_config)
    app.router.add_post("/api/auth/telegram", telegram_login)
    app.router.add_post("/api/auth/key", key_login)
    app.router.add_post("/api/logout", logout)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/models", list_models)
    app.router.add_get("/api/projects", list_projects)
    app.router.add_get("/api/project-options", project_options)
    app.router.add_post("/api/projects", create_project)
    app.router.add_get("/api/sessions", list_sessions)
    app.router.add_post("/api/sessions", create_session)
    app.router.add_post("/api/sessions/{session_id}/fork", fork_session)
    app.router.add_post("/api/sessions/{session_id}/rename", rename_session)
    app.router.add_post("/api/sessions/{session_id}/delete", delete_session)
    app.router.add_get("/api/sessions/{session_id}/export", export_session)
    app.router.add_get("/api/sessions/{session_id}", session_detail)
    app.router.add_post("/api/sessions/{session_id}/tasks", start_task)
    app.router.add_post("/api/turnkey/{slug}/{action}", turnkey_action)
    app.router.add_get("/api/tasks/{task_id}/events", task_events)
    app.router.add_post("/api/tasks/{task_id}/approval", answer_approval)
    app.router.add_post("/api/tasks/{task_id}/cancel", cx_cancel)
    app.router.add_get("/api/codex/models", cx_models)
    app.router.add_post("/api/codex/settings", cx_settings)
    app.router.add_post("/api/codex/access", cx_access)
    app.router.add_post("/api/project-ops/{action:preview|confirm}", project_operation)
    return app


def main() -> None:
    web.run_app(create_app(), host=WEB_HOST, port=int(WEB_PORT), print=None)


if __name__ == "__main__":
    main()
