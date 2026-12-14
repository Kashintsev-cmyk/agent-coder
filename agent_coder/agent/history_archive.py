"""Архив сжатой истории сессий (RAG-lite).

При сжатии старые сообщения не выбрасываются, а дописываются в
sessions/archive/<session_id>.jsonl (одна строка JSON = одно сообщение).
Позже агент может найти потерянные детали через инструмент search_history
(поиск по архиву через ripgrep).

Формат JSONL выбран, чтобы дописывать без перечитывания всего файла.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from agent_coder.config import config

logger = logging.getLogger(__name__)


def archive_path(session_id: str) -> Path:
    return config.SESSIONS_DIR / "archive" / f"{session_id}.jsonl"


def _append_payload(path: Path, payload: bytes) -> None:
    """Полностью записать подготовленный JSONL-пакет."""
    with path.open("ab") as f:
        remaining = memoryview(payload)
        while remaining:
            written = f.write(remaining)
            if written is None or written <= 0:
                raise OSError("короткая запись архива")
            remaining = remaining[written:]
        f.flush()


def append_messages(session_id: str, messages: list[dict[str, Any]]) -> int:
    """Дописать сообщения в архив сессии. Возвращает число записанных.

    Ошибки не пробрасываются: архив — вспомогательная функция, сжатие
    при ошибке отменяется вызывающим кодом, чтобы не потерять исходную историю.
    """
    if not messages:
        return 0
    path = archive_path(session_id)
    existed = False
    original_size = 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        if existed:
            original_size = path.stat().st_size
        payload = "".join(
            json.dumps(m, ensure_ascii=False) + "\n" for m in messages
        ).encode("utf-8")
        _append_payload(path, payload)
        return len(messages)
    except OSError as e:
        logger.warning("history_archive.append failed for %s: %s", session_id, e)
        try:
            if existed:
                with path.open("r+b") as f:
                    f.truncate(original_size)
            else:
                path.unlink(missing_ok=True)
        except OSError as rollback_error:
            logger.error(
                "history_archive.rollback failed for %s: %s",
                session_id,
                rollback_error,
            )
        return 0


def iter_messages(session_id: str) -> Iterator[dict[str, Any]]:
    """Читать архив построчно, не загружая его целиком в память.

    Ошибки чтения пробрасываются: поиск не должен выдавать
    неполный результат за отсутствие совпадений.
    """
    path = archive_path(session_id)
    try:
        stream = path.open("r", encoding="utf-8")
    except FileNotFoundError:
        return

    with stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("history_archive: invalid JSONL record")
                continue
            if isinstance(message, dict):
                yield message


def load(session_id: str) -> list[dict[str, Any]]:
    """Прочитать весь архив сессии (для тестов и отладки)."""
    path = archive_path(session_id)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError as e:
        logger.warning("history_archive.load failed for %s: %s", session_id, e)
    return out


def delete(session_id: str) -> bool:
    """Удалить архив сессии (вызывается из Session.delete)."""
    path = archive_path(session_id)
    try:
        if path.exists():
            path.unlink()
            return True
    except OSError as e:
        logger.warning("history_archive.delete failed for %s: %s", session_id, e)
    return False
