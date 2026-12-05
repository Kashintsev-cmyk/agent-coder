"""Агентный цикл: LLM → tool_call → выполнить → результат → LLM."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import logging
import mimetypes
import os
import re
import shlex
import stat
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from openai import APIConnectionError, APITimeoutError, RateLimitError

from agent_coder.agent import compression, history_archive, tool_extract
from agent_coder.agent.cache_guard import CacheGuard
from agent_coder.agent.prompts import Mode, system_prompt, volatile_block
from agent_coder.agent.session import Session
from agent_coder.agent.work_state import WorkStateHandle, make_read_digest
from agent_coder.config import config
from agent_coder.llm.client import LLMClient
from agent_coder.llm.router import RouterState, router
from agent_coder.llm.types import LLMError, ToolCall, Usage
from agent_coder.log_safety import mask_secrets
from agent_coder.tools.registry import (
    ToolContext,
    ToolExecutionResult,
    ToolRegistry,
    ToolStatus,
    normalize_tool_result,
)

logger = logging.getLogger(__name__)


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


@dataclass
class LoopResult:
    """Итог одного запуска agent-loop."""

    iterations_used: int = 0
    limit_reached: bool = False  # вышли по max_iter
    watchdog_triggered: bool = False  # вышли по MAX_CONSECUTIVE_ERRORS
    consecutive_errors: int = 0  # сколько ошибок было подряд на выходе
    cost_limit_reached: bool = False  # вышли по MAX_COST_PER_TASK/SESSION
    cache_guard_tripped: bool = False  # вышли: кеш провайдера пропал (CacheGuard)
    no_progress: bool = False  # вышли по MAX_ITERATIONS_NO_PROGRESS
    provider_error: bool = False  # LLM-провайдер недоступен (не ротируем)
    tier_hint: bool = False  # flex может быть одной из причин временной ошибки
    work_state_updates: int = 0  # B9.1: сколько раз state реально менялся
    files_changed: bool = False  # было ли изменение файлов за этот запуск
    new_work_state_facts: bool = False  # появились ли новые факты за этот запуск
    successful_checks: int = 0  # успешные проверки за этот запуск
    error_message: str = ""  # текст для UI (cost/provider/no_progress)
    task_cost: float = 0.0  # потрачено на задачу (₽), для UI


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
# Замер на 115 живых сессиях: медиана 1.105, диапазон 0.31..1.85. Границы
# отсекают вырожденные значения: заниженный ratio → сжатие не успевает
# (риск 400 context-length), завышенный → лишние платные сжатия.
RATIO_FLOOR = 0.5
RATIO_CEIL = 2.0

# tools, у которых args содержат путь: новый путь = прогресс охвата,
# повтор = loop на перечитывании. Только read-only (мутации трекаются
# отдельно в ACT).
_READ_PATH_TOOLS: dict[str, str] = {
    "read_file": "path",
    # list_files читает args["path"] (см. tools/list_files.py: sub = args.get("path")),
    # а не "sub" — иначе ключ всегда list_files:. и прогресс не засчитывался
    # (loop в сессии 75f25748: 3x list_files sub=None → ложный watchdog).
    "list_files": "path",
    "search": "path",
}


def _read_path_key(tc: ToolCall) -> str | None:
    """Ключ «прочитанного пути» для read-only tool или None.

    Нормализуем: list_files без sub == list_files('.') — один и тот же
    корень, не новый прогресс (в сессии a1b0a44b было 3x agent/agent +
    3x '.' подряд — микро-loop, watchdog его пропускал).
    """
    arg_name = _READ_PATH_TOOLS.get(tc.name)
    if arg_name is None:
        return None
    raw = tc.arguments.get(arg_name)
    path = str(raw).strip() if raw else "."
    return f"{tc.name}:{path}"


def _read_path_keys(tc: ToolCall) -> list[str]:
    """Ключи прочитанных путей для вызова (read_files — по каждому пути).

    Ключ совпадает с read_file:<path>, поэтому повтор того же файла через
    read_file и read_files не считается новым прогрессом.
    """
    if tc.name == "read_files":
        raw = tc.arguments.get("paths")
        if not isinstance(raw, list):
            return []
        return [f"read_file:{str(p).strip()}" for p in raw if str(p).strip()]
    key = _read_path_key(tc)
    return [key] if key is not None else []


_WORKSPACE_SNAPSHOT_EXCLUDED = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)


def _workspace_snapshot(workspace: str | Path) -> dict[str, tuple[Any, ...]] | None:
    """Capture workspace entries; None means mutation detection was incomplete."""
    root = Path(workspace)
    if not root.is_dir():
        return None
    snapshot: dict[str, tuple[Any, ...]] = {}

    def raise_walk_error(error: OSError) -> None:
        raise error

    try:
        for current, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False, onerror=raise_walk_error
        ):
            current_path = Path(current)
            dirnames[:] = [
                name for name in dirnames if name not in _WORKSPACE_SNAPSHOT_EXCLUDED
            ]
            for name in dirnames + filenames:
                path = current_path / name
                relative = path.relative_to(root).as_posix()
                info = path.lstat()
                signature: tuple[Any, ...]
                if stat.S_ISLNK(info.st_mode):
                    signature = ("symlink", os.readlink(path))
                elif stat.S_ISDIR(info.st_mode):
                    continue
                elif stat.S_ISREG(info.st_mode):
                    digest = hashlib.sha256()
                    with path.open("rb") as file:
                        for chunk in iter(lambda: file.read(64 * 1024), b""):
                            digest.update(chunk)
                    signature = ("file", info.st_mode, digest.hexdigest())
                else:
                    signature = ("other", info.st_mode, info.st_rdev)
                snapshot[relative] = signature
    except OSError:
        logger.warning("Не удалось полностью снять снимок workspace %s", root)
        return None
    return snapshot


def _is_verification_command(command: str) -> bool:
    """Classify a complete test/lint command, never text inside another command."""
    if re.search(r"[;&|`$<>(){}\n]", command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens:
        return False

    executable = Path(tokens[0]).name.lower()
    args = [token.lower() for token in tokens[1:]]
    if executable in {"pytest", "py.test", "tox", "nox"}:
        return not args or args[0] not in {"--help", "-h", "--version", "-V"}
    if executable == "ruff":
        if args[:1] == ["check"]:
            return True
        return args[:2] == ["format", "--check"] or (
            args[:1] == ["format"] and "--check" in args[1:]
        )
    if executable in {"mypy", "bandit"}:
        return bool(args) and args[0] not in {"--version", "-V", "--help", "-h"}
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable):
        return (
            len(args) >= 2
            and args[0] == "-m"
            and args[1] in {"pytest", "unittest", "compileall", "py_compile"}
        )
    if executable in {"make", "gmake"}:
        return any(arg in {"test", "lint"} for arg in args)
    if executable == "cargo":
        return bool(args and args[0] == "test")
    if executable == "go":
        return bool(args and args[0] == "test")
    if executable in {"npm", "pnpm", "yarn"}:
        return bool(args and (args[0] == "test" or args[:2] == ["run", "test"]))
    return False


def _explicit_verification_criterion(request: str) -> str | None:
    """Return a command explicitly declared as the task's verification criterion."""
    match = re.search(
        r"(?:критерий(?:\s+проверки)?|verification\s+criterion)\s*[:—-]\s*([^\n]+)",
        request,
        re.IGNORECASE,
    )
    if not match:
        return None
    return match.group(1).strip().strip("`'\"")


def _is_verification_call(tc: ToolCall, request: str) -> bool:
    """Recognize run_checks, known check commands, or an exact user criterion."""
    if tc.name == "run_checks":
        return True
    if tc.name != "run_command":
        return False
    command = str(tc.arguments.get("command") or "").strip()
    if _is_verification_command(command):
        return True
    criterion = _explicit_verification_criterion(request)
    if not criterion or command != criterion:
        return False
    if re.search(r"[;&|`$<>(){}\n]", command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return bool(tokens and Path(tokens[0]).name.lower() != "echo")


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
        # Состояние fallback-роутера на время одного run().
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
        self.session.save()
        start_cost = float(
            task_state.get("started_cost", self.session.total_usage.cost)
        )
        task_cost = self.session.total_usage.cost - start_cost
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
        changed_paths: set[str] = set(task_state.get("changed_paths", []))
        possible_mutation = bool(task_state.get("possible_mutation", False))
        files_changed_this_run = False
        new_work_state_facts = False
        successful_checks = 0
        verification_passed = bool(task_state.get("verification_passed", False))
        verification_reminder_sent = bool(
            task_state.get("verification_reminder_sent", False)
        )
        watchdog = task_state.setdefault("watchdog", {})
        iterations_since_progress = int(watchdog.get("iterations_since_progress", 0))
        consecutive_read_only_iterations = int(
            watchdog.get("consecutive_read_only_iterations", 0)
        )
        consecutive_errors = int(watchdog.get("consecutive_errors", 0))
        prev_call_sig: str | None = watchdog.get("prev_call_sig")
        identical_streak = int(watchdog.get("identical_streak", 0))
        # Сохраняем охват чтения вместе с watchdog, чтобы продолжение не
        # превращало уже прочитанные пути в новый прогресс.
        seen_paths: set[str] = set(watchdog.get("seen_paths", []))

        def persist_watchdog() -> None:
            watchdog.update(
                {
                    "iterations_since_progress": iterations_since_progress,
                    "consecutive_read_only_iterations": consecutive_read_only_iterations,
                    "consecutive_errors": consecutive_errors,
                    "prev_call_sig": prev_call_sig,
                    "identical_streak": identical_streak,
                    "seen_paths": sorted(seen_paths),
                }
            )
            task_state["watchdog"] = watchdog
            task_state["changed_paths"] = sorted(changed_paths)
            task_state["possible_mutation"] = possible_mutation
            task_state["verification_passed"] = verification_passed
            task_state["verification_reminder_sent"] = verification_reminder_sent

        # Длина messages ПЕРЕД прошлым client.chat (без ответа и tool-результатов).
        # Нужна для pre-check: после запроса добавились assistant + tool-результаты,
        # которых LLM не видел. Их оценка + last_input_tokens = effective size
        # следующего запроса (Cline-паттерн max(estimate, actual)).
        last_llm_messages_len = 0

        self._refresh_system_prompt()
        content = _build_user_content(task, images)
        self.session.add_message({"role": "user", "content": content})
        self.session.save()

        # Оценка размера задачи: роутер пропускает модели, в которые она
        # не влезает по контексту (защита от обрезки больших diff'ов).
        self._router_state.input_tokens = compression.estimate_tokens(
            self.session.messages
        )

        # Роутер: если модель не выбрана вручную и MODEL_ROUTER_ENABLED —
        # resolve берёт recommended для режима (если влезает), иначе первую
        # влезающую из MODEL_IDS. Ручной выбор не перекрываем.
        #
        # B1: recommended-логика перенесена в router.resolve, чтобы не
        # дублировать выбор модели между loop и адаптерами (AGENTS.md).
        if not self.session.model_manual and config.MODEL_ROUTER_ENABLED:
            routed = router.resolve(
                self.session.mode.value,
                input_tokens=self._router_state.input_tokens,
            )
            if routed and routed != self.session.model:
                logger.info(
                    "Роутер: %s → %s (режим %s, ~%d токенов)",
                    self.session.model,
                    routed,
                    self.session.mode.value,
                    self._router_state.input_tokens,
                )
                self.session.model = routed

        max_iter = {
            Mode.PLAN: config.MAX_ITERATIONS_PLAN,
            Mode.ACT: config.MAX_ITERATIONS_ACT,
            Mode.AUDIT: config.MAX_ITERATIONS_AUDIT,
        }.get(self.session.mode, config.MAX_ITERATIONS)

        soft = compression.soft_limit(self.session)
        # B9.1: число новых уникальных read_file путей в AUDIT после
        # последнего фактического изменения work_state. Напоминания идут
        # на порогах 5, 10, ... файлов.
        audit_files_since_ws_update: set[str] = set()
        next_audit_reminder_at = 5
        # Общий счётчик «сколько раз state реально менялся» (метрика).
        work_state_updates = 0

        for iteration in range(1, max_iter + 1):
            logger.debug("Итерация %d", iteration)
            fixed = self.session.sanitize_tool_calls()
            if fixed:
                logger.warning("Восстановлено %d dangling tool_calls", fixed)
                self.session.save()
            # Сжатие истории. Cline-паттерн: учитываем не только last_input_tokens
            # (факт прошлого запроса), но и сообщения, добавленные ПОСЛЕ него
            # (assistant + tool-результаты текущей итерации). Иначе current
            # request мог упереться в контекст: last=58000 < soft=60000, но
            # 5 tool-результатов по 4096 симв. добавили ~5000 токенов.
            # Страховка `last > soft` — на случай продолжения старой сессии,
            # где новые сообщения ещё не появились.
            #
            # Единицы: last_input_tokens — факт провайдера, delta_tokens —
            # эвристика estimate_tokens (кириллица/2 + латиница/4). Складывать
            # их напрямую нельзя: на 115 живых сессиях отношение
            # провайдер/эвристика разошлось в 0.31..1.85 раза. Дельту приводим
            # к шкале провайдера коэффициентом, измеренным на прошлом запросе
            # (last_input_tokens / last_estimate_tokens). Пока факта нет
            # (новая сессия, сразу после compress) — коэффициент 1.0, т.е.
            # прежнее поведение.
            new_msgs = self.session.messages[last_llm_messages_len:]
            delta_estimate = compression.estimate_tokens(new_msgs) if new_msgs else 0
            ratio = 1.0
            if (
                self.session.last_input_tokens > 0
                and self.session.last_estimate_tokens > 0
            ):
                ratio = (
                    self.session.last_input_tokens / self.session.last_estimate_tokens
                )
                ratio = min(max(ratio, RATIO_FLOOR), RATIO_CEIL)
            delta_tokens = round(delta_estimate * ratio)
            # Первая итерация нового прогона: last_llm_messages_len=0, поэтому
            # new_msgs — ВСЯ история, которую last_input_tokens уже измерил.
            # Прибавлять её эвристику к факту нельзя — двойной счёт: при
            # ratio 1.85 effective удваивался и compress срабатывал вдвое
            # раньше порога (сессия 5c0c230d: last=65667 + delta 66420 =
            # 132087 при soft=90000, реальный контекст ~66k).
            # Берём max(факт, оценка всей истории в шкале провайдера):
            # оценка покрывает хвост, добавившийся после прошлого запроса.
            if last_llm_messages_len == 0 and self.session.last_input_tokens > 0:
                whole = compression.estimate_tokens(self.session.messages)
                effective_tokens = max(
                    self.session.last_input_tokens, round(whole * ratio)
                )
            else:
                effective_tokens = self.session.last_input_tokens + delta_tokens
            if effective_tokens > soft or self.session.last_input_tokens > soft:
                logger.debug(
                    "compress check: last=%d delta=%d (est=%d ratio=%.2f) "
                    "effective=%d soft=%d",
                    self.session.last_input_tokens,
                    delta_tokens,
                    delta_estimate,
                    ratio,
                    effective_tokens,
                    soft,
                )
                comp = await compression.compress(self.session, self.client)
                if comp is not None:
                    # Префикс истории законно изменился — старые наблюдения
                    # кеша больше не сравнимы с новыми запросами.
                    self._cache_guard.reset()
                    self.session.save()
                    # После compress messages изменились — пересчитать
                    # last_llm_messages_len (новые сообщения = всё после
                    # сжатия, а не то, что было до него).
                    last_llm_messages_len = len(self.session.messages)
                    # После compress история чтений выброшена из messages:
                    # модель не помнит, что читала (read_paths в промте —
                    # подсказка, но не гарантия). Перечитывание после
                    # сжатия — легитимно, не наказываем watchdog'ом.
                    seen_paths.clear()
                    if self.events.on_compression is not None:
                        await _maybe_await(self.events.on_compression, comp)

            # Пересобрать system prompt: work_state мог измениться
            # (update_work_state в прошлой итерации) — модель должна видеть
            # актуальные факты, иначе смысл structured memory теряется.
            self._refresh_system_prompt()

            # B9.1: reminder только в AUDIT, по числу новых уникальных
            # read_file-путей с последнего фактического изменения work_state.
            # Вызовы из одного ответа модели учитываются все при обработке
            # tool_calls ниже; повторы не увеличивают набор.
            if (
                self.session.mode == Mode.AUDIT
                and len(audit_files_since_ws_update) >= next_audit_reminder_at
            ):
                self._inject_work_state_reminder(len(audit_files_since_ws_update))
                next_audit_reminder_at += 5

            # Запомнить длину messages ПЕРЕД запросом: на следующей итерации
            # messages[last_llm_messages_len:] — то, чего LLM ещё не видел
            # (assistant + tool-результаты). Для pre-check сжатия.
            last_llm_messages_len = len(self.session.messages)
            # Эвристика по ровно той истории, которую увидит провайдер.
            # Оценку снимаем на итерации N и сверяем с usage на итерации N —
            # получается коэффициент перевода эвристики в реальные токены.
            sent_estimate_tokens = compression.estimate_tokens(self.session.messages)

            request_messages, stable_count = self._request_payload()
            try:
                response = await self.client.chat(
                    messages=request_messages,
                    model=self.session.model,
                    tools=self.registry.openai_schemas(self.session.mode),
                    reasoning_effort=self.session.reasoning_effort,
                    service_tier=self.session.service_tier or config.SERVICE_TIER,
                    verbosity=self.session.verbosity or None,
                    temperature=config.TEMPERATURE,
                    session_id=self.session.id,
                    stable_count=stable_count,
                    source="loop",
                )
            except LLMError as e:
                # Доменная ошибка LLM-слоя (402 и т.п.) — не retryable,
                # ротация моделей не поможет (денег нет у провайдера).
                logger.warning("LLMError (retryable=%s): %s", e.retryable, e)
                self.session.save()
                if not e.retryable:
                    await _maybe_await(self.events.on_error, str(e))
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=consecutive_errors,
                    provider_error=True,
                    error_message=str(e),
                    task_cost=self.session.total_usage.cost - start_cost,
                )
            except Exception as e:
                # 429/timeout/сеть после client._with_retry (retry той же
                # модели исчерпан) — ОСТАНАВЛИВАЕМСЯ, не ротируем. Ротация
                # при loop'е множила расход: каждая итерация × 3 модели.
                # Сессия сохранена — пользователь продолжит кнопкой.
                msg_text = (
                    f"Ошибка запроса к LLM ({type(e).__name__}: {e}). "
                    "Сессия сохранена; задачу можно продолжить вручную."
                )
                tier_hint = (
                    self.session.service_tier or config.SERVICE_TIER
                ) == "flex" and (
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
                    consecutive_errors=consecutive_errors,
                    provider_error=True,
                    tier_hint=tier_hint,
                    error_message=msg_text,
                    task_cost=self.session.total_usage.cost - start_cost,
                )

            self.session.add_usage(response.usage)
            await _maybe_await(self.events.on_usage, response.usage)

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
                    consecutive_errors=consecutive_errors,
                    cache_guard_tripped=True,
                    error_message=msg,
                    task_cost=self.session.total_usage.cost - start_cost,
                    work_state_updates=work_state_updates,
                )

            # Бюджет: жёсткий потолок трат (задача и сессия). Ловит любое
            # сжигание — loop на чтении, длинный аудит с автопродолжениями.
            task_cost = self.session.total_usage.cost - start_cost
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
                    consecutive_errors=consecutive_errors,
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
                    consecutive_errors=consecutive_errors,
                    cost_limit_reached=True,
                    error_message=msg,
                    task_cost=task_cost,
                    work_state_updates=work_state_updates,
                )

            # B5.1: собираем статистику для будущего сжатия истории.
            self.session.last_input_tokens = response.usage.input_tokens
            # Та же история, что ушла в запрос, — в эвристике. Отношение
            # этих двух чисел калибрует delta_tokens (см. compress-check).
            if response.usage.input_tokens > 0:
                self.session.last_estimate_tokens = (
                    sent_estimate_tokens or response.usage.input_tokens
                )

            assistant_msg = response.message
            await self._emit_reasoning(assistant_msg)
            # Ответ с tool calls — промежуточный прогресс. Ответ без них
            # пока не показываем: ACT ещё должен пройти verification guard.
            if assistant_msg.content and assistant_msg.tool_calls:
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
                    self.session.mode == Mode.ACT
                    and (changed_paths or possible_mutation)
                    and not verification_passed
                ):
                    paths_text = ", ".join(sorted(changed_paths)) or (
                        "возможная мутация (пути определить не удалось)"
                    )
                    if verification_reminder_sent:
                        msg = (
                            f"Изменённые файлы не проверены: {paths_text}. "
                            "Задача оставлена активной — запусти проверку и продолжи."
                        )
                        await _maybe_await(self.events.on_error, msg)
                        task_state["changed_paths"] = sorted(changed_paths)
                        task_state["possible_mutation"] = possible_mutation
                        task_state["verification_passed"] = False
                        self.session.save()
                        return LoopResult(
                            iterations_used=iteration,
                            no_progress=True,
                            error_message=msg,
                            task_cost=self.session.total_usage.cost - start_cost,
                            work_state_updates=work_state_updates,
                        )
                    task_state["possible_mutation"] = possible_mutation
                    self.session.add_message(
                        {
                            "role": "user",
                            "content": (
                                "[ПРОВЕРКА ИЗМЕНЕНИЙ] Ты изменил файлы: "
                                f"{paths_text}. Перед завершением запусти тесты/линтер "
                                "(например, run_checks) или явно указанный пользователем "
                                "критерий проверки. Если проверка не проходит — исправь "
                                "проблему и проверь повторно."
                            ),
                        }
                    )
                    verification_reminder_sent = True
                    task_state["changed_paths"] = sorted(changed_paths)
                    task_state["verification_passed"] = False
                    task_state["verification_reminder_sent"] = True
                    self.session.save()
                    continue
                if assistant_msg.content:
                    await _maybe_await(
                        self.events.on_assistant_text, assistant_msg.content
                    )
                self.session.save()
                break  # B9.1: post-audit guard проверяется после for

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
            act_read_only_iteration = self.session.mode == Mode.ACT and bool(
                assistant_msg.tool_calls
            )
            act_changed = False
            tool_statuses: list[ToolStatus] = []
            for tc in assistant_msg.tool_calls:
                tool = self.registry.get(tc.name)
                if tool is None or not getattr(tool, "read_only", False):
                    act_read_only_iteration = False
                ws_before_tool = json.dumps(
                    self.session.work_state, sort_keys=True, ensure_ascii=False
                )
                tool_outcome, read_file_path = await self._handle_tool_call(tc)
                tool_statuses.append(tool_outcome.status)
                tool_results.append(str(self.session.messages[-1].get("content") or ""))
                ws_changed_by_tool = (
                    json.dumps(
                        self.session.work_state, sort_keys=True, ensure_ascii=False
                    )
                    != ws_before_tool
                )
                if ws_changed_by_tool and self.session.mode == Mode.AUDIT:
                    audit_files_since_ws_update.clear()
                    next_audit_reminder_at = 5
                if self.session.mode == Mode.AUDIT and read_file_path is not None:
                    audit_files_since_ws_update.add(Path(read_file_path).as_posix())
                read_succeeded = tool_outcome.status not in (
                    ToolStatus.ERROR,
                    ToolStatus.REJECTED,
                )
                if not read_succeeded:
                    act_read_only_iteration = False
                if (
                    read_succeeded
                    and self.session.mode == Mode.AUDIT
                    and tc.name == "read_files"
                ):
                    for key in _read_path_keys(tc):
                        audit_files_since_ws_update.add(
                            Path(key.removeprefix("read_file:")).as_posix()
                        )
                # Новый путь означает новый охват и в ACT тоже; повторное чтение
                # того же пути не продвигает цикл.
                if read_succeeded:
                    for path_key in _read_path_keys(tc):
                        if path_key not in seen_paths:
                            seen_paths.add(path_key)
                            progress_made = True
                # Коммит меняет Git-историю, но не содержимое проверенных файлов.
                # Он является прогрессом, однако не должен сбрасывать verification.
                is_workspace_change = (
                    tc.name != "git_commit"
                    or bool(tool_outcome.changed_paths)
                    or tool_outcome.possible_mutation
                )
                if (
                    self.session.mode == Mode.ACT
                    and tc.name == "git_commit"
                    and tool_outcome.status == ToolStatus.SUCCESS_CHANGED
                ):
                    progress_made = True
                # Изменение workspace в ACT требует проверки перед завершением.
                if (
                    self.session.mode == Mode.ACT
                    and is_workspace_change
                    and tool_outcome.status == ToolStatus.SUCCESS_CHANGED
                ):
                    progress_made = True
                    act_changed = True
                    files_changed_this_run = True
                if (
                    self.session.mode == Mode.ACT
                    and is_workspace_change
                    and (tool_outcome.changed_paths or tool_outcome.possible_mutation)
                ):
                    progress_made = True
                    act_changed = True
                    files_changed_this_run = True
                    changed_paths.update(tool_outcome.changed_paths)
                    possible_mutation |= tool_outcome.possible_mutation or (
                        tool_outcome.status == ToolStatus.SUCCESS_CHANGED
                        and not tool_outcome.changed_paths
                    )
                    verification_passed = False
                    verification_reminder_sent = False
                check_succeeded = (
                    self.session.mode == Mode.ACT
                    and _is_verification_call(tc, str(task_state.get("request", task)))
                    and tool_outcome.status
                    in (ToolStatus.SUCCESS_NO_CHANGE, ToolStatus.SUCCESS_EFFECT_UNKNOWN)
                    and (
                        (tc.name == "run_command" and tool_outcome.exit_code == 0)
                        or (
                            tc.name == "run_checks"
                            and tool_outcome.exit_code in (None, 0)
                        )
                    )
                )
                if check_succeeded:
                    successful_checks += 1
                if (changed_paths or possible_mutation) and check_succeeded:
                    verification_passed = True
                    possible_mutation = False

                # Считаем ошибки каждого вызова, а не только последний
                # результат всего пакета tool_calls.
                if tool_outcome.status == ToolStatus.ERROR:
                    consecutive_errors += 1
                    last_error_content = tool_outcome.output
                else:
                    consecutive_errors = 0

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
            if self.session.mode == Mode.ACT:
                if act_changed or new_facts_this_iteration:
                    consecutive_read_only_iterations = 0
                elif act_read_only_iteration:
                    consecutive_read_only_iterations += 1

            # Детектор повторов: одинаковые tool_calls (имя + аргументы) и
            # результаты подряд N раз — цикл, независимо от изменения work_state.
            call_sig = tuple(
                (tc.name, json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False))
                for tc in assistant_msg.tool_calls
            )
            signature = json.dumps(
                [call_sig, tool_results], ensure_ascii=False, sort_keys=True
            )
            if signature == prev_call_sig:
                identical_streak += 1
            else:
                identical_streak = 1
            prev_call_sig = signature
            persist_watchdog()
            if identical_streak >= config.MAX_IDENTICAL_CALLS:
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
                    f"Нет прогресса: {identical_streak} раза подряд повторяются инструменты "
                    f"{tool_names} (результат: {result_summary}) — останавливаюсь, "
                    f"чтобы не зациклиться. Следующий шаг: {next_step}. Сессия сохранена."
                )
                await _maybe_await(self.events.on_error, msg)
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=consecutive_errors,
                    no_progress=True,
                    error_message=msg,
                    task_cost=self.session.total_usage.cost - start_cost,
                    work_state_updates=work_state_updates,
                )

            # Watchdog проверяется до общего лимита отсутствия прогресса.
            if consecutive_errors >= config.MAX_CONSECUTIVE_ERRORS:
                await _maybe_await(
                    self.events.on_error,
                    f"⚠️ {consecutive_errors} ошибок подряд — останавливаюсь, "
                    f"чтобы не зациклиться. Последняя: {last_error_content[:150]}",
                )
                persist_watchdog()
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    watchdog_triggered=True,
                    consecutive_errors=consecutive_errors,
                    work_state_updates=work_state_updates,
                )

            if (
                self.session.mode == Mode.ACT
                and consecutive_read_only_iterations
                > config.MAX_READ_ONLY_ITERATIONS_ACT
            ):
                msg = (
                    f"Нет подтверждённого прогресса: {consecutive_read_only_iterations} "
                    f"итераций только с чтением подряд — останавливаюсь. "
                    f"Сессия сохранена — уточни задачу или продолжи."
                )
                await _maybe_await(self.events.on_error, msg)
                persist_watchdog()
                self.session.save()
                return LoopResult(
                    iterations_used=iteration,
                    consecutive_errors=consecutive_errors,
                    no_progress=True,
                    error_message=msg,
                    task_cost=self.session.total_usage.cost - start_cost,
                    work_state_updates=work_state_updates,
                )

            if progress_made:
                iterations_since_progress = 0
            elif self.session.mode == Mode.ACT and act_read_only_iteration:
                # Чтение в ACT не продвигает общие часы прогресса; его
                # последовательность ограничивается отдельным watchdog ниже.
                pass
            else:
                iterations_since_progress += 1
                if iterations_since_progress >= config.MAX_ITERATIONS_NO_PROGRESS:
                    msg = (
                        f"Нет прогресса {iterations_since_progress} итераций "
                        f"подряд (только чтение, work_state не менялся) — "
                        f"останавливаюсь, чтобы не зациклиться. "
                        f"Сессия сохранена — уточни задачу или продолжи."
                    )
                    await _maybe_await(self.events.on_error, msg)
                    persist_watchdog()
                    self.session.save()
                    return LoopResult(
                        iterations_used=iteration,
                        consecutive_errors=consecutive_errors,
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
            return LoopResult(
                iterations_used=max_iter,
                limit_reached=True,
                consecutive_errors=consecutive_errors,
                work_state_updates=work_state_updates,
                files_changed=files_changed_this_run,
                new_work_state_facts=new_work_state_facts,
                successful_checks=successful_checks,
            )

        # B9.1: post-audit guard — только AUDIT, только если findings пуст,
        # только если были read_file. Одна принудительная итерация
        # «запиши findings, не читай». Возвращает (work_state_inc, LoopResult|None).
        ws_inc, guard_result = await self._post_audit_guard(
            start_cost=start_cost,
            iteration=iteration,
            consecutive_errors=consecutive_errors,
        )
        work_state_updates += ws_inc
        if guard_result is not None:
            return guard_result

        self.session.end_task()
        self.session.save()
        return LoopResult(
            iterations_used=iteration,
            consecutive_errors=consecutive_errors,
            work_state_updates=work_state_updates,
        )

    async def _report_nested_usage(self, usage: Usage) -> None:
        """Учесть usage LLM-вызова, выполненного внутри инструмента."""
        self.session.add_usage(usage)
        await _maybe_await(self.events.on_usage, usage)

    async def _handle_tool_call(
        self, tc: ToolCall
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
        elif not self.registry.is_call_allowed(self.session.mode, tool, tc.arguments):
            mode_name = self.session.mode.value
            output = (
                f"Ошибка: инструмент '{tc.name}' недоступен в {mode_name}-режиме "
                f"с такими аргументами. "
                f"{'В Plan/Audit разрешены только read-only команды.' if mode_name in ('plan', 'audit') else ''}"
            )
            outcome = ToolExecutionResult(output, ToolStatus.REJECTED)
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
            round((time.monotonic() - started_at) * 1000),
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
                    self.session.read_paths[path] = digest

        self._append_tool_result(tc, outcome.output)
        await _maybe_await(self.events.on_tool_result, tc, outcome.output)
        return outcome, read_file_path

    async def _execute_tool(self, tc: ToolCall, tool: Any) -> ToolExecutionResult:
        ctx = ToolContext(
            workspace=self.session.workspace,
            audit_scopes=self.session.audit_scopes or None,
            readonly_projects=self.session.readonly_projects,
            mode=self.session.mode,
            yolo=self.yolo,
            session_id=self.session.id,
            work_state=self._work_state_handle(),
            read_paths=self.session.read_paths,
            model=self.session.model,
            on_usage=self._report_nested_usage,
        )
        safe_read_only_command = False
        if tc.name == "run_command":
            is_safe_call = getattr(tool, "is_safe_call", None)
            if callable(is_safe_call):
                try:
                    safe_read_only_command = bool(is_safe_call(tc.arguments))
                except Exception:
                    # Ошибка классификатора — сохраняем осторожный snapshot.
                    safe_read_only_command = False

        observe_workspace = self.session.mode == Mode.ACT and (
            tc.name == "git_commit"
            or (tc.name == "run_command" and not safe_read_only_command)
        )
        before = _workspace_snapshot(ctx.workspace) if observe_workspace else None
        try:
            raw = await tool.executor(tc.arguments, ctx)
            outcome = normalize_tool_result(raw, tool=tool)
        except Exception as e:
            logger.exception("tool %s failed", tc.name)
            outcome = ToolExecutionResult(
                f"Ошибка выполнения инструмента: {e}", ToolStatus.ERROR
            )

        if not observe_workspace:
            return outcome
        after = _workspace_snapshot(ctx.workspace)

        # git_commit.changed_paths перечисляет staged-файлы, а не изменения,
        # сделанные самим commit. Для него учитываем только реальный snapshot diff.
        reported_paths = () if tc.name == "git_commit" else outcome.changed_paths
        if before is None or after is None:
            return replace(
                outcome,
                changed_paths=reported_paths,
                possible_mutation=True,
            )

        changed_paths = {
            path
            for path in before.keys() | after.keys()
            if before.get(path) != after.get(path)
        }
        actual_paths = tuple(sorted(set(reported_paths) | changed_paths))
        if actual_paths != outcome.changed_paths:
            return replace(outcome, changed_paths=actual_paths)
        return outcome

    def _append_tool_result(self, tc: ToolCall, result: str) -> None:
        """Полный результат — в архив, extracted — в messages, затем save.

        Полный текст уходит в history_archive (его ищет search_history),
        чтобы модель могла достать детали. В session.messages кладём
        детерминированно сжатую версию (см. tool_extract).

        save() внутри — чтобы error-path (tool is None, not allowed,
        rejected) тоже фиксировался на диске, а не только success.
        """
        full_msg = {"role": "tool", "tool_call_id": tc.id, "content": result}
        history_archive.append_messages(self.session.id, [full_msg])
        extracted = tool_extract.extract(
            tc.name, tc.arguments, result, tool_extract.DEFAULT_MAX_CHARS
        )
        self.session.add_message(
            {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": extracted,
            }
        )
        self.session.save()

    def _inject_work_state_reminder(self, new_files: int) -> None:
        """B9.1: напомнить AUDIT записать findings после новых чтений."""
        self.session.add_message(
            {
                "role": "user",
                "content": (
                    "[НАПОМИНАНИЕ B9.1] С прошлого изменения work_state ты прочитал "
                    f"{new_files} новых уникальных файлов через read_file. "
                    "Вызови update_work_state с findings СЕЙЧАС, до следующего "
                    "read_file. Если проблем не нашёл — запиши это в open_questions."
                ),
            }
        )

    async def _post_audit_guard(
        self,
        *,
        start_cost: float,
        iteration: int,
        consecutive_errors: int,
    ) -> tuple[int, LoopResult | None]:
        """B9.1: принудительная итерация «запиши findings, не читай».

        Триггер: AUDIT-loop завершился естественно (break), но
        work_state["findings"] пуст, а read_paths непуст. Добавляем
        user-reminder и один client.chat, ловим update_work_state.

        Возвращает (work_state_increment, terminal_LoopResult_или_None).
        increment = 1, если findings появились; иначе 0. LoopResult
        возвращается только при превышении бюджета задачи.
        """
        if self.session.mode != Mode.AUDIT:
            return 0, None
        ws = self.session.work_state or {}
        if ws.get("findings"):
            return 0, None
        # Модель уже явно зафиксировала итог («проблем не нашёл» → open_questions):
        # дополнительный запрос не нужен.
        if ws.get("open_questions"):
            return 0, None
        if not self.session.read_paths:
            return 0, None
        # Pre-check: не лезем, если бюджет уже на грани.
        if self.session.total_usage.cost - start_cost > config.MAX_COST_PER_TASK:
            return 0, None
        if self.session.total_usage.cost > config.MAX_COST_PER_SESSION:
            return 0, None

        self.session.add_message(
            {
                "role": "user",
                "content": (
                    "[ПРИНУДИТЕЛЬНО B9.1] Аудит завершён, но findings пуст, "
                    f"а ты прочитал файлов: {len(self.session.read_paths)}. "
                    "Вызови update_work_state с findings СЕЙЧАС. НЕ читай "
                    "файлы. Если проблем не нашёл — запиши это в "
                    "open_questions."
                ),
            }
        )
        self.session.save()

        ws_before = json.dumps(
            self.session.work_state, sort_keys=True, ensure_ascii=False
        )

        request_messages, stable_count = self._request_payload()
        try:
            response = await self.client.chat(
                messages=request_messages,
                model=self.session.model,
                tools=self.registry.openai_schemas(self.session.mode),
                reasoning_effort=self.session.reasoning_effort,
                service_tier=self.session.service_tier or config.SERVICE_TIER,
                verbosity=self.session.verbosity or None,
                temperature=config.TEMPERATURE,
                session_id=self.session.id,
                stable_count=stable_count,
                source="guard",
            )
        except Exception as e:
            logger.warning("post-audit guard: LLM error: %s", e)
            return 0, None

        self.session.add_usage(response.usage)
        await _maybe_await(self.events.on_usage, response.usage)

        task_cost = self.session.total_usage.cost - start_cost
        ws_after_usage = json.dumps(
            self.session.work_state, sort_keys=True, ensure_ascii=False
        )
        inc = 0 if ws_after_usage == ws_before else 1

        if task_cost > config.MAX_COST_PER_TASK:
            msg = (
                f"post-audit guard: бюджет задачи исчерпан "
                f"{task_cost:.1f}₽ (лимит {config.MAX_COST_PER_TASK:.0f}₽)"
            )
            await _maybe_await(self.events.on_error, msg)
            self.session.save()
            return inc, LoopResult(
                iterations_used=iteration + 1,
                consecutive_errors=consecutive_errors,
                cost_limit_reached=True,
                error_message=msg,
                task_cost=task_cost,
                work_state_updates=inc,
            )

        assistant_msg = response.message
        await self._emit_reasoning(assistant_msg)
        if assistant_msg.content:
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

        if assistant_msg.tool_calls:
            for tc in assistant_msg.tool_calls:
                await self._handle_tool_call(tc)

        self.session.save()
        ws_final = json.dumps(
            self.session.work_state, sort_keys=True, ensure_ascii=False
        )
        inc = 0 if ws_final == ws_before else 1
        return inc, None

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
        # B11.3: audit_scopes — только у AUDIT-сессии; [] → None, чтобы
        # не инжектить пустой блок «Область аудита».
        scopes = getattr(self.session, "audit_scopes", None) or None
        # Стабильный system зависит только от режима, workspace и scopes.
        # Пересобираем лишь при смене ключа (AGENTS.md читается с диска
        # внутри system_prompt — не делаем это каждую итерацию).
        readonly = tuple(sorted(self.session.readonly_projects.items()))
        key = (self.session.mode, self.session.workspace, tuple(scopes or ()), readonly)
        if (
            key == self._system_key
            and self.session.messages
            and self.session.messages[0].get("role") == "system"
        ):
            return
        prompt = system_prompt(
            self.session.mode,
            self.session.workspace,
            audit_scopes=scopes,
        )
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
        """Сообщения для запроса + сколько ведущих из них стабильны.

        История сессии + волатильный хвост [WORK_STATE]/[ПРОЧИТАННЫЕ ФАЙЛЫ]
        последним сообщением. Хвост — только в копии запроса, в
        session.messages он не пишется (иначе история пухнет и кэш ломается).

        Второй элемент — `stable_count` для cache_anchor Anthropic: точка
        кэша должна стоять на последнем СТАБИЛЬНОМ сообщении. Если поставить
        её на конец запроса (top-level cache_control), она попадёт на хвост,
        и каждый turn промахнётся (probe 2026-11-20: 27/27 cache=0).
        None — хвоста нет, стабилен весь запрос.
        """
        tail = volatile_block(
            self._work_state_handle(),
            self.session.read_paths or None,
            mode=self.session.mode,
        )
        if not tail:
            return self.session.messages, None
        return (
            [*self.session.messages, {"role": "user", "content": tail}],
            len(self.session.messages),
        )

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
