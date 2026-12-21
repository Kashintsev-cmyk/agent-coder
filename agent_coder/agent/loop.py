"""Агентный цикл: LLM → tool_call → выполнить → результат → LLM."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import mimetypes
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from dataclasses import replace as _replace_tool_outcome
from pathlib import Path
from typing import Any

from openai import APIConnectionError, APITimeoutError, RateLimitError

from agent_coder import workspace_lock
from agent_coder.agent import compression
from agent_coder.agent.cache_guard import CacheGuard
from agent_coder.agent.history_projection import project_history
from agent_coder.agent.prefetch import build_prefetch_context
from agent_coder.agent.progress import (
    _READ_PATH_TOOLS,
    ProgressState,
    result_fingerprint,
)
from agent_coder.agent.prompts import build_system_prompt, volatile_block
from agent_coder.agent.session import Session
from agent_coder.agent.task_metrics import (
    _usage_tokens,
    log_task_metrics,
)
from agent_coder.agent.tool_execution import (
    _INDEX_ONLY_TOOLS,
    execute_tool,
)
from agent_coder.agent.tool_result_safety import _neutralize_spoofing
from agent_coder.agent.tool_results import (
    append_tool_result,
    fit_tool_result,
    tool_result_trust,
    wrap_tool_result,
)
from agent_coder.agent.verification import (
    LOCAL_REPORT_MARKER,
    VerificationState,
    is_verification_command,
    requested_verification_command,
    requires_verification,
    verification_reminder,
)
from agent_coder.agent.verification import (
    is_verification_call as _is_verification_call,
)
from agent_coder.agent.work_state import WorkStateHandle, make_read_digest
from agent_coder.agent.workspace_rules import agents_md_signature
from agent_coder.config import config
from agent_coder.image_attachment import ImageAttachment
from agent_coder.llm.client import LLMClient
from agent_coder.llm.router import RouterState, router
from agent_coder.llm.types import LLMError, ToolCall, Usage
from agent_coder.log_safety import mask_secrets
from agent_coder.standard.paths import bots_dir
from agent_coder.tools.registry import (
    ToolContext,
    ToolExecutionResult,
    ToolRegistry,
    ToolStatus,
)

logger = logging.getLogger(__name__)

_PROJECT_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")


# Кеш списка read-only проектов: iterdir()+resolve() на каждый tool call дорого,
# а состав bots/ меняется редко. Инвалидация — по смене корня и по TTL.
_READONLY_PROJECTS_TTL = 5.0
_readonly_projects_cache: dict[str, Any] = {"key": None, "at": 0.0, "value": {}}


def _discover_readonly_projects() -> dict[str, str]:
    """Автоматически обнаружить проекты в bots/ как цели только для чтения."""
    try:
        root = bots_dir().expanduser().resolve()
    except (OSError, RuntimeError):
        return {}
    now = time.monotonic()
    cache = _readonly_projects_cache
    if (
        cache["key"] == str(root)
        and cache["value"]
        and now - cache["at"] < _READONLY_PROJECTS_TTL
    ):
        return cache["value"]
    projects: dict[str, str] = {}
    try:
        children = sorted(root.iterdir())
    except (OSError, RuntimeError):
        return projects

    # Каждый непосредственный каталог bots/ — отдельная read-only цель.
    # Разрешаем agent-coder так же, как остальные проекты.
    for child in children:
        alias = child.name
        if not _PROJECT_ALIAS_RE.fullmatch(alias):
            continue
        try:
            project = child.resolve(strict=True)
            if not project.is_dir():
                continue
            # Symlink внутри bots/ не должен расширять доступ за пределы
            # настроенного корня или превращать alias в доступ ко всему bots/.
            project.relative_to(root)
            if project == root:
                continue
        except (OSError, RuntimeError):
            continue
        except ValueError:
            continue

        projects[alias] = str(project)
    cache["key"], cache["at"], cache["value"] = str(root), now, projects
    return projects


@dataclass
class LoopEvents:
    """Колбэки для UI. Могут быть и sync, и async — loop сам разберётся."""

    on_assistant_text: Callable[[str], Any]
    on_tool_call: Callable[[ToolCall], Any]
    on_tool_result: Callable[[ToolCall, str], Any]
    on_usage: Callable[[Usage], Any]
    on_error: Callable[[str], Any]
    request_approval: Callable[[ToolCall], Awaitable[bool]]
    # Необязательный: текст рассуждений модели (chain-of-thought).
    # None — UI рассуждения не показывает (CLI). В Telegram блок свёрнутый,
    # поэтому показываем всегда, когда провайдер их отдал.
    on_reasoning: Callable[[str], Any] | None = None
    # Необязательный: вызывается после успешного сжатия истории.
    # None — UI про сжатие не уведомляем (например, CLI-режим).
    on_compression: Callable[[Any], Any] | None = None
    # Metadata-only result for conversational UIs; never receives tool output.
    on_tool_status: Callable[[ToolCall, ToolStatus, int | None], Any] | None = None


@dataclass
class LoopResult:
    """Итог одного запуска agent-loop."""

    iterations_used: int = 0
    limit_reached: bool = False  # вышли по max_iter
    watchdog_triggered: bool = False  # вышли по MAX_CONSECUTIVE_ERRORS
    consecutive_errors: int = 0  # сколько ошибок было подряд на выходе
    cost_limit_reached: bool = False  # вышли по MAX_COST_PER_TASK/SESSION
    token_limit_reached: bool = False  # вышли по MAX_TOKENS_PER_TASK
    time_limit_reached: bool = False  # вышли по MAX_TASK_SECONDS
    cache_guard_tripped: bool = False  # вышли: кеш провайдера пропал (CacheGuard)
    no_progress: bool = False  # вышли по MAX_ITERATIONS_NO_PROGRESS
    provider_error: bool = False  # LLM-провайдер недоступен (не ротируем)
    tier_hint: bool = False  # flex может быть одной из причин временной ошибки
    work_state_updates: int = 0  # B9.1: сколько раз state реально менялся
    files_changed: bool = False  # было ли изменение файлов за этот запуск
    new_files_read: int = 0  # сколько НОВЫХ файлов прочитано за прогон
    new_work_state_facts: bool = False  # появились ли новые факты за этот запуск
    successful_checks: int = 0  # успешные проверки за этот запуск
    error_message: str = ""  # текст для UI (cost/provider/no_progress)
    task_cost: float = 0.0  # потрачено на задачу (₽), для UI
    completed: bool = False  # задача закрыта: финальный ответ после проверок
    final_text: str = ""  # последний текст ассистента (итог задачи)
    changed_paths: tuple[str, ...] = ()  # изменённые пути за запуск (для итога)
    verification_required: bool = False  # изменённый код требует проверки
    verification_passed: bool = False  # требуемая проверка прошла


def _result_status(result: LoopResult) -> str:
    """Машиночитаемая причина завершения прогона."""
    for flag, status in (
        ("time_limit_reached", "time_limit"),
        ("cost_limit_reached", "cost_limit"),
        ("token_limit_reached", "token_limit"),
        ("cache_guard_tripped", "cache_guard"),
        ("provider_error", "provider_error"),
        ("watchdog_triggered", "watchdog"),
        ("no_progress", "no_progress"),
        ("limit_reached", "iteration_limit"),
        ("completed", "completed"),
    ):
        if getattr(result, flag):
            return status
    return "incomplete"


def summarize_result(result: LoopResult, *, limit: int = 3) -> str:
    """Однострочный итог запуска для UI («что произошло»).

    Пользователь должен видеть завершение задачи явно, а не догадываться по
    отсутствию сообщений: что изменено, чем проверено, закрыта ли задача.
    """
    changed = list(result.changed_paths)
    if changed:
        head = ", ".join(changed[:limit])
        if len(changed) > limit:
            head += f" (+{len(changed) - limit})"
        impact = f"изменено файлов: {len(changed)} — {head}"
    elif result.files_changed:
        impact = "изменения есть, пути не определены"
    else:
        impact = "файлы не изменялись"

    if result.successful_checks:
        check = f"проверка пройдена ({result.successful_checks})"
    elif result.verification_required and result.completed:
        check = "проверка не требовалась"
    elif result.verification_required:
        check = "проверка не пройдена"
    else:
        check = "проверка не требовалась"

    status = "задача завершена" if result.completed else "задача не завершена"
    parts = [status, impact, check]
    if result.new_work_state_facts:
        parts.append("work_state обновлён")
    if result.completed and result.iterations_used:
        parts.append(f"итераций: {result.iterations_used}")
    return " · ".join(parts)


async def _maybe_await(fn, *args) -> None:
    """Вызвать колбэк: если он async — await, если sync — просто выполнить."""
    try:
        result = fn(*args)
    except Exception:
        logger.exception("event callback %s failed", getattr(fn, "__name__", fn))
        return
    if inspect.iscoroutine(result):
        try:
            await result
        except Exception:
            logger.exception(
                "async event callback %s failed", getattr(fn, "__name__", fn)
            )


# Перевод эвристических токенов (estimate_tokens) в шкалу провайдера:
# effective = last_input_tokens + delta_estimate * ratio, где ratio снят с
# прошлого запроса (usage.input_tokens / estimate_tokens тех же messages).
# tools, у которых args содержат путь: новый путь = прогресс охвата,
# повтор = loop на перечитывании. Только read-only (мутации трекаются
# отдельно в ACT).


def _compaction_metrics(
    original: list[dict[str, Any]],
    projected: list[dict[str, Any]],
) -> dict[str, int]:
    """Измерить сокращение tool-результатов без изменения истории."""
    reads = 0
    results = 0
    chars_saved = 0
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []

    for old, new in zip(original, projected, strict=True):
        if old.get("role") != "tool" or new.get("role") != "tool":
            continue

        old_content = old.get("content")
        new_content = new.get("content")

        if not isinstance(old_content, str) or not isinstance(new_content, str):
            continue

        saved = len(old_content) - len(new_content)
        if saved <= 0:
            continue

        results += 1
        chars_saved += saved

        if new_content.startswith("[Результат чтения "):
            reads += 1

        before.append(old)
        after.append(new)

    return {
        "compacted_reads": reads,
        "compacted_results": results,
        "compacted_chars_saved": chars_saved,
        "compacted_tokens_est": max(
            0,
            compression.estimate_tokens(before) - compression.estimate_tokens(after),
        ),
    }


# Из них у git_add/git_unstage changed_paths — только индекс.
_STAGING_ONLY_TOOLS = frozenset({"git_add", "git_unstage"})


class AgentLoop:
    def __init__(
        self,
        *,
        client: LLMClient,
        registry: ToolRegistry,
        session: Session,
        events: LoopEvents,
        yolo: bool = False,
    ) -> None:
        self.client = client
        self.registry = registry
        self.session = session
        self.events = events
        self.yolo = yolo
        self._new_files_read_this_iter = 0
        # Состояние роутера на время одного run() (ротации моделей нет).
        self._router_state = RouterState(
            manual_model=session.model if session.model_manual else None,
        )
        # Ключ, по которому собран текущий stable system (см. _refresh_system_prompt).
        self._system_key: tuple | None = None
        # Защита кеша провайдера (см. cache_guard.py). Состояние живёт на
        # экземпляре AgentLoop (между run() одного экземпляра сохраняется).
        self._cache_guard = CacheGuard(
            min_input=config.CACHE_GUARD_MIN_INPUT,
            ratio=config.CACHE_GUARD_RATIO,
            streak=config.CACHE_GUARD_STREAK,
        )

    async def run(
        self,
        task: str,
        images: list | None = None,
        *,
        continuation: bool = False,
    ) -> LoopResult:
        """Изолировать телеметрию и выполнить один прогон агента."""
        from agent_coder.llm.telemetry import RunTelemetry, current_run

        telemetry = RunTelemetry()
        session_fp = hashlib.sha256(self.session.id.encode("utf-8")).hexdigest()[:12]
        token = current_run.set(telemetry)
        started = time.monotonic()
        status = "exception"
        result: LoopResult | None = None
        try:
            try:
                async with workspace_lock.hold(
                    Path(self.session.workspace), timeout=0.25
                ):
                    result = await self._run_with_timeout(
                        task, images, continuation=continuation
                    )
            except workspace_lock.WorkspaceBusy:
                status = "workspace_busy"
                msg = "Рабочая копия занята другим исполнителем."
                await _maybe_await(self.events.on_error, msg)
                return LoopResult(error_message=msg)
            status = _result_status(result)
            return result
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            try:
                state = telemetry.task_state
                if state is not None and not telemetry.metrics_logged:
                    self._log_task_metrics(
                        iterations=(
                            result.iterations_used
                            if result is not None
                            else telemetry.iterations
                        ),
                        verifications=telemetry.verifications,
                        task_tokens=(
                            self._usage_tokens(self.session.total_usage)
                            - int(
                                state.get(
                                    "started_tokens",
                                    self._usage_tokens(self.session.total_usage),
                                )
                            )
                        ),
                    )
                logger.info(
                    "task_run_end task_id=%s run_id=%s session_fp=%s "
                    "revision=%s status=%s duration_ms=%d task_active=%s "
                    "provider_error=%s continuation=%s",
                    state.get("id", "-") if state is not None else "-",
                    telemetry.run_id,
                    session_fp,
                    telemetry.revision,
                    status,
                    round((time.monotonic() - started) * 1000),
                    str(bool(self.session.task_state)).lower(),
                    str(bool(getattr(result, "provider_error", False))).lower(),
                    str(continuation).lower(),
                )
            except Exception:
                logger.exception("Ошибка итоговой телеметрии")
            finally:
                current_run.reset(token)

    async def _run_with_timeout(
        self,
        task: str,
        images: list | None = None,
        *,
        continuation: bool = False,
    ) -> LoopResult:
        """Ограничить весь прогон, включая LLM, сжатие, approval и инструменты."""
        limit = config.MAX_TASK_SECONDS
        if not limit:
            return await self._run(task, images, continuation=continuation)
        state = self.session.task_state
        started = state.get("started_at") if continuation else None
        elapsed = max(0.0, time.time() - float(started)) if started is not None else 0.0
        budget = asyncio.timeout(max(0.0, limit - elapsed))
        try:
            async with budget:
                return await self._run(task, images, continuation=continuation)
        except TimeoutError:
            if not budget.expired():
                raise
        self.session.sanitize_tool_calls()
        self.session.save()
        msg = f"Лимит времени задачи исчерпан ({limit:g} с). Сессия сохранена."
        await _maybe_await(self.events.on_error, msg)
        return LoopResult(time_limit_reached=True, error_message=msg)

    async def _run(
        self,
        task: str,
        images: list | None = None,
        *,
        continuation: bool = False,
    ) -> LoopResult:
        # Бюджет: если сессия уже за потолком — не начинаем (не жжём).
        if self.session.total_usage.cost > config.MAX_COST_PER_SESSION:
            msg = (
                f"Бюджет сессии исчерпан: потрачено "
                f"{self.session.total_usage.cost:.1f}₽ "
                f"(лимит {config.MAX_COST_PER_SESSION:.0f}₽). "
                f"Создай новую сессию или подними MAX_COST_PER_SESSION."
            )
            await _maybe_await(self.events.on_error, msg)
            return LoopResult(
                cost_limit_reached=True,
                error_message=msg,
                task_cost=self.session.total_usage.cost,
            )
        if continuation and not self.session.task_state.get("id"):
            msg = "Нет активной задачи для продолжения. Отправь новый запрос."
            await _maybe_await(self.events.on_error, msg)
            return LoopResult(no_progress=True, error_message=msg)
        if continuation:
            task_state = self.session.task_state
        else:
            self.session.begin_task()
            task_state = self.session.task_state
            task_state["request"] = task
        task_state.setdefault("request", task)

        from agent_coder.llm.telemetry import current_run

        telemetry = current_run.get()
        if telemetry is not None:
            telemetry.bind_task(task_state)

        usage = self.session.total_usage
        task_state.setdefault(
            "metrics_baseline",
            {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
                "tool_calls": sum(
                    int(s.get("calls", 0)) for s in self.session.tool_stats.values()
                ),
                "tool_errors": sum(
                    int(s.get("errors", 0)) for s in self.session.tool_stats.values()
                ),
                "partial": continuation,
            },
        )
        self.session.save()
        start_cost = float(
            task_state.get("started_cost", self.session.total_usage.cost)
        )
        task_cost = self.session.total_usage.cost - start_cost
        # F7: время и токены — независимые бюджеты задачи. Значения старта
        # живут в task_state, поэтому продолжения копят их по той же задаче.
        if "started_at" not in task_state:
            task_state["started_at"] = time.time()
            task_state["started_tokens"] = self._usage_tokens(self.session.total_usage)
        started_at_task = float(task_state["started_at"])
        started_tokens = int(task_state["started_tokens"])
        task_tokens = self._usage_tokens(self.session.total_usage) - started_tokens
        task_seconds = time.time() - started_at_task
        if config.MAX_TOKENS_PER_TASK and task_tokens >= config.MAX_TOKENS_PER_TASK:
            msg = (
                f"Лимит токенов задачи исчерпан: {task_tokens} "
                f"(лимит {config.MAX_TOKENS_PER_TASK}). Сессия сохранена — "
                "отправь новый запрос или подними MAX_TOKENS_PER_TASK."
            )
            await _maybe_await(self.events.on_error, msg)
            self._log_task_metrics(
                iterations=0, verifications=0, task_tokens=task_tokens
            )
            return LoopResult(
                token_limit_reached=True,
                error_message=msg,
                task_cost=task_cost,
            )
        if config.MAX_TASK_SECONDS and task_seconds >= config.MAX_TASK_SECONDS:
            msg = (
                f"Лимит времени задачи исчерпан: {task_seconds:.0f} с "
                f"(лимит {config.MAX_TASK_SECONDS:.0f} с). Сессия сохранена — "
                "отправь новый запрос или подними MAX_TASK_SECONDS."
            )
            await _maybe_await(self.events.on_error, msg)
            self._log_task_metrics(
                iterations=0, verifications=0, task_tokens=task_tokens
            )
            return LoopResult(
                time_limit_reached=True,
                error_message=msg,
                task_cost=task_cost,
            )
        if task_cost > config.MAX_COST_PER_TASK:
            msg = (
                f"Бюджет задачи исчерпан: {task_cost:.1f}₽ "
                f"(лимит {config.MAX_COST_PER_TASK:.0f}₽). "
                "Отправь новый запрос, чтобы начать отдельную задачу."
            )
            await _maybe_await(self.events.on_error, msg)
            return LoopResult(
                cost_limit_reached=True,
                error_message=msg,
                task_cost=task_cost,
            )
        verification = VerificationState.restore(task_state)
        files_changed_this_run = False
        new_work_state_facts = False
        successful_checks = 0
        final_text = ""
        verification_required = requires_verification(
            verification.changed_paths,
            possible_mutation=verification.possible_mutation,
        )

        watchdog = task_state.setdefault("watchdog", {})
        progress = ProgressState.restore(watchdog)

        def persist_watchdog() -> None:
            progress.persist(watchdog)
            task_state["watchdog"] = watchdog
            verification.persist(task_state)

        self._refresh_system_prompt()
        content = _build_user_content(task, images)
        # Снимок добавляется один раз к сообщению задачи и сохраняется в
        # истории. Следующие итерации дополняют историю, не теряя его.
        prefetch = ""
        if not continuation:
            prefetch = await build_prefetch_context(
                task,
                self.session.workspace,
                read_paths=self.session.read_paths,
            )
            if prefetch:
                prefetch = _neutralize_spoofing(prefetch)
        context = volatile_block(
            self._work_state_handle(),
            self.session.read_paths or None,
        )
        extra_blocks = [
            b
            for b in (
                prefetch,
                f"[КОНТЕКСТ СЕССИИ — начало хода]\n{context}" if context else "",
            )
            if b
        ]
        if extra_blocks:
            extra_text = "\n\n" + "\n\n".join(extra_blocks)
            if isinstance(content, str):
                content += extra_text
            else:
                content = [
                    *content,
                    {"type": "text", "text": extra_text.lstrip()},
                ]
        if continuation:
            self.session.sanitize_tool_calls()
        self.session.add_message({"role": "user", "content": content})
        self.session.save()

        # Оценка размера задачи: роутер пропускает модели, в которые она
        # не влезает по контексту (защита от обрезки больших diff'ов).

        # Роутер: если модель не выбрана вручную и MODEL_ROUTER_ENABLED —
        # resolve берёт recommended для режима (если влезает), иначе первую
        # влезающую из MODEL_IDS. Ручной выбор не перекрываем.
        #
        # B1: recommended-логика перенесена в router.resolve, чтобы не
        # дублировать выбор модели между loop и адаптерами (AGENTS.md).
        from agent_coder.llm.providers import executor_for

        if executor_for(self.session.model) != "agent":
            self.session.model_manual = True
        if not self.session.model_manual and config.MODEL_ROUTER_ENABLED:
            self._router_state.input_tokens = compression.estimate_tokens(
                project_history(
                    self.session.messages,
                    tool_result_meta=self.session.tool_result_meta,
                )
            )
            routed = router.resolve(
                input_tokens=self._router_state.input_tokens,
            )
            if routed and routed != self.session.model:
                logger.info(
                    "Роутер: %s → %s (~%d токенов)",
                    self.session.model,
                    routed,
                    self._router_state.input_tokens,
                )
                self.session.set_model(routed, user_selected=False)

        # Единый конечный лимит для всех сессий. Режимные настройки оставлены
        # в config для обратной совместимости, но больше не управляют циклом.
        max_iter = config.MAX_ITERATIONS

        # Защита контекста действует для всех моделей.
        soft = compression.soft_limit(self.session)
        can_compress = compression._summary_model_for(self.session.model) is not None
        # Общий счётчик «сколько раз state реально менялся» (метрика).
        work_state_updates = 0

        request_trigger = "continuation" if continuation else "initial"
        iteration = 0
        total_new_files_read = 0  # аккумулятор за весь прогон
        while iteration < max_iter:
            iteration += 1
            if telemetry is not None:
                telemetry.iterations = iteration
            logger.debug("Итерация %d", iteration)
            self._new_files_read_this_iter = 0  # сброс на каждой итерации
            fixed = self.session.sanitize_tool_calls()
            if fixed:
                logger.warning("Восстановлено %d dangling tool_calls", fixed)
                self.session.save()
            # Проверяем именно ту проекцию, которая уйдёт в LLM.
            self._refresh_system_prompt()
            request_messages, stable_count = self._request_payload()
            request_tools = self.registry.openai_schemas()
            if executor_for(self.session.model) != "agent":
                request_tools = [
                    t
                    for t in request_tools
                    if t.get("function", {}).get("name") != "web_search"
                ]
            sent_estimate_tokens = compression.estimate_request_tokens(
                request_messages, request_tools
            )

            ratio = compression.provider_ratio(self.session)
            effective_tokens = compression.effective_context_tokens(
                self.session, sent_estimate_tokens
            )

            if effective_tokens > soft and can_compress:
                logger.debug(
                    "compress check: last=%d projection_est=%d "
                    "ratio=%.2f effective=%d soft=%d",
                    self.session.last_input_tokens,
                    sent_estimate_tokens,
                    ratio,
                    effective_tokens,
                    soft,
                )
                comp = await compression.compress(
                    self.session, self.client, tools=request_tools
                )
                if comp is not None:
                    # Префикс истории законно изменился — старые наблюдения
                    # кеша больше не сравнимы с новыми запросами.
                    self._cache_guard.reset()
                    self.session.save()
                    # После compress история чтений выброшена из messages:
                    # модель не помнит, что читала (read_paths в промте —
                    # подсказка, но не гарантия). Перечитывание после
                    # сжатия — легитимно, не наказываем watchdog'ом.
                    progress.seen_paths.clear()
                    if self.events.on_compression is not None:
                        await _maybe_await(self.events.on_compression, comp)

                    # После компрессии история изменилась.
                    # Отправляем обновлённую проекцию.
                    self._refresh_system_prompt()
                    request_messages, stable_count = self._request_payload()
                    sent_estimate_tokens = compression.estimate_request_tokens(
                        request_messages, request_tools
                    )

            effective_tokens = compression.effective_context_tokens(
                self.session, sent_estimate_tokens
            )
            if effective_tokens > soft:
                msg_text = (
                    f"Контекст ~{effective_tokens:,} токенов превышает "
                    f"безопасный предел {soft:,} для "
                    f"{self.session.model}. Запрос не отправлен. "
                    "Сессия сохранена."
                )
                logger.warning(msg_text)
                self.session.save()
                await _maybe_await(self.events.on_error, msg_text)
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    error_message=msg_text,
                    task_cost=self.session.total_usage.cost - start_cost,
                )

            compaction_metrics = _compaction_metrics(
                self.session.messages, request_messages
            )
            reasoning, verbosity, tier = self.session.effective_model_settings()
            try:
                if telemetry is not None:
                    telemetry.iterations = iteration
                    telemetry.verifications = successful_checks
                response = await self.client.chat(
                    messages=request_messages,
                    model=self.session.model,
                    tools=request_tools,
                    reasoning_effort=reasoning,
                    service_tier=tier,
                    verbosity=verbosity or None,
                    temperature=config.TEMPERATURE,
                    session_id=self.session.id,
                    stable_count=stable_count,
                    summary_count=self.session.summary_count,
                    source="loop",
                    trigger=request_trigger,
                    task_id=str(task_state.get("id", "")),
                    context_estimate_tokens=sent_estimate_tokens,
                    compacted_reads=compaction_metrics["compacted_reads"],
                    compacted_results=compaction_metrics["compacted_results"],
                    compacted_chars_saved=compaction_metrics["compacted_chars_saved"],
                    compacted_tokens_est=compaction_metrics["compacted_tokens_est"],
                )
                request_trigger = "next_iteration"
            except LLMError as e:
                # Доменная ошибка LLM-слоя (402 и т.п.) — не retryable,
                # ротация моделей не поможет (денег нет у провайдера).
                logger.warning("LLMError (retryable=%s): %s", e.retryable, e)
                self.session.save()
                if not e.retryable:
                    await _maybe_await(self.events.on_error, str(e))
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    provider_error=True,
                    error_message=str(e),
                    task_cost=self.session.total_usage.cost - start_cost,
                )
            except Exception as e:
                # 429/timeout/сеть после client._with_retry (retry той же
                # модели исчерпан) — ОСТАНАВЛИВАЕМСЯ, не ротируем. Ротация
                # при loop'е множила расход: каждая итерация × 3 модели.
                # Сессия сохранена — пользователь продолжит кнопкой.
                # См. docs/DECISIONS.md#no-model-rotation.
                msg_text = (
                    f"Ошибка запроса к LLM ({type(e).__name__}: {e}). "
                    "Сессия сохранена; задачу можно продолжить вручную."
                )
                tier_hint = tier == "flex" and (
                    isinstance(e, (APIConnectionError, APITimeoutError, RateLimitError))
                    or getattr(e, "status_code", 0) in (500, 502, 503, 504)
                )
                if tier_hint:
                    msg_text += (
                        " Если flex недоступен, можно явно выбрать default "
                        "(он может стоить дороже) или попробовать позже. "
                        "Причина ошибки не обязательно связана с тарифом. "
                        "CLI: /tier default, затем /continue; Telegram: /current."
                    )
                logger.warning("LLM провайдер: %s", msg_text)
                await _maybe_await(self.events.on_error, msg_text)
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    provider_error=True,
                    tier_hint=tier_hint,
                    error_message=msg_text,
                    task_cost=self.session.total_usage.cost - start_cost,
                )

            self.session.add_usage(response.usage)
            await _maybe_await(self.events.on_usage, response.usage)

            if getattr(response, "finish_reason", "") == "length":
                msg = (
                    "LLM достигла лимита генерации. Ответ не завершён. "
                    "Инструменты из этого ответа не выполнены. "
                    "Сессия сохранена; задачу можно продолжить вручную."
                )
                logger.warning("LLM finish_reason=length")
                self.session.save()
                await _maybe_await(self.events.on_error, msg)
                self._log_task_metrics(
                    iterations=iteration,
                    verifications=successful_checks,
                    task_tokens=(
                        self._usage_tokens(self.session.total_usage) - started_tokens
                    ),
                )
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    provider_error=True,
                    error_message=msg,
                    task_cost=self.session.total_usage.cost - start_cost,
                    work_state_updates=work_state_updates,
                )

            # Наблюдаемость: кеш «работает», но читается только маленький
            # префикс, а история каждый раз пишется заново. Сессию не
            # останавливаем — только пишем warning, чтобы режим был заметен.
            if (
                self._cache_guard.low_hit_run
                and self._cache_guard.low_hit_run % self._cache_guard.low_hit_streak
                == 0
            ):
                logger.warning(
                    "CacheGuard: низкий cache hit %d запросов подряд "
                    "(input=%d, cache_read=%d < %.0f%%). История не кешируется — "
                    "проверь стабильность префикса и маршрут провайдера.",
                    self._cache_guard.low_hit_run,
                    response.usage.input_tokens,
                    response.usage.cache_read_tokens,
                    self._cache_guard.low_hit_ratio * 100,
                )

            # Защита кеша провайдера: кеш пропал на нескольких запросах подряд
            # при большом промпте → сессия стоп, деньги не жжём дальше.
            if config.CACHE_GUARD_ENABLED and self._cache_guard.observe(
                response.usage.input_tokens,
                response.usage.cache_read_tokens,
                response.usage.cache_write_tokens,
            ):
                msg = (
                    f"Кеш промпта провайдера пропал на "
                    f"{self._cache_guard.bad_run} запросах подряд "
                    f"(input≥{config.CACHE_GUARD_MIN_INPUT}, cache_read "
                    f"<{config.CACHE_GUARD_RATIO:.0%} предыдущего). "
                    f"Сессия остановлена, чтобы не платить за полную запись "
                    f"префикса. Сессия сохранена — проверь провайдера/модель."
                )
                logger.warning("CacheGuard: %s", msg)
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    cache_guard_tripped=True,
                    error_message=msg,
                    task_cost=self.session.total_usage.cost - start_cost,
                    work_state_updates=work_state_updates,
                )

            # Бюджет: жёсткий потолок трат (задача и сессия). Ловит любое
            # сжигание — loop на чтении, длинный аудит с автопродолжениями.
            task_cost = self.session.total_usage.cost - start_cost
            # F7: независимые бюджеты «кто первый сработал» — токены и время.
            task_tokens = self._usage_tokens(self.session.total_usage) - started_tokens
            task_seconds = time.time() - started_at_task
            if config.MAX_TOKENS_PER_TASK and task_tokens >= config.MAX_TOKENS_PER_TASK:
                msg = (
                    f"Лимит токенов задачи исчерпан: {task_tokens} "
                    f"(лимит {config.MAX_TOKENS_PER_TASK}). "
                    "Сессия сохранена — задача не завершена."
                )
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                self._log_task_metrics(
                    iterations=iteration,
                    verifications=successful_checks,
                    task_tokens=task_tokens,
                )
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    token_limit_reached=True,
                    error_message=msg,
                    task_cost=task_cost,
                    work_state_updates=work_state_updates,
                )
            if config.MAX_TASK_SECONDS and task_seconds >= config.MAX_TASK_SECONDS:
                msg = (
                    f"Лимит времени задачи исчерпан: {task_seconds:.0f} с "
                    f"(лимит {config.MAX_TASK_SECONDS:.0f} с). "
                    "Сессия сохранена — задача не завершена."
                )
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                self._log_task_metrics(
                    iterations=iteration,
                    verifications=successful_checks,
                    task_tokens=task_tokens,
                )
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    time_limit_reached=True,
                    error_message=msg,
                    task_cost=task_cost,
                    work_state_updates=work_state_updates,
                )
            if task_cost > config.MAX_COST_PER_TASK:
                msg = (
                    f"Бюджет задачи исчерпан: {task_cost:.1f}₽ "
                    f"(лимит {config.MAX_COST_PER_TASK:.0f}₽). "
                    f"Сессия сохранена — задача не завершена."
                )
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    cost_limit_reached=True,
                    error_message=msg,
                    task_cost=task_cost,
                    work_state_updates=work_state_updates,
                )
            if self.session.total_usage.cost > config.MAX_COST_PER_SESSION:
                msg = (
                    f"Бюджет сессии исчерпан: "
                    f"{self.session.total_usage.cost:.1f}₽ "
                    f"(лимит {config.MAX_COST_PER_SESSION:.0f}₽). "
                    f"Создай новую сессию или подними MAX_COST_PER_SESSION."
                )
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    cost_limit_reached=True,
                    error_message=msg,
                    task_cost=task_cost,
                    work_state_updates=work_state_updates,
                )

            # Калибруем только по измеренной паре одного запроса.
            if response.usage.input_tokens > 0:
                self.session.last_input_tokens = response.usage.input_tokens
                self.session.last_estimate_tokens = sent_estimate_tokens
            else:
                self.session.reset_context_calibration()

            assistant_msg = response.message
            await self._emit_reasoning(assistant_msg)
            calls = assistant_msg.tool_calls
            local_marker = (
                bool(calls)
                and (assistant_msg.content or "").strip() == LOCAL_REPORT_MARKER
            )
            simple_push_requests = {
                "push",
                "git push",
                "пуш",
                "сделай пуш",
                "сделай push",
                "выполни пуш",
                "выполни push",
            }
            local_push = (
                local_marker
                and len(calls) == 1
                and calls[0].name == "git_push"
                and not calls[0].arguments
                and str(task_state.get("request", task)).strip().lower().rstrip(".!")
                in simple_push_requests
                and not verification.changed_paths
                and not verification.possible_mutation
                and not verification_required
            )
            local_push_passed = False
            local_check = ""
            if (
                local_marker
                and calls[-1].name == "run_command"
                and all(tc.name in {"edit_file", "write_file"} for tc in calls[:-1])
                and (
                    len(calls) >= 2
                    or (
                        bool(verification.changed_paths)
                        and verification_required
                        and not verification.possible_mutation
                    )
                )
            ):
                candidate = calls[-1].arguments.get("command")
                criterion = requested_verification_command(str(task_state["request"]))
                if (
                    isinstance(candidate, str)
                    and is_verification_command(candidate)
                    and (criterion is None or candidate.strip() == criterion)
                ):
                    local_check = candidate
            # Ответ с tool calls — промежуточный прогресс; маркер не показываем.
            if assistant_msg.content and calls and not local_marker:
                await _maybe_await(self.events.on_assistant_text, assistant_msg.content)

            assistant_history: dict[str, Any] = {
                "role": "assistant",
                "content": assistant_msg.content or "",
            }
            if assistant_msg.tool_calls:
                assistant_history["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for tc in assistant_msg.tool_calls
                ]
            self.session.add_message(assistant_history)

            if not assistant_msg.tool_calls:
                if (
                    requires_verification(
                        verification.changed_paths,
                        possible_mutation=verification.possible_mutation,
                    )
                    and not verification.verification_passed
                ):
                    paths_text = ", ".join(sorted(verification.changed_paths)) or (
                        "возможная мутация (пути определить не удалось)"
                    )
                    if verification.verification_reminder_sent:
                        msg = (
                            f"Изменённые файлы не проверены: {paths_text}. "
                            "Задача оставлена активной — запусти проверку и продолжи."
                        )
                        await _maybe_await(self.events.on_error, msg)
                        task_state["changed_paths"] = sorted(verification.changed_paths)
                        task_state["possible_mutation"] = verification.possible_mutation
                        task_state["verification_passed"] = False
                        self.session.save()
                        return LoopResult(
                            iterations_used=iteration,
                            no_progress=True,
                            error_message=msg,
                            task_cost=self.session.total_usage.cost - start_cost,
                            work_state_updates=work_state_updates,
                            changed_paths=tuple(sorted(verification.changed_paths)),
                            verification_required=True,
                            verification_passed=False,
                        )
                    task_state["possible_mutation"] = verification.possible_mutation
                    self.session.add_message(
                        {
                            "role": "user",
                            "content": verification_reminder(
                                verification.changed_paths
                            ),
                        }
                    )
                    verification.verification_reminder_sent = True
                    task_state["changed_paths"] = sorted(verification.changed_paths)
                    task_state["verification_passed"] = False
                    task_state["verification_reminder_sent"] = True
                    self.session.save()
                    request_trigger = "verification_reminder"
                    continue
                if assistant_msg.content:
                    final_text = assistant_msg.content
                    await _maybe_await(
                        self.events.on_assistant_text, assistant_msg.content
                    )
                self.session.save()
                break  # завершённый ответ после проверок ACT

            # Прогресс: снимок work_state до tool-calls, чтобы отличить
            # «читаю одно и то же» (loop на read_file) от реальной работы.
            ws_snapshot = json.dumps(
                self.session.work_state, sort_keys=True, ensure_ascii=False
            )
            ws_items_before = {
                field: set(items)
                for field, items in self.session.work_state.items()
                if isinstance(items, list)
            }
            progress_made = False
            new_facts_this_iteration = False
            tool_results: list[str] = []
            last_error_content = ""
            tool_statuses: list[ToolStatus] = []
            local_edits_ok = True
            local_check_passed = False
            for tc in assistant_msg.tool_calls:
                if local_check and not local_edits_ok:
                    self._append_tool_result(
                        tc, "Пропущено: предыдущая правка не завершилась успешно."
                    )
                    continue
                tool_outcome, _ = await self._handle_tool_call(tc, emit_result=False)
                if local_push:
                    local_push_passed = (
                        tool_outcome.status == ToolStatus.SUCCESS_EFFECT_UNKNOWN
                        and tool_outcome.exit_code == 0
                        and not tool_outcome.changed_paths
                        and not tool_outcome.possible_mutation
                    )
                if local_check and tc is not calls[-1]:
                    local_edits_ok = (
                        tool_outcome.status == ToolStatus.SUCCESS_CHANGED
                        and bool(tool_outcome.changed_paths)
                        and not tool_outcome.possible_mutation
                    )
                tool_statuses.append(tool_outcome.status)
                tool_results.append(result_fingerprint(tool_outcome))
                read_succeeded = tool_outcome.status not in (
                    ToolStatus.ERROR,
                    ToolStatus.REJECTED,
                )
                # Учитываем фактически доступные новые фрагменты чтения.
                for fragment in tool_outcome.read_fragments:
                    if progress.observe_read(fragment):
                        progress_made = True

                if read_succeeded and tc.name == "search":
                    for fact in tool_outcome.discovery_facts:
                        if progress.observe_discovery("search", fact):
                            progress_made = True

                if (
                    read_succeeded
                    and tc.name == "list_files"
                    and tool_outcome.full_result_available
                    and progress.observe_discovery(tc.name, tool_outcome.output)
                ):
                    progress_made = True

                # Коммит меняет Git-историю, но не содержимое проверенных файлов.
                # Он является прогрессом, однако не должен сбрасывать verification.
                # git_add/git_unstage меняют только индекс — так же, как коммит.
                index_only = tc.name in _INDEX_ONLY_TOOLS
                is_workspace_change = tc.name not in _STAGING_ONLY_TOOLS and (
                    not index_only
                    or bool(tool_outcome.changed_paths)
                    or tool_outcome.possible_mutation
                )
                if index_only and tool_outcome.status == ToolStatus.SUCCESS_CHANGED:
                    progress_made = True
                # Изменения workspace требуют проверки перед завершением.
                if (
                    is_workspace_change
                    and tool_outcome.status == ToolStatus.SUCCESS_CHANGED
                ):
                    progress_made = True
                    files_changed_this_run = True
                # Пути git_add/git_unstage — это индекс, а не изменение содержимого.
                content_paths = (
                    () if tc.name in _STAGING_ONLY_TOOLS else tool_outcome.changed_paths
                )
                if is_workspace_change and (
                    content_paths or tool_outcome.possible_mutation
                ):
                    progress_made = True
                    files_changed_this_run = True
                    verification.changed_paths.update(content_paths)
                    verification.possible_mutation |= (
                        tool_outcome.possible_mutation
                        or (
                            tool_outcome.status == ToolStatus.SUCCESS_CHANGED
                            and not content_paths
                        )
                    )
                    if requires_verification(
                        tool_outcome.changed_paths,
                        possible_mutation=tool_outcome.possible_mutation,
                    ):
                        # Новая мутация: прежняя проверка больше не доказывает
                        # ничего про текущее состояние файлов.
                        verification.mutation_epoch += 1
                        verification.verified_epoch = None
                        verification.verification_passed = False
                        verification.verification_reminder_sent = False
                verification_required = requires_verification(
                    verification.changed_paths,
                    possible_mutation=verification.possible_mutation,
                )
                check_succeeded = (
                    _is_verification_call(tc, str(task_state.get("request", task)))
                    and not tool_outcome.changed_paths
                    and not tool_outcome.possible_mutation
                    and tool_outcome.status
                    in (ToolStatus.SUCCESS_NO_CHANGE, ToolStatus.SUCCESS_EFFECT_UNKNOWN)
                    and (
                        (tc.name == "run_command" and tool_outcome.exit_code == 0)
                        or (
                            tc.name == "run_checks"
                            and tool_outcome.exit_code in (None, 0)
                        )
                    )
                ) or _sandbox_check_passed(tc, tool_outcome)
                if local_check and tc is calls[-1]:
                    local_check_passed = (
                        check_succeeded
                        and not tool_outcome.changed_paths
                        and not tool_outcome.possible_mutation
                    )
                    check_succeeded = local_check_passed
                if check_succeeded:
                    successful_checks += 1
                    if telemetry is not None:
                        telemetry.verifications = successful_checks
                    # Проверка свежая только если она идёт после последней
                    # мутации этой задачи (см. mutation_epoch выше).
                    verification.verified_epoch = verification.mutation_epoch
                if (
                    requires_verification(
                        verification.changed_paths,
                        possible_mutation=verification.possible_mutation,
                    )
                    and check_succeeded
                    and verification.verified_epoch == verification.mutation_epoch
                ):
                    verification.verification_passed = True
                    verification.possible_mutation = False

                # Считаем ошибки каждого вызова, а не только последний
                # результат всего пакета tool_calls.
                if tool_outcome.status == ToolStatus.ERROR:
                    progress.consecutive_errors += 1
                    last_error_content = tool_outcome.output
                else:
                    progress.consecutive_errors = 0
                # Фиксируем эпоху до следующего approval и до асинхронного UI.
                persist_watchdog()
                self.session.save()
                await self._emit_tool_result(tc, tool_outcome)

            if (
                local_push_passed
                and not verification.changed_paths
                and not verification.possible_mutation
                and not verification_required
            ):
                final_text = (
                    "Готово: текущая ветка отправлена "
                    "в настроенный upstream. Git push завершился с кодом 0."
                )
                self.session.add_message({"role": "assistant", "content": final_text})
                await _maybe_await(self.events.on_assistant_text, final_text)
                break

            if (
                local_check_passed
                and local_edits_ok
                and verification.verification_passed
                and verification.verified_epoch == verification.mutation_epoch
                and bool(verification.changed_paths)
                and not verification.possible_mutation
            ):
                paths = ", ".join(
                    mask_secrets(path) for path in sorted(verification.changed_paths)
                )
                final_text = (
                    f"Изменённые файлы: {paths}.\n"
                    f"Проверка прошла: {mask_secrets(local_check)} (код 0)."
                )
                self.session.add_message({"role": "assistant", "content": final_text})
                await _maybe_await(self.events.on_assistant_text, final_text)
                break

            ws_changed = (
                json.dumps(self.session.work_state, sort_keys=True, ensure_ascii=False)
                != ws_snapshot
            )
            if ws_changed:
                current_work_state = {
                    field: set(items)
                    for field, items in self.session.work_state.items()
                    if isinstance(items, list)
                }
                new_facts_this_iteration = any(
                    items - ws_items_before.get(field, set())
                    for field, items in current_work_state.items()
                )
                new_work_state_facts |= new_facts_this_iteration
                # Новые факты в памяти — прогресс. Зацикливание на одинаковых
                # вызовах ловит детектор повторов (MAX_IDENTICAL_CALLS).
                progress_made = True
                work_state_updates += 1

            # Детектор повторов: одинаковые tool_calls (имя + аргументы) и
            # результаты подряд N раз — цикл, независимо от изменения work_state.
            call_sig = tuple(
                (tc.name, json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False))
                for tc in assistant_msg.tool_calls
            )
            signature = json.dumps(
                [call_sig, tool_results], ensure_ascii=False, sort_keys=True
            )
            cycle_length = progress.observe_signature(
                signature, repeats=config.MAX_IDENTICAL_CALLS
            )
            persist_watchdog()
            if cycle_length:
                tool_names = ", ".join(
                    dict.fromkeys(tc.name for tc in assistant_msg.tool_calls)
                )
                if ToolStatus.REJECTED in tool_statuses:
                    result_summary = "отказ"
                    next_step = "подтверди действие или выбери разрешённую альтернативу"
                elif ToolStatus.ERROR in tool_statuses:
                    result_summary = (
                        "ошибка команды"
                        if any(
                            tc.name == "run_command" for tc in assistant_msg.tool_calls
                        )
                        else "ошибка инструмента"
                    )
                    next_step = (
                        "исправь вызов по тексту ошибки или уточни недостающие данные"
                    )
                elif any(
                    tc.name in {*_READ_PATH_TOOLS, "read_files"}
                    for tc in assistant_msg.tool_calls
                ):
                    result_summary = "повторное чтение без новых изменений"
                    next_step = "укажи конкретный участок или требуемое изменение, не повторяя те же чтения"
                elif all(
                    status == ToolStatus.SUCCESS_NO_CHANGE for status in tool_statuses
                ):
                    result_summary = "успешное выполнение без изменений"
                    next_step = "уточни ожидаемое изменение или критерий результата"
                else:
                    result_summary = "результат не подтвердил прогресс"
                    next_step = "уточни вводные или выбери другой способ действий"
                msg = (
                    f"Нет прогресса: обнаружен цикл длиной {cycle_length} итераций, повторяются инструменты "
                    f"{tool_names} (результат: {result_summary}) — останавливаюсь, "
                    f"чтобы не зациклиться. Следующий шаг: {next_step}. Сессия сохранена."
                )
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=progress.consecutive_errors,
                    no_progress=True,
                    error_message=msg,
                    task_cost=self.session.total_usage.cost - start_cost,
                    work_state_updates=work_state_updates,
                )

            # Watchdog проверяется до общего лимита отсутствия прогресса.
            if progress.consecutive_errors >= config.MAX_CONSECUTIVE_ERRORS:
                await _maybe_await(
                    self.events.on_error,
                    f"⚠️ {progress.consecutive_errors} ошибок подряд — останавливаюсь, "
                    f"чтобы не зациклиться. Последняя: {last_error_content[:150]}",
                )
                persist_watchdog()
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    watchdog_triggered=True,
                    consecutive_errors=progress.consecutive_errors,
                    work_state_updates=work_state_updates,
                )

            # Умная защита: если прочитаны НОВЫЕ файлы — это прогресс,
            # даже если не было правок. Иначе защита от зацикливания
            # убивает продуктивное исследование кодовой базы.
            if getattr(self, "_new_files_read_this_iter", 0) > 0:
                total_new_files_read += self._new_files_read_this_iter

            if progress_made:
                progress.iterations_since_progress = 0
            else:
                progress.iterations_since_progress += 1
                if (
                    progress.iterations_since_progress
                    >= config.MAX_ITERATIONS_NO_PROGRESS
                ):
                    msg = (
                        f"Нет прогресса {progress.iterations_since_progress} итераций "
                        f"подряд (нет подтверждённой новой информации или изменений) — "
                        f"останавливаюсь, чтобы не зациклиться. "
                        f"Сессия сохранена — уточни задачу или продолжи."
                    )
                    await _maybe_await(self.events.on_error, msg)
                    persist_watchdog()
                    self.session.save()
                    return LoopResult(
                        iterations_used=iteration,
                        consecutive_errors=progress.consecutive_errors,
                        no_progress=True,
                        error_message=msg,
                        task_cost=self.session.total_usage.cost - start_cost,
                        work_state_updates=work_state_updates,
                    )

            persist_watchdog()
            self.session.save()

        else:
            # Цикл завершился естественно = упёрлись в лимит
            persist_watchdog()
            self.session.task_state["iterations"] = (
                int(self.session.task_state.get("iterations", 0)) + max_iter
            )
            self.session.save()
            self._log_task_metrics(
                iterations=max_iter,
                verifications=successful_checks,
                task_tokens=self._usage_tokens(self.session.total_usage)
                - started_tokens,
            )
            return LoopResult(
                iterations_used=max_iter,
                limit_reached=True,
                new_files_read=total_new_files_read,
                consecutive_errors=progress.consecutive_errors,
                work_state_updates=work_state_updates,
                files_changed=files_changed_this_run,
                new_work_state_facts=new_work_state_facts,
                successful_checks=successful_checks,
            )

        self.session.end_task()
        self.session.save()
        self._log_task_metrics(
            iterations=iteration,
            verifications=successful_checks,
            task_tokens=self._usage_tokens(self.session.total_usage) - started_tokens,
        )
        return LoopResult(
            iterations_used=iteration,
            consecutive_errors=progress.consecutive_errors,
            work_state_updates=work_state_updates,
            files_changed=files_changed_this_run,
            new_work_state_facts=new_work_state_facts,
            successful_checks=successful_checks,
            task_cost=self.session.total_usage.cost - start_cost,
            completed=True,
            final_text=final_text,
            changed_paths=tuple(sorted(verification.changed_paths)),
            verification_required=verification_required,
            verification_passed=verification.verification_passed,
        )

    async def _report_nested_usage(self, usage: Usage) -> None:
        """Учесть usage LLM-вызова, выполненного внутри инструмента."""
        self.session.add_usage(usage)
        await _maybe_await(self.events.on_usage, usage)

    @staticmethod
    def _usage_tokens(usage: Usage) -> int:
        return _usage_tokens(usage)

    def _log_task_metrics(
        self, *, iterations: int, verifications: int, task_tokens: int
    ) -> None:
        log_task_metrics(
            self.session,
            iterations=iterations,
            verifications=verifications,
            task_tokens=task_tokens,
        )

    async def _emit_tool_result(
        self, tc: ToolCall, outcome: ToolExecutionResult
    ) -> None:
        if self.events.on_tool_status is not None:
            await _maybe_await(
                self.events.on_tool_status, tc, outcome.status, outcome.exit_code
            )
        else:
            await _maybe_await(self.events.on_tool_result, tc, outcome.output)

    async def _handle_tool_call(
        self, tc: ToolCall, *, emit_result: bool = True
    ) -> tuple[ToolExecutionResult, str | None]:
        started_at = time.monotonic()
        await _maybe_await(self.events.on_tool_call, tc)

        tool = self.registry.get(tc.name)
        if tc.argument_error:
            outcome = ToolExecutionResult(
                f"Ошибка: {tc.argument_error}", ToolStatus.ERROR
            )
        elif tool is None:
            outcome = ToolExecutionResult(
                f"Ошибка: инструмент '{tc.name}' не найден",
                ToolStatus.ERROR,
            )
        elif tool.needs_approval(tc.arguments) and not self.yolo:
            if await self.events.request_approval(tc):
                outcome = await self._execute_tool(tc, tool)
            else:
                outcome = ToolExecutionResult(
                    "Отклонено пользователем", ToolStatus.REJECTED
                )
        else:
            outcome = await self._execute_tool(tc, tool)

        command_fingerprint = None
        if tc.name == "run_command":
            command = tc.arguments.get("command")
            if isinstance(command, str):
                safe_command = mask_secrets(command)
                command_fingerprint = hashlib.sha256(
                    safe_command.encode("utf-8", errors="replace")
                ).hexdigest()[:16]

        duration_ms = round((time.monotonic() - started_at) * 1000, 3)
        self.session.record_tool_call(
            tc.name,
            duration_ms=duration_ms,
            error=getattr(outcome.status, "value", "") == ToolStatus.ERROR.value,
        )
        logger.info(
            "tool_call timestamp_ns=%d session_id=%s call_id=%s tool=%s "
            "status=%s exit_code=%s duration_ms=%d changed_paths=%s "
            "possible_mutation=%s command_fingerprint=%s",
            time.time_ns(),
            self.session.id,
            tc.id,
            tc.name,
            getattr(outcome.status, "value", str(outcome.status)),
            outcome.exit_code,
            round(duration_ms),
            tuple(getattr(outcome, "changed_paths", ())),
            bool(getattr(outcome, "possible_mutation", False)),
            command_fingerprint or "-",
        )

        read_file_path = None
        if tc.name == "read_file" and outcome.status not in (
            ToolStatus.ERROR,
            ToolStatus.REJECTED,
        ):
            path = str(tc.arguments.get("path") or "").strip()
            if path:
                read_file_path = path
                digest = make_read_digest(path, outcome.output)
                if digest:
                    is_new = path not in self.session.read_paths
                    self.session.read_paths[path] = digest
                    if is_new:
                        self._new_files_read_this_iter += 1  # <--- ИНКРЕМЕНТ

        full_result_available = self._append_tool_result(
            tc, outcome.output, save=emit_result, outcome=outcome
        )
        if emit_result:
            await self._emit_tool_result(tc, outcome)

        if not full_result_available:
            outcome = _replace_tool_outcome(
                outcome,
                read_fragments=(),
                discovery_facts=(),
                full_result_available=False,
            )

        return outcome, read_file_path

    async def _execute_tool(self, tc: ToolCall, tool: Any) -> ToolExecutionResult:
        ctx = ToolContext(
            workspace=self.session.workspace,
            project_aliases=_discover_readonly_projects(),
            yolo=self.yolo,
            session_id=self.session.id,
            work_state=self._work_state_handle(),
            read_paths=self.session.read_paths,
            model=self.session.model,
            on_usage=self._report_nested_usage,
            task_id=str(self.session.task_state.get("id", "")),
            history_messages=(
                tuple(self.session.messages) if tc.name == "search_history" else None
            ),
        )
        return await execute_tool(tc, tool, ctx)

    def _fit_tool_result(self, tc: ToolCall, result: str) -> str:
        return fit_tool_result(tc, result)

    def _tool_result_trust(self, tc: ToolCall) -> tuple[str, str]:
        return tool_result_trust(tc)

    def _wrap_tool_result(self, tc: ToolCall, result: str) -> str:
        return wrap_tool_result(tc, result)

    def _append_tool_result(
        self,
        tc: ToolCall,
        result: str,
        *,
        save: bool = True,
        outcome: ToolExecutionResult | None = None,
    ) -> bool:
        return append_tool_result(self.session, tc, result, save=save, outcome=outcome)

    async def _emit_reasoning(self, msg: Any) -> None:
        """Показать рассуждения модели, если провайдер их отдал.

        RouterAI кладёт chain-of-thought в message.model_extra["reasoning"]
        (probe 2026-11-22); client.py уже переносит их в
        AssistantMessage.reasoning. Колбэк необязательный: в CLI рассуждения
        не нужны, в Telegram рендерятся свёрнутым <blockquote expandable>.
        """
        # getattr: on_reasoning появился позже остальных колбэков, а внешние
        # реализации LoopEvents (тестовые _NullEvents) его не знают.
        callback = getattr(self.events, "on_reasoning", None)
        if callback is None:
            return
        reasoning = getattr(msg, "reasoning", "") or ""
        if reasoning.strip():
            await _maybe_await(callback, reasoning)

    def _work_state_handle(self) -> WorkStateHandle:
        """Узкий handle над живым session.work_state (не копия).

        Создаётся на месте — обёртка дешёвая, а ссылка на живой dict
        гарантирует, что tool и system prompt видят один и тот же state.
        """
        return WorkStateHandle(self.session.work_state)

    def _refresh_system_prompt(self) -> None:
        # Стабильный system зависит от workspace и проектных правил.
        # Пересобираем лишь при смене ключа (AGENTS.md читается с диска
        # внутри system_prompt — не делаем это каждую итерацию).
        project_aliases = _discover_readonly_projects()
        readonly = tuple(sorted(project_aliases.items()))
        # AGENTS.md читается с диска внутри system_prompt: включаем (mtime,size)
        # в ключ, чтобы правка правил проекта подхватывалась без рестарта.
        agents_md = agents_md_signature(self.session.workspace)
        key = (
            self.session.workspace,
            readonly,
            agents_md,
        )
        if (
            key == self._system_key
            and self.session.messages
            and self.session.messages[0].get("role") == "system"
        ):
            return
        prompt = build_system_prompt(self.session.workspace)
        if readonly:
            sources = "\\n".join(f"- @{alias} → {path}" for alias, path in readonly)
            prompt += (
                "\\n\\n## Дополнительные проекты (только чтение)\\n"
                f"{sources}\\n"
                "Для чтения используй @alias/путь через read_file, read_files, "
                "list_files или search. Не используй run_command для доступа "
                "к этим проектам. Записывать и запускать проверки можно только "
                "в основном workspace."
            )
        self._system_key = key
        if (
            not self.session.messages
            or self.session.messages[0].get("role") != "system"
        ):
            self.session.messages.insert(0, {"role": "system", "content": prompt})
        else:
            self.session.messages[0] = {"role": "system", "content": prompt}

    def _request_payload(self) -> tuple[list[dict[str, Any]], int | None]:
        """Собрать запрос из сохранённой истории без изменяемого хвоста.

        Снимок контекста добавляется и сохраняется один раз при старте хода.
        Следующие итерации только дополняют историю, поэтому предыдущий
        запрос остаётся точным префиксом следующего.
        """
        # Уплотняем только копию для запроса. Полная история остаётся
        # доступна компрессии и экспорту сессии.
        history = project_history(
            self.session.messages,
            tool_result_meta=self.session.tool_result_meta,
        )
        # Вся история запроса теперь стабильна: в том числе снимок контекста.
        return history, len(history)

    def _request_messages(self) -> list[dict[str, Any]]:
        """Сообщения запроса без метаданных кэша (см. _request_payload)."""
        return self._request_payload()[0]


def _build_user_content(task: str, images: list | None) -> str | list[dict[str, Any]]:
    """Собрать content для user-сообщения.

    Если images нет — просто текст. Если есть — multimodal блоки:
    [{"type":"text","text":task}, {"type":"image_url","image_url":{"url":"data:..."}}]
    """
    if not images:
        return task
    blocks: list[dict[str, Any]] = [{"type": "text", "text": task}]
    for path in images:
        if isinstance(path, ImageAttachment):
            blocks.append({"type": "image_url", "image_url": {"url": path.url}})
            continue
        try:
            raw = Path(path).read_bytes()
        except OSError as e:
            logger.warning("Не удалось прочитать изображение %s: %s", path, e)
            continue
        mime, _ = mimetypes.guess_type(str(path))
        mime = mime or "image/jpeg"
        b64 = base64.b64encode(raw).decode("ascii")
        blocks.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
        )
    return blocks


def _sandbox_check_passed(tc: object, outcome: object) -> bool:
    """agent_coder_check (pytest/ruff в bwrap) — такая же проверка, как run_checks."""
    args = getattr(tc, "arguments", None)
    return (
        getattr(tc, "name", "") == "agent_coder_check"
        and isinstance(args, dict)
        and args.get("check") in ("pytest", "ruff")
        and getattr(outcome, "status", None) == ToolStatus.SUCCESS_NO_CHANGE
        and getattr(outcome, "exit_code", None) == 0
        and not getattr(outcome, "changed_paths", ())
    )
