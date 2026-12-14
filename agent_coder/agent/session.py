"""Сессия агента: история сообщений, накопленная стоимость, сохранение."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_coder.agent.prompts import Mode
from agent_coder.config import config
from agent_coder.llm.types import Usage, format_cost

if TYPE_CHECKING:
    from agent_coder.agent.session_index import SessionMeta

logger = logging.getLogger(__name__)


def content_to_text(content: Any) -> str:
    """Нормализовать content сообщения в строку.

    Поддерживает форматы OpenAI:
      - None → ""
      - str → как есть
      - list[{"type":"text", "text":...}] → склеивает тексты
      - list[{"type":"image_url", ...}] → "[изображение]"
      - смешанный → текст + плейсхолдеры
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            t = block.get("type")
            if t == "text":
                parts.append(block.get("text") or "")
            elif t == "image_url":
                parts.append("[изображение]")
        return "\n".join(p for p in parts if p)
    return str(content)


def _make_default_title(messages: list[dict[str, Any]]) -> str:
    for msg in messages:
        if msg.get("role") == "user":
            text = content_to_text(msg.get("content")).strip().replace("\n", " ")
            if text:
                return text[:60] + ("…" if len(text) > 60 else "")
    return "(без названия)"


@dataclass
class Session:
    id: str
    workspace: str
    model: str
    mode: Mode
    # B2 provenance: логическое имя проекта (na_shtile, weather-bot,
    # agent_coder). Пусто = неизвестно (старые сессии / CLI без --project).
    project: str = ""
    # Владелец сессии в Telegram. 0 = неизвестен (старые сессии, CLI).
    # Зачем: /sessions показывал весь каталог (346 сессий, 44 страницы),
    # включая чужие и мусорные — юзер листал каталог вместо своих сессий.
    chat_id: int = 0
    title: str = ""
    reasoning_effort: str = ""
    web_search: bool = False
    yolo: bool = False  # без approval на опасные операции
    service_tier: str = ""  # "" = использовать config.SERVICE_TIER
    verbosity: str = ""  # "" = не передавать параметр
    # Модель выбрана пользователем вручную (/model или меню сессии).
    # True — роутер не меняет модель, работает только fallback-цепочка.
    model_manual: bool = False
    # Версия миграции настроек reasoning/verbosity.
    explicit_settings_version: int = 3
    reasoning_user_set: bool = False
    verbosity_user_set: bool = False
    # Структурированная рабочая память (см. agent/work_state.py).
    # Не пересуммаризуется LLM при compress(): детерминированный набор
    # фактов, инжектится в system prompt и служит скелетом резюме.
    work_state: dict[str, list[str]] = field(default_factory=dict)
    # Прочитанные файлы: path -> краткий digest (header + def/class/import).
    # Детерминированно, без LLM. Переживает compress() — чтобы модель
    # видела «уже читал X» и не перечитывала целиком (сессия 6cc7d5bd:
    # 92 read_file, 37 уникальных, 55 повторов после сжатий = деньги).
    read_paths: dict[str, str] = field(default_factory=dict)
    # Состояние незавершённой задачи для продолжения между процессными волнами.
    # Пустой dict — активной задачи нет; это состояние входит в session JSON.
    task_state: dict[str, Any] = field(default_factory=dict)
    # Legacy (compat): результаты удалённой команды /verify (B9). Писать некому,
    # поле читается только для старых сессий. Каждый элемент:
    # {"text": str, "status": "confirmed|rejected|uncertain|unparsed",
    #  "evidence": str, "reason": str, "model": str, "cost": float,
    #  "ts": float, "run_id": str}. Не переживает compress в messages
    # (это отдельное поле), но переживает compress истории.
    verify_results: list[dict[str, Any]] = field(default_factory=list)
    # Legacy (compat): результаты удалённой команды /patch (B9.2). Писать некому,
    # поле читается только для старых сессий. Каждый элемент:
    # {"run_id": str, "ts": float, "model": str, "iterations": int,
    #  "cost": float, "files_changed": list[str], "git_diff_stat": str,
    #  "error": str, "budget_exceeded": bool}. Как verify_results —
    # переживает compress истории (отдельное поле).
    patch_results: list[dict[str, Any]] = field(default_factory=list)
    # Статистика сжатия истории (B5.1: только собираем)
    last_input_tokens: int = 0  # usage.input_tokens последнего запроса
    # Эвристическая оценка тех же messages, что дали last_input_tokens.
    # Нужна для калибровки: estimate_tokens ошибается в 0.31..1.85 раза
    # (115 живых сессий), без этого отношения нельзя перевести дельту новых
    # сообщений в шкалу провайдера.
    last_estimate_tokens: int = 0
    context_estimate_version: int = 2
    summary_count: int = 0  # сколько раз сжимали историю
    messages: list[dict[str, Any]] = field(default_factory=list)
    total_usage: Usage = field(default_factory=Usage)
    request_count: int = 0
    # F9: агрегаты по инструментам за сессию:
    # {name: {"calls": int, "errors": int, "duration_ms_sum": float}}.
    # Источник для /stats и итоговой строки task_metrics в логе.
    tool_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    # Метаданные результатов активной истории, не часть LLM payload.
    tool_result_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    # A12: объект собран из sidecar-индекса (from_meta) и НЕ содержит
    # messages/read_paths/work_state — только метаданные. save() такого
    # объекта затёр бы историю на диске пустым списком. Поэтому save()
    # для light-сессии падает с RuntimeError: нужен Session.load(id).
    # repr/compare/init выключены: это флаг происхождения, не данные.
    _light: bool = field(default=False, repr=False, compare=False, init=False)

    def reset_context_calibration(self) -> None:
        """Сбросить измерения предыдущего контекста."""
        self.last_input_tokens = 0
        self.last_estimate_tokens = 0

    def set_model(self, model_id: str, *, user_selected: bool = True) -> None:
        """Сменить модель и обновить только настройки, не выбранные вручную."""
        from agent_coder.models import default_reasoning_for, default_verbosity_for

        old_model = self.model
        if old_model == model_id:
            if user_selected:
                self.model_manual = True
            return

        if (
            not self.reasoning_user_set
            and self.reasoning_effort == default_reasoning_for(old_model)
        ):
            self.reasoning_effort = default_reasoning_for(model_id)
        if not self.verbosity_user_set and self.verbosity == default_verbosity_for(
            old_model
        ):
            self.verbosity = default_verbosity_for(model_id)

        self.model = model_id
        self.reset_context_calibration()
        if user_selected:
            self.model_manual = True

    def set_reasoning(self, level: str, *, user_selected: bool = True) -> None:
        """Установить reasoning; пустое значение означает не отправлять параметр."""
        self.reasoning_effort = level
        self.reasoning_user_set = user_selected

    def set_verbosity(self, level: str, *, user_selected: bool = True) -> None:
        """Установить verbosity; пустое значение означает не отправлять параметр."""
        self.verbosity = level
        self.verbosity_user_set = user_selected

    def effective_model_settings(self) -> tuple[str, str, str]:
        """Reasoning, verbosity и тариф, которые применяются к запросу."""
        from agent_coder.model_catalog import catalog
        from agent_coder.models import (
            default_reasoning_for,
            default_verbosity_for,
            effective_service_tier,
            reasoning_levels_for,
            verbosity_levels_for,
        )

        model = catalog.get(self.model)
        reasoning_levels = reasoning_levels_for(
            self.model, bool(model and model.reasoning_effort)
        )
        verbosity_levels = verbosity_levels_for(
            self.model, bool(model and model.verbosity)
        )
        reasoning = self.reasoning_effort
        if reasoning_levels and (
            not self.reasoning_user_set or reasoning not in reasoning_levels
        ):
            reasoning = default_reasoning_for(self.model)
        verbosity = self.verbosity
        if not self.verbosity_user_set or (
            verbosity and verbosity not in verbosity_levels
        ):
            verbosity = default_verbosity_for(self.model)
        return (
            reasoning,
            verbosity,
            effective_service_tier(self.model, self.service_tier, config.SERVICE_TIER),
        )

    def set_service_tier(self, tier: str) -> None:
        """Явный выбор тарифа; пустой — вернуть дефолт профиля."""
        from agent_coder.models import service_tiers_for

        allowed = service_tiers_for(self.model)
        if tier and tier not in allowed:
            raise ValueError(f"Допустимые тарифы: {', '.join(allowed)}")
        self.service_tier = tier

    @classmethod
    def new(
        cls,
        workspace: str,
        model: str,
        mode: Mode,
        title: str = "",
        web_search: bool = False,
        model_manual: bool = False,
        project: str = "",
        chat_id: int = 0,
    ) -> Session:
        from agent_coder.models import default_reasoning_for, default_verbosity_for

        return cls(
            id=uuid.uuid4().hex[:8],
            workspace=workspace,
            model=model,
            mode=mode,
            project=project,
            chat_id=chat_id,
            title=title,
            # Единый дефолт reasoning для новой сессии.
            reasoning_effort=default_reasoning_for(model),
            verbosity=default_verbosity_for(model),
            web_search=web_search,
            model_manual=model_manual,
        )

    @classmethod
    def fork(
        cls,
        source_id: str,
        *,
        chat_id: int | None = None,
        workspace_allowed: Callable[[Path], bool] | None = None,
        model: str | None = None,
    ) -> Session | None:
        """Save a new session with the source workspace and task context only.

        Local CLI callers may omit chat_id; remote callers must supply the
        authenticated owner and their workspace policy.
        """
        from agent_coder.agent.work_state import MAX_ITEM_CHARS, normalize

        if not re.fullmatch(r"[0-9a-f]{8}", source_id):
            return None
        source = cls.load(source_id)
        if source is None or (chat_id is not None and source.chat_id != chat_id):
            return None
        try:
            workspace = Path(source.workspace).resolve(strict=True)
            if not workspace.is_dir() or (
                workspace_allowed is not None and not workspace_allowed(workspace)
            ):
                return None
        except (OSError, RuntimeError, ValueError):
            return None

        child = cls.new(
            workspace=str(workspace),
            model=model or source.model,
            model_manual=model is not None or source.model_manual,
            mode=Mode.PLAN,
            project=source.project,
            chat_id=source.chat_id,
            title=f"Продолжение: {source.title or source.id}"[:120],
        )
        child.work_state = normalize(source.work_state)
        if not child.work_state["user_requests"]:
            request = source.task_state.get("request") or next(
                (
                    content_to_text(message.get("content"))
                    for message in source.messages
                    if message.get("role") == "user"
                ),
                "",
            )
            goal = content_to_text(request).split("[ КОНТЕКСТ СЕССИИ", 1)[0].strip()
            if goal:
                child.work_state["user_requests"] = [goal[:MAX_ITEM_CHARS]]
        child.save()
        return child

    def save_media(self, data: bytes, ext: str = "bin") -> Path:
        """Сохранить бинарные данные в media_dir с уникальным именем.

        Возвращает путь к файлу. Директория создаётся лениво.
        """
        import uuid as _uuid

        self.media_dir.mkdir(parents=True, exist_ok=True)
        clean_ext = ext.lstrip(".").lower() or "bin"
        path = self.media_dir / f"{_uuid.uuid4().hex}.{clean_ext}"
        path.write_bytes(data)
        return path

    @property
    def media_dir(self) -> Path:
        """Директория для медиа-вложений этой сессии.

        Создаётся лениво (при первом сохранении файла), путь детерминированный.
        """
        return config.SESSIONS_DIR / "media" / self.id

    def add_message(self, message: dict[str, Any]) -> None:
        # Sanitize: убираем нативный DSML DeepSeek из assistant-контента.
        # Иначе модель видит его в истории и воспроизводит снова.
        if message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str) and "DSML" in content:
                from agent_coder.log_safety import strip_dsml

                message["content"] = strip_dsml(content)
        self.messages.append(message)
        self.updated_at = time.time()
        if not self.title and message.get("role") == "user":
            self.title = _make_default_title([message])

    def add_usage(self, usage: Usage) -> None:
        self.total_usage = self.total_usage + usage
        self.request_count += 1
        self.updated_at = time.time()

    def record_tool_call(
        self, name: str, *, duration_ms: float, error: bool = False
    ) -> None:
        """Учесть вызов инструмента в session-агрегатах (для /stats)."""
        stat = self.tool_stats.setdefault(
            name, {"calls": 0, "errors": 0, "duration_ms_sum": 0.0}
        )
        stat["calls"] = int(stat.get("calls", 0)) + 1
        if error:
            stat["errors"] = int(stat.get("errors", 0)) + 1
        stat["duration_ms_sum"] = float(stat.get("duration_ms_sum", 0.0)) + duration_ms

    def begin_task(self) -> str:
        """Start a new logical task and reset its budget/watchdog state."""
        task_id = uuid.uuid4().hex[:16]
        self.task_state = {
            "id": task_id,
            "started_cost": self.total_usage.cost,
            "watchdog": {},
        }
        self.updated_at = time.time()
        return task_id

    def end_task(self) -> None:
        """Close the active logical task; session-level usage remains intact."""
        self.task_state = {}
        self.updated_at = time.time()

    def preview(self) -> str:
        for msg in reversed(self.messages):
            if msg.get("role") == "user":
                text = content_to_text(msg.get("content")).strip().replace("\n", " ")
                return text[:70] + ("…" if len(text) > 70 else "")
        return ""

    def age_str(self) -> str:
        delta = int(time.time() - self.updated_at)
        if delta < 60:
            return f"{delta}с назад"
        if delta < 3600:
            return f"{delta // 60}м назад"
        if delta < 86400:
            return f"{delta // 3600}ч назад"
        return f"{delta // 86400}д назад"

    def sanitize_tool_calls(self) -> int:
        """Починить dangling tool_calls у ПОСЛЕДНЕГО assistant.

        Идём к последнему assistant (независимо от того, что после него:
        tool/user/assistant) — собираем id всех tool-ответов ПОСЛЕ него
        и добиваем заглушками те, на которые ответа нет.

        Раньше алгоритм прерывался на первом `tool` или `user` с конца,
        из-за чего после аварийного рестарта часть tool_calls оставалась
        без ответов → API возвращал 400 ("tool_calls without responses").

        Возвращает число добавленных сообщений (0 если всё ок).
        """
        if not self.messages:
            return 0

        # Ищем последний assistant (без ранних выходов)
        last_assistant_idx = None
        for i in range(len(self.messages) - 1, -1, -1):
            if self.messages[i].get("role") == "assistant":
                last_assistant_idx = i
                break

        if last_assistant_idx is None:
            return 0

        assistant = self.messages[last_assistant_idx]
        tool_calls = assistant.get("tool_calls") or []
        if not tool_calls:
            return 0

        # Собираем id всех tool-ответов ПОСЛЕ assistant
        answered_ids: set[str] = set()
        for i in range(last_assistant_idx + 1, len(self.messages)):
            msg = self.messages[i]
            if msg.get("role") == "tool":
                tid = msg.get("tool_call_id")
                if tid:
                    answered_ids.add(tid)

        # Добавляем заглушки для неотвеченных
        added = 0
        for tc in tool_calls:
            tid = tc.get("id")
            if not tid or tid in answered_ids:
                continue
            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tid,
                    # НЕ начинать с «Ошибка»: watchdog (loop.py) считает
                    # такие tool-результаты ошибками и инкрементирует
                    # consecutive_errors. После аварийного рестарта с 3
                    # dangling tool_calls счётчик сразу 3/5 → ложный стоп.
                    # «Прервано» — нейтрально: не ошибка, не прогресс.
                    "content": "Прервано: выполнение не завершено (перезапуск)",
                }
            )
            added += 1

        if added:
            self.updated_at = time.time()
        return added

    def prune_tool_result_meta(self) -> None:
        """Оставить метаданные только результатов активной истории."""
        if not self.tool_result_meta:
            return

        from agent_coder.agent.history_search import message_id

        active_ids = {
            message_id(message)
            for message in self.messages
            if message.get("role") == "tool"
        }
        self.tool_result_meta = {
            identifier: metadata
            for identifier, metadata in self.tool_result_meta.items()
            if identifier in active_ids
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        # A12: флаг происхождения объекта — не данные сессии. В файл не
        # пишем, иначе from_dict(**data) получит неожидаемый kwargs.
        d.pop("_light", None)
        d["mode"] = self.mode.value
        d["total_usage"] = asdict(self.total_usage)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Session:
        data = dict(data)
        metadata = data.get("tool_result_meta")
        if not isinstance(metadata, dict):
            data["tool_result_meta"] = {}
        else:
            data["tool_result_meta"] = {
                key: value
                for key, value in metadata.items()
                if isinstance(key, str) and isinstance(value, dict)
            }
        # Раньше сессия хранила вручную подключённые readonly_projects.
        # Теперь проекты обнаруживаются автоматически из bots_dir.
        data.pop("readonly_projects", None)
        old_settings_version = data.get("explicit_settings_version", 0)
        has_legacy_thinking = "deepseek_thinking" in data
        legacy_thinking = data.pop("deepseek_thinking", None)
        # Старые автоматические defaults нельзя отличить от выбора пользователя.
        if old_settings_version < 1:
            data["reasoning_effort"] = ""
            data["verbosity"] = ""
        # Миграция удалённого DeepSeek-переключателя. `none` проверен живым probe.
        if has_legacy_thinking:
            if legacy_thinking is True:
                data["reasoning_effort"] = "low"
            elif legacy_thinking is False:
                from agent_coder.models import REASONING_NO_NONE_MODELS

                data["reasoning_effort"] = (
                    "low" if data.get("model") in REASONING_NO_NONE_MODELS else "none"
                )
            else:
                data["reasoning_effort"] = ""
        elif old_settings_version < 2:
            # Старый JSON без legacy-ключа: оставить провайдерский дефолт.
            data["reasoning_effort"] = ""
        if old_settings_version < 3:
            data["reasoning_user_set"] = bool(data.get("reasoning_effort"))
            data["verbosity_user_set"] = bool(data.get("verbosity"))
        data.setdefault("reasoning_user_set", False)
        data.setdefault("verbosity_user_set", False)
        data["explicit_settings_version"] = 3
        # Все сессии используют единый рабочий режим PLAN.
        _raw_mode = data.get("mode", "act")
        if _raw_mode in ("chat", "audit", "act"):
            _raw_mode = "plan"
        data["mode"] = Mode(_raw_mode)
        data["total_usage"] = Usage(**data["total_usage"])
        if "title" not in data or not data["title"]:
            data["title"] = _make_default_title(data.get("messages", []))
        if "web_search" not in data:
            data["web_search"] = False
        if "yolo" not in data:
            data["yolo"] = False
        if "last_input_tokens" not in data:
            data["last_input_tokens"] = 0
        if "last_estimate_tokens" not in data:
            data["last_estimate_tokens"] = 0
        if data.get("context_estimate_version", 1) < 2:
            data["last_input_tokens"] = 0
            data["last_estimate_tokens"] = 0
            data["context_estimate_version"] = 2
        if "summary_count" not in data:
            data["summary_count"] = 0
        if "model_manual" not in data:
            data["model_manual"] = False
        if "work_state" not in data:
            data["work_state"] = {}
        if "read_paths" not in data:
            data["read_paths"] = {}
        if "tool_stats" not in data:
            data["tool_stats"] = {}
        if "verify_results" not in data:
            data["verify_results"] = []
        if "patch_results" not in data:
            data["patch_results"] = []
        data.pop("audit_scopes", None)
        if "project" not in data:
            data["project"] = ""
        if "chat_id" not in data:
            data["chat_id"] = 0
        if "task_state" not in data:
            data["task_state"] = {}

        # Разовая чистка: если в истории есть DSML-мусор (старые версии
        # кода не фильтровали) — убираем при загрузке.
        msgs = data.get("messages", [])
        if any(
            isinstance(m.get("content"), str) and "DSML" in m.get("content", "")
            for m in msgs
        ):
            from agent_coder.log_safety import strip_dsml

            for m in msgs:
                if m.get("role") == "assistant" and isinstance(m.get("content"), str):
                    m["content"] = strip_dsml(m["content"])

        return cls(**data)

    @classmethod
    def from_meta(cls, meta: SessionMeta) -> Session:
        """Собрать лёгкую Session (без messages) из индекса.

        Используется в list_all()/latest() — для UI-списков, где messages
        не нужны. Для полноценной работы нужен Session.load(id).
        """
        # Облегчённая загрузка использует ту же миграцию без чтения истории.
        raw_mode = "plan" if meta.mode in ("chat", "audit", "act") else meta.mode
        try:
            mode = Mode(raw_mode)
        except ValueError:
            mode = Mode.PLAN
        usage = Usage(cost=float(meta.cost))
        session = cls(
            id=meta.id,
            workspace=meta.workspace,
            model=meta.model,
            mode=mode,
            title=meta.title,
            request_count=meta.request_count,
            created_at=meta.created_at,
            updated_at=meta.updated_at,
            total_usage=usage,
            project=meta.project,
            chat_id=meta.chat_id,
        )
        session._light = True
        return session

    def save(self) -> Path:
        """Атомарная запись: tmp + os.replace (защита от SIGKILL/диска).

        A12: light-сессию (из from_meta/list_all) сохранять нельзя — у неё
        нет messages/read_paths/work_state, и запись стёрла бы историю
        файла на диске. Такой объект годен только для UI-списка; для
        изменений нужен Session.load(id).
        """
        if self._light:
            raise RuntimeError(
                f"save() на light-сессии {self.id}: нет messages/read_paths/"
                "work_state (объект из list_all/from_meta). Используй "
                "Session.load(id) — запись затёрла бы историю на диске."
            )
        config.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = config.SESSIONS_DIR / f"{self.id}.json"
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)

        # Обновить sidecar-индекс (не критично — ошибку логируем, не падаем)
        try:
            from agent_coder.agent.session_index import index as _idx

            _idx.update(self)
        except Exception as e:
            logger.warning("session_index.update failed for %s: %s", self.id, e)

        return path

    @classmethod
    def load(cls, session_id: str) -> Session | None:
        """Загрузить сессию. None — если файла нет или он битый.

        Раньше JSONDecodeError/OSError/ValueError улетали в хендлер и
        глобальный error-хендлер бота — юзер видел путь файла и трейс.
        Теперь ловим и логируем.
        """
        path = config.SESSIONS_DIR / f"{session_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls.from_dict(data)
        except (json.JSONDecodeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.error("session load failed for %s: %s", session_id, e)
            return None

    @classmethod
    def list_all(cls, chat_id: int | None = None) -> list[Session]:
        """Список сессий для UI — читает sidecar-индекс, а не полные JSON.

        chat_id — если задан, вернуть только сессии этого чата (0 = legacy
        без владельца). None — весь каталог (CLI, скрипты, обслуживание).

        При рассинхроне (число *.json != число записей в индексе) —
        автоматический rebuild. Полные messages в результат не грузятся;
        для работы с конкретной сессией — Session.load(id).
        """
        if not config.SESSIONS_DIR.exists():
            return []

        from agent_coder.agent import session_index
        from agent_coder.agent.session_index import index as _idx

        # Защита от рассинхрона: пользователь мог вручную удалить/добавить
        # *.json, а индекс остался старым. Не-сессионные файлы
        # (index.json, telegram_state.json) — через is_session_file(),
        # иначе счётчики не сойдутся никогда (A13).
        disk_ids = {
            p.stem
            for p in config.SESSIONS_DIR.glob("*.json")
            if session_index.is_session_file(p.name)
        }
        need_rebuild = False
        if _idx.count() == 0 or len(disk_ids) != _idx.count():
            need_rebuild = True
        else:
            # Точечная проверка: все id из индекса есть на диске и наоборот
            idx_ids = {m.id for m in _idx.list()}
            if idx_ids != disk_ids:
                need_rebuild = True

        if need_rebuild:
            _idx.rebuild(config.SESSIONS_DIR)

        metas = _idx.list()
        if chat_id is not None:
            metas = [m for m in metas if m.chat_id == chat_id]
        return [cls.from_meta(m) for m in metas]

    @classmethod
    def latest(
        cls, workspace: str | None = None, chat_id: int | None = None
    ) -> Session | None:
        for s in cls.list_all(chat_id=chat_id):
            if workspace is None or s.workspace == workspace:
                return s
        return None

    @classmethod
    def backfill_chat_id(cls, chat_id: int) -> int:
        """Проставить владельца legacy-сессиям (chat_id=0). Вернуть число правок.

        Нужна один раз после появления поля: у сессий, созданных раньше,
        chat_id нет → они не попадают в /sessions своего чата (юзер видел
        пустой список). Запускается из адаптера (bot.py) на старте, до
        первых записей, иначе живой процесс перезапишет файл без поля.

        Мусор от pytest (workspace=/tmp) намеренно не трогаем: он должен
        остаться с 0 и не всплывать в списке.

        Правка минимальная: читаем сырой JSON, ставим одно поле, пишем
        атомарно. Остальные поля не пере-сериализуются через dataclass —
        неизвестные ключи сохраняются.
        """
        import json as _json

        done = 0
        for meta in cls.list_all():
            if meta.chat_id != 0:
                continue
            from agent_coder.agent.session_index import is_scrap_workspace

            if is_scrap_workspace(meta.workspace):
                continue
            if meta.request_count <= 0 and meta.total_usage.cost <= 0.0:
                continue
            path = config.SESSIONS_DIR / f"{meta.id}.json"
            try:
                data = _json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                logger.warning("backfill chat_id: пропускаю %s (%s)", meta.id, e)
                continue
            data["chat_id"] = chat_id
            tmp = path.with_name(path.name + ".tmp")
            try:
                tmp.write_text(
                    _json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                os.replace(tmp, path)
                done += 1
            except OSError as e:
                logger.warning("backfill chat_id: не записал %s (%s)", meta.id, e)
                tmp.unlink(missing_ok=True)
        if done:
            from agent_coder.agent.session_index import index as _idx

            _idx.rebuild(config.SESSIONS_DIR)
            logger.info("backfill chat_id: проставлен владелец %d сессиям", done)
        return done

    def delete(self) -> int:
        """Удалить файл сессии и связанные audit-отчёты.

        Возвращает число удалённых файлов (включая саму сессию).
        """
        removed = 0
        session_path = config.SESSIONS_DIR / f"{self.id}.json"
        if session_path.exists():
            session_path.unlink()
            removed += 1

        audits_dir = config.SESSIONS_DIR / "audits"
        if audits_dir.exists():
            for pattern in (f"{self.id}_*.md", f"{self.id}_*.pdf"):
                for p in audits_dir.glob(pattern):
                    try:
                        p.unlink()
                        removed += 1
                    except OSError:
                        logger.warning(
                            "Не удалось удалить файл аудита %s", p, exc_info=True
                        )

        # Медиа сессии (sessions/media/<id>/) — удаляем рекурсивно
        media_root = config.SESSIONS_DIR / "media" / self.id
        if media_root.exists():
            try:
                for f in media_root.rglob("*"):
                    if f.is_file():
                        removed += 1
                shutil.rmtree(media_root)
            except Exception as e:
                logger.warning("media cleanup failed for %s: %s", self.id, e)

        # Архив сжатой истории (RAG-lite)
        from agent_coder.agent import history_archive

        if history_archive.delete(self.id):
            removed += 1

        # Удалить из sidecar-индекса
        try:
            from agent_coder.agent.session_index import index as _idx

            _idx.remove(self.id)
        except Exception as e:
            logger.warning("session_index.remove failed for %s: %s", self.id, e)

        return removed

    def rename(self, new_title: str) -> None:
        self.title = new_title.strip() or self.title
        self.updated_at = time.time()


def format_stats(session: Session) -> str:
    """Компактная сводка сессии для /stats (общая для CLI и Telegram).

    Собирается из session-агрегатов: usage + tool_stats (заполняются
    AgentLoop._handle_tool_call). Формат — plain text, адаптеры только
    экранируют/оборачивают.
    """
    usage = session.total_usage
    lines = [
        f"Сессия {session.id}",
        (
            f"Запросов: {session.request_count} · токены in {usage.input_tokens} / "
            f"out {usage.output_tokens} (cache {usage.cache_read_tokens}) · "
            f"{format_cost(usage.cost)}"
        ),
    ]
    if not session.tool_stats:
        lines.append("Инструменты: вызовов не было")
        return "\n".join(lines)
    calls = sum(int(stat.get("calls", 0)) for stat in session.tool_stats.values())
    errors = sum(int(stat.get("errors", 0)) for stat in session.tool_stats.values())
    lines.append(f"Инструменты: {calls} вызовов, ошибок {errors}")
    for name, stat in sorted(
        session.tool_stats.items(), key=lambda item: -int(item[1].get("calls", 0))
    ):
        count = int(stat.get("calls", 0))
        errs = int(stat.get("errors", 0))
        avg_ms = round(float(stat.get("duration_ms_sum", 0.0)) / count) if count else 0
        lines.append(f"· {name}: {count} (ошибок {errs}, ~{avg_ms} мс)")
    return "\n".join(lines)
