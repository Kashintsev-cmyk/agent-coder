"""Normalize only observed quota windows. Never synthesize a reset."""

import re
from datetime import datetime, timedelta, timezone

from .transport import Message


def windows(data: Message) -> dict[str, tuple[int, str]]:
    result = {}
    extra = data.get("rateLimitsByLimitId")
    for key, snapshot in [
        ("codex", data.get("rateLimits")),
        *(extra.items() if isinstance(extra, dict) else []),
    ]:
        if not isinstance(snapshot, dict):
            continue
        label = snapshot.get("limitId") or key
        if not isinstance(label, str) or not re.fullmatch(
            r"[a-zA-Z0-9._-]{1,60}", label
        ):
            continue
        for slot in ("primary", "secondary"):
            item = snapshot.get(slot)
            if not isinstance(item, dict):
                continue
            used = item.get("usedPercent")
            if type(used) is not int or used < 0:
                continue
            length = item.get("windowDurationMins")
            period = (
                f"{length} мин"
                if type(length) is int and length > 0
                else "длительность неизвестна"
            )
            reset = "недоступно"
            at = item.get("resetsAt")
            if type(at) is int and 0 < at < 253402290000:
                reset = datetime.fromtimestamp(
                    at, timezone(timedelta(hours=3))
                ).strftime("%d.%m %H:%M МСК")
            name = (
                "Лимит на 5 часов"
                if length == 300
                else "Недельный лимит"
                if length == 10080
                else f"{slot} ({period})"
            )
            result[f"{label} · {name}"] = (max(0, 100 - used), reset)
    return result


def crossing(before: int, now: int) -> str:
    if now > before and (before == 0 or before <= 20 < now):
        return "Лимит восстановлен"
    if any(now <= level < before for level in (20, 10, 0)):
        return "Остаток лимита"
    return ""
