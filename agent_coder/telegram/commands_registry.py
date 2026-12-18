"""Единый источник истины для описания Telegram-команд.

Хендлеры остаются в своих модулях (commands.py, github.py, inspect.py,
ops.py, migrate.py). Здесь — только данные: имя, категория, краткое
описание, использование, лимиты, модуль.

/help рендерится из этого реестра; docs/COMMANDS.md генерируется
скриптом scripts/gen_commands_doc.py; tests/test_commands_registry.py
следит, чтобы код и реестр не разъезжались.
"""

from __future__ import annotations

from dataclasses import dataclass

from agent_coder.telegram.renderer import html_escape


@dataclass(frozen=True)
class CommandSpec:
    name: str
    category: str
    short: str
    usage: str = ""
    limits: str = ""
    module: str = ""
    is_start: bool = False


CATEGORIES: dict[str, str] = {
    "session": "🗂 Сессии и проекты",
    "settings": "⚙️ Настройки сессии",
    "info": "💰 Информация",
    "github": "🐙 GitHub",
    "git": "🔀 Git",
    "inspect": "🔍 Просмотр кода",
    "admin": "🛠 Администрирование",
}

COMMANDS: tuple[CommandSpec, ...] = (
    # session
    CommandSpec(
        "start",
        "session",
        "приветствие и список проектов",
        "/start",
        module="commands.py",
        is_start=True,
    ),
    CommandSpec("help", "session", "эта справка", "/help", module="commands.py"),
    CommandSpec(
        "projects", "session", "список проектов", "/projects", module="commands.py"
    ),
    CommandSpec(
        "new", "session", "создать/открыть проект", "/new <name>", module="commands.py"
    ),
    CommandSpec(
        "fork",
        "session",
        "продолжить в новой сессии",
        "/fork [ID]",
        module="commands.py",
    ),
    CommandSpec("sessions", "session", "все сессии", "/sessions", module="commands.py"),
    CommandSpec(
        "current", "session", "текущая сессия", "/current", module="commands.py"
    ),
    CommandSpec("delete", "session", "удалить сессию", "/delete", module="commands.py"),
    CommandSpec(
        "history", "session", "история сессии", "/history", module="commands.py"
    ),
    CommandSpec(
        "bootstrap",
        "session",
        "подготовить окружение проекта через uv",
        "/bootstrap",
        module="commands.py",
    ),
    # settings
    CommandSpec("model", "settings", "выбрать модель", "/model", module="commands.py"),
    CommandSpec(
        "reasoning",
        "settings",
        "уровень рассуждений",
        "/reasoning",
        module="commands.py",
    ),
    CommandSpec(
        "mode", "settings", "показать/сменить режим", "/mode", module="commands.py"
    ),
    CommandSpec(
        "yolo",
        "settings",
        "без подтверждений (осторожно)",
        "/yolo [on|off]",
        module="commands.py",
    ),
    # info
    CommandSpec("cost", "info", "стоимость сессии", "/cost", module="commands.py"),
    CommandSpec(
        "stats",
        "info",
        "статистика инструментов и токенов",
        "/stats",
        module="commands.py",
    ),
    CommandSpec("balance", "info", "баланс RouterAI", "/balance", module="commands.py"),
    CommandSpec("server", "info", "диагностика сервера", "/server", module="ops.py"),
    # github
    CommandSpec(
        "clone",
        "github",
        "клонировать репозиторий",
        "/clone user/repo",
        module="github.py",
    ),
    CommandSpec(
        "ghnew",
        "github",
        "создать репозиторий на GitHub + push",
        "/ghnew <name>",
        module="github.py",
    ),
    # git
    CommandSpec(
        "worktree",
        "git",
        "создать рабочее дерево и ветку",
        "/worktree <name> <branch>",
        module="commands.py",
    ),
    CommandSpec(
        "stage",
        "git",
        "добавить выбранные файлы в индекс",
        "/stage <file1> [file2 ...]",
        module="commands.py",
    ),
    CommandSpec(
        "integrate",
        "github",
        "перенести коммиты в новую review-ветку",
        "/integrate <копия> <имя-review>",
        module="commands.py",
    ),
    CommandSpec(
        "autonomy",
        "settings",
        "показать или отозвать разрешение",
        "/autonomy [off]",
        module="commands.py",
    ),
    CommandSpec(
        "turnkey",
        "settings",
        "задача под ключ: копия, работа, проверки, отчёт",
        "/turnkey [on|off]",
        module="turnkey.py",
    ),
    CommandSpec(
        "isolate",
        "github",
        "независимая копия проекта из HEAD",
        "/isolate <имя> <ветка>",
        module="commands.py",
    ),
    CommandSpec(
        "test",
        "inspect",
        "проверка в изолированном окружении",
        "/test preflight|pytest|ruff",
        module="commands.py",
    ),
    CommandSpec(
        "commit",
        "git",
        "создать локальный коммит",
        "/commit <message>",
        module="commands.py",
    ),
    CommandSpec(
        "push",
        "git",
        "отправить текущую ветку на GitHub после подтверждения",
        "/push",
        module="commands.py",
    ),
    # inspect
    CommandSpec(
        "read",
        "inspect",
        "файл или диапазон строк",
        "/read <path> [start:end]",
        limits="200 строк (max 400)",
        module="inspect.py",
    ),
    CommandSpec(
        "grep",
        "inspect",
        "поиск по файлам",
        "/grep <pattern> [path]",
        limits="50 совпадений (max 200)",
        module="inspect.py",
    ),
    CommandSpec(
        "diff",
        "inspect",
        "git diff",
        "/diff [path]",
        limits="200 строк",
        module="inspect.py",
    ),
    CommandSpec("status", "inspect", "git status", "/status", module="inspect.py"),
    CommandSpec(
        "log",
        "inspect",
        "git log",
        "/log [-n N]",
        limits="N=10 (max 50)",
        module="inspect.py",
    ),
    # admin
    CommandSpec(
        "migrate",
        "admin",
        "миграция (dry-run/apply/revert)",
        "/migrate",
        module="migrate.py",
    ),
    CommandSpec("cancel", "admin", "прервать задачу", "/cancel", module="commands.py"),
)


def render_help_text() -> str:
    """HTML-текст справки, сгруппированный по категориям."""
    lines = ["🤖 <b>agent-coder</b> — команды", ""]
    for cat, title in CATEGORIES.items():
        specs = [s for s in COMMANDS if s.category == cat]
        if not specs:
            continue
        lines.append(f"<b>{title}</b>")
        for s in specs:
            usage = html_escape(s.usage or f"/{s.name}")
            short = html_escape(s.short)
            if s.limits:
                lines.append(f"  {usage} — {short} (лимит: {html_escape(s.limits)})")
            else:
                lines.append(f"  {usage} — {short}")
        lines.append("")
    return "\n".join(lines).rstrip()
