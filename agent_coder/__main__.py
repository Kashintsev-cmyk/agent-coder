"""CLI: одиночный запуск и REPL."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from agent_coder import __version__
from agent_coder.agent.loop import AgentLoop, LoopEvents, summarize_result
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session, format_stats
from agent_coder.config import config
from agent_coder.llm.client import LLMClient
from agent_coder.tools import build_registry
from agent_coder.ui import terminal as ui


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="agent-coder", description="CLI coding agent")
    p.add_argument("task", nargs="?", help="Задача. Если не указана — REPL")
    p.add_argument("--cwd", default=config.DEFAULT_WORKSPACE, help="Рабочая директория")
    p.add_argument(
        "--project",
        default="",
        help="Логическое имя проекта (provenance в session.json, B2)",
    )
    p.add_argument(
        "--model",
        default=None,
        help="Модель RouterAI (по умолчанию — config.DEFAULT_MODEL_ID). "
        "Явный --model ставит model_manual=True (роутер не перекрывает).",
    )
    p.add_argument(
        "--plan", action="store_true", help="Устаревший флаг; PLAN — единственный режим"
    )
    p.add_argument("--yolo", action="store_true", help="Без подтверждений")
    session_flags = p.add_mutually_exclusive_group()
    session_flags.add_argument(
        "--resume", metavar="ID", help="Возобновить сессию по ID"
    )
    session_flags.add_argument(
        "--fork", metavar="ID", help="Новая сессия с workspace и контекстом исходной"
    )
    p.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Переопределить общий лимит итераций",
    )
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--version", action="version", version=f"agent-coder {__version__}")
    session_flags.add_argument(
        "--continue",
        dest="continue_last",
        action="store_true",
        help="Продолжить последнюю сессию для этой workspace",
    )
    return p.parse_args()


def _events() -> LoopEvents:
    return LoopEvents(
        on_assistant_text=ui.print_assistant_text,
        on_tool_call=ui.print_tool_call,
        on_tool_result=ui.print_tool_result,
        on_usage=ui.print_usage,
        on_error=ui.print_error,
        request_approval=ui.ask_approval,
    )


async def run_once(args: argparse.Namespace, session: Session) -> int:
    client = LLMClient()
    try:
        await client.start()
        loop = AgentLoop(
            client=client,
            registry=build_registry(),
            session=session,
            events=_events(),
            yolo=args.yolo or session.yolo,
        )
        result = await loop.run(args.task)
        ui.print_task_summary(summarize_result(result), completed=result.completed)
        ui.print_total_usage(session.total_usage, session.request_count)
        session.save()
        return 0 if result.completed else 1
    finally:
        try:
            await client.close()
        except Exception as e:
            logging.getLogger(__name__).warning("client.close() failed: %s", e)


async def run_repl(args: argparse.Namespace, session: Session) -> int:
    client = LLMClient()
    try:
        await client.start()
        registry = build_registry()
        ui.print_banner(
            session_id=session.id,
            workspace=session.workspace,
            model=session.model,
            mode=session.mode.value,
        )
        ui.print_current_session(session)
        ui.print_info("Напиши задачу или /help для списка команд.")

        while True:
            try:
                line = ui.print_user_prompt(session.mode.value)
            except (EOFError, KeyboardInterrupt):
                break

            line = line.strip()
            if not line:
                continue

            continuation = line.lower() == "/continue"
            if line.startswith("/") and not continuation:
                if await _handle_slash(line, session):
                    break
                continue

            loop = AgentLoop(
                client=client,
                registry=registry,
                session=session,
                events=_events(),
                yolo=args.yolo or session.yolo,
            )
            try:
                result = await loop.run(
                    "продолжи" if continuation else line, continuation=continuation
                )
                ui.print_task_summary(
                    summarize_result(result), completed=result.completed
                )
            except KeyboardInterrupt:
                ui.print_info("Прервано.")
            session.save()

        ui.print_info(f"\nСессия сохранена: {session.id}")
        ui.print_info(f"Возобновить: agent-coder --resume {session.id}")
        return 0
    finally:
        try:
            await client.close()
        except Exception as e:
            logging.getLogger(__name__).warning("client.close() failed: %s", e)


async def _handle_slash(line: str, session: Session) -> bool:
    parts = line[1:].split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1] if len(parts) > 1 else ""

    if cmd in ("exit", "quit", "q"):
        return True
    if cmd == "help":
        _print_help()
    elif cmd in ("plan", "act"):
        session.mode = Mode.PLAN
        ui.print_info("PLAN — единственный режим; работа с кодом доступна.")
    elif cmd == "cost":
        ui.print_total_usage(session.total_usage, session.request_count)
    elif cmd == "stats":
        ui.print_info(format_stats(session))
    elif cmd == "session":
        ui.print_current_session(session)
    elif cmd == "sessions":
        ui.print_sessions_list(Session.list_all())
    elif cmd == "title":
        if not arg:
            ui.print_info(f"Текущий заголовок: {session.title}")
        else:
            session.rename(arg)
            session.save()
            ui.print_success(f"Заголовок: {session.title}")
    elif cmd == "switch":
        if not arg:
            ui.print_error("Укажи ID: /switch <id>")
        else:
            other = Session.load(arg.strip())
            if other is None:
                ui.print_error(f"Сессия не найдена: {arg}")
            else:
                session.__dict__.update(other.__dict__)
                ui.print_success(f"Переключено на {session.id}: {session.title}")
                ui.print_current_session(session)
    elif cmd == "tier":
        if not arg:
            ui.print_info(f"Тариф: {session.effective_model_settings()[2]}")
        else:
            try:
                value = arg.strip().lower()
                session.set_service_tier("" if value == "auto" else value)
            except ValueError as exc:
                ui.print_error(str(exc))
            else:
                session.save()
                ui.print_success(f"Тариф: {session.effective_model_settings()[2]}")
    elif cmd == "verbosity":
        from agent_coder.model_catalog import catalog
        from agent_coder.models import default_verbosity_for, verbosity_levels_for

        model = catalog.get(session.model)
        levels = verbosity_levels_for(session.model, bool(model and model.verbosity))
        level = arg.strip().lower()
        if level == "auto":
            session.set_verbosity(
                default_verbosity_for(session.model), user_selected=False
            )
            session.save()
        elif level and level in levels:
            session.set_verbosity(level)
            session.save()
        elif level:
            ui.print_error(f"Доступные значения: {', '.join(['auto', *levels])}")
        ui.print_info(f"Verbosity: {session.verbosity or 'не отправляется'}")
    elif cmd == "model":
        _model_picker(session)
    elif cmd == "reasoning":
        _reasoning_picker(session)
    elif cmd == "yolo":
        if arg and arg.strip().lower() not in ("on", "off"):
            ui.print_error("Использование: /yolo (toggle) или /yolo on|off")
        else:
            session.yolo = (arg.strip().lower() == "on") if arg else not session.yolo
            session.save()
            if session.yolo:
                ui.print_success("⚡ YOLO включён: опасные операции без подтверждения.")
            else:
                ui.print_success("🔒 YOLO выключен: подтверждения включены.")
    elif cmd == "clear":
        session.messages = []
        session.tool_result_meta.clear()
        session.reset_context_calibration()
        ui.print_success("История очищена (стоимость сохранена).")
    elif cmd == "history":
        _print_history(session)
    else:
        ui.print_error(f"Неизвестная команда: /{cmd}. /help для справки.")
    return False


CLI_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/plan, /act", "устаревшие алиасы; PLAN — единственный режим"),
    ("/session", "текущая сессия"),
    ("/sessions", "список всех сессий"),
    ("/title <text>", "задать заголовок"),
    ("/switch <id>", "переключиться на сессию"),
    ("/clear", "очистить историю"),
    ("/cost", "стоимость сессии"),
    ("/stats", "инструменты и токены сессии"),
    ("/model", "выбрать модель"),
    ("/tier [default|flex|priority]", "тариф сессии"),
    ("/continue", "продолжить незавершённую задачу"),
    ("/reasoning", "уровень рассуждений"),
    ("/verbosity [auto|low|medium|high]", "подробность ответа"),
    ("/yolo [on|off]", "без подтверждений опасных операций"),
    ("/history", "последние сообщения"),
    ("/help", "справка"),
    ("/exit, /quit, /q", "выход"),
)


def _print_help() -> None:
    lines = ["PLAN — единый режим исследования и правок", ""]
    width = max(len(name) for name, _ in CLI_COMMANDS)
    for name, desc in CLI_COMMANDS:
        lines.append(f"  {name:<{width}} — {desc}")
    ui.print_info("\n".join(lines))


def _print_history(session: Session) -> None:
    for msg in session.messages[-20:]:
        role = msg.get("role")
        content = str(msg.get("content") or "")[:200]
        ui.print_info(f"[{role}] {content}")


def _model_picker(session: Session) -> None:
    from agent_coder.model_catalog import catalog
    from agent_coder.models import get_model_name

    models = catalog.all()
    ui.print_info(
        f"\nТекущая модель: {get_model_name(session.model)} ({session.model})\n"
    )
    ui.print_info("Доступные модели:")
    for i, m in enumerate(models, 1):
        mark = "*" if m.id == session.model else " "
        ui.print_info(
            f"  {mark} {i:2}. {m.name:<25} "
            f"· {m.input_price:.1f}/{m.output_price:.0f}₽ · {m.context // 1000}k · {m.tag}"
        )
    choice = ui.console.input("\nНомер модели [Enter — отмена]: ").strip()
    if not choice:
        return
    try:
        idx = int(choice) - 1
        m = models[idx]
    except (ValueError, IndexError):
        ui.print_error("Неверный номер")
        return
    session.set_model(m.id)
    session.messages = []
    session.tool_result_meta.clear()
    session.reset_context_calibration()
    session.save()
    ui.print_success(f"Модель: {m.name} ({m.id}), история очищена")


def _reasoning_picker(session: Session) -> None:
    from agent_coder.model_catalog import catalog
    from agent_coder.models import reasoning_levels_for

    catalog_model = catalog.get(session.model)
    levels = reasoning_levels_for(
        session.model, bool(catalog_model and catalog_model.reasoning_effort)
    )
    if not levels:
        ui.print_error(f"Модель {session.model} не поддерживает настройку reasoning")
        return

    ui.print_info(f"\nТекущий reasoning: {session.reasoning_effort}\n")
    if "none" in levels:
        ui.print_info(
            "Примечание: none проверен на отдельных маршрутах RouterAI; "
            "другой endpoint может его игнорировать.\n"
        )
    for i, level in enumerate(levels, 1):
        mark = "*" if level == session.reasoning_effort else " "
        ui.print_info(f"  {mark} {i}. {level}")
    choice = ui.console.input("\nНомер [Enter — отмена]: ").strip()
    if not choice:
        return
    try:
        idx = int(choice) - 1
        level = levels[idx]
    except (ValueError, IndexError):
        ui.print_error("Неверный номер")
        return
    session.set_reasoning(level)
    session.save()
    ui.print_success(f"Reasoning: {level}")


def main() -> int:
    args = parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config.validate()
    # --max-iterations применяется ко всем режимам, ТОЛЬКО если указан явно.
    # Иначе используем режимные лимиты PLAN/ACT из .env.
    if args.max_iterations is not None:
        if args.max_iterations < 1:
            ui.print_error("--max-iterations должен быть >= 1")
            return 2
        config.MAX_ITERATIONS = args.max_iterations

    workspace = str(Path(args.cwd).resolve()) if not args.fork else ""
    if not args.fork and not Path(workspace).is_dir():
        ui.print_error(f"Директория не найдена: {workspace}")
        return 2

    if args.fork:
        session = Session.fork(args.fork, model=args.model)
        if session is None:
            ui.print_error(f"Исходная сессия или её workspace недоступны: {args.fork}")
            return 2
        ui.print_info(f"Новая сессия {session.id} из {args.fork}: {session.workspace}")
    elif args.resume:
        session = Session.load(args.resume)
        if session is None:
            ui.print_error(f"Сессия не найдена: {args.resume}")
            return 2
        ui.print_info(f"Возобновлена сессия {session.id}: {session.title}")
    elif args.continue_last:
        session = Session.latest(workspace=workspace)
        if session is None:
            ui.print_error(f"Нет сессий для {workspace}. Создаю новую.")
            session = Session.new(
                workspace=workspace,
                model=args.model or config.DEFAULT_MODEL_ID,
                model_manual=args.model is not None,
                mode=Mode.PLAN,
                project=args.project,
            )
        else:
            ui.print_info(f"Продолжаем сессию {session.id}: {session.title}")
    else:
        session = Session.new(
            workspace=workspace,
            model=args.model or config.DEFAULT_MODEL_ID,
            model_manual=args.model is not None,
            mode=Mode.PLAN,
            project=args.project,
        )

    try:
        if args.task:
            rc = asyncio.run(run_once(args, session))
        else:
            rc = asyncio.run(run_repl(args, session))
    except KeyboardInterrupt:
        ui.print_info("\nПрервано.")
        rc = 130

    return rc


if __name__ == "__main__":
    sys.exit(main())
