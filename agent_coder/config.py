"""Конфигурация agent-coder."""

import os
import sys
from pathlib import Path
from typing import ClassVar

from dotenv import load_dotenv

# BASE_DIR — до load_dotenv, чтобы .env искался относительно кода,
# а не текущей рабочей директории процесса.
BASE_DIR = Path(__file__).resolve().parent.parent

# override=False: не затирать уже установленные переменные окружения
# (приоритет у того, что реально экспортировано в shell/systemd).
load_dotenv(BASE_DIR / ".env", override=False)


_PYTEST_MARKERS = ("PYTEST_CURRENT_TEST", "PYTEST_VERSION")


def _running_under_pytest() -> bool:
    """Идёт ли прогон pytest прямо сейчас.

    ``PYTEST_CURRENT_TEST`` pytest выставляет на время каждого теста,
    ``PYTEST_VERSION`` — на весь процесс. Достаточно любого: цель —
    не пропустить прогон, а не отличить виды прогонов.

    Читаем через ``os.environ``, а не ``os.getenv``: это внутренние
    маркеры pytest, а не переменные конфигурации — тесты
    ``test_config_defaults``/``test_docs_sync`` сканируют ``getenv`` в
    config.py и потребовали бы внести их в ``.env.example`` и README.
    """
    if any(marker in os.environ for marker in _PYTEST_MARKERS):
        return True
    return "pytest" in sys.modules


def _resolve_sessions_dir(base_dir: Path) -> Path:
    """Каталог сессий с защитой боевого ``sessions/`` от тестов (A10).

    Приоритет:
    1. ``SESSIONS_DIR`` в окружении — как задано (прод, systemd, CI).
    2. Прогон pytest без явного env — временный каталог вне репозитория.
    3. Иначе — штатный ``<repo>/sessions``.

    Зачем (2): ``tests/conftest.py`` изолирует каталог, но он грузится
    только в обычном прогоне. ``pytest --noconftest`` его пропускает, и
    каждый такой прогон оставлял в боевом каталоге ~56 файлов
    (`model="m"`, `workspace="/tmp"`). Защита должна быть в коде, а не
    только в фикстуре.
    """
    explicit = os.getenv("SESSIONS_DIR")
    if explicit:
        return Path(explicit)
    if _running_under_pytest():
        import tempfile

        return Path(tempfile.mkdtemp(prefix="agent-coder-pytest-sessions-"))
    return base_dir / "sessions"


def _env_int(name: str, default: str) -> int:
    """int из переменной окружения с понятной ошибкой при кривом значении."""
    raw = os.getenv(name, default)
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{name}={raw!r} должен быть целым числом (env {name})"
        ) from exc


def _env_float(name: str, default: str) -> float:
    """float из переменной окружения с понятной ошибкой при кривом значении."""
    raw = os.getenv(name, default)
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}={raw!r} должен быть числом (env {name})") from exc


def _parse_model_history_token_limits(raw: str) -> dict[str, int]:
    """Разобрать ``model_id=tokens,...`` с понятной ошибкой конфигурации."""
    limits: dict[str, int] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        model_id, separator, value = item.partition("=")
        model_id = model_id.strip()
        if not separator or not model_id:
            raise ValueError(
                "MODEL_HISTORY_TOKEN_LIMITS должен иметь формат model_id=tokens,..."
            )
        if model_id in limits:
            raise ValueError(f"MODEL_HISTORY_TOKEN_LIMITS: повтор модели {model_id!r}")
        try:
            limits[model_id] = int(value.strip())
        except ValueError as exc:
            raise ValueError(
                f"MODEL_HISTORY_TOKEN_LIMITS[{model_id!r}]={value!r} должен быть целым числом"
            ) from exc
    return limits


def _recommended_from_fit(
    model_ids: list[str],
    fit: dict[str, list[str]],
    default: str,
) -> dict[str, str]:
    """Вывести RECOMMENDED_MODEL_BY_MODE из MODEL_IDS + MODEL_MODE_FIT.

    Первая в MODEL_IDS (порядок = приоритет), для которой mode ∈ FIT.
    Fallback — ``default`` (DEFAULT_MODEL_ID).

    Module-level, а не comprehension в теле класса: в class-body
    генератор не видит class-переменные (Python scoping) —
    NameError: name 'MODEL_IDS' is not defined.
    """
    return {
        mode: next(
            (mid for mid in model_ids if mode in fit.get(mid, [])),
            default,
        )
        for mode in ("act", "plan", "audit")
    }


class Config:
    BASE_DIR: Path = BASE_DIR

    # RouterAI
    ROUTERAI_API_KEY: str = os.getenv("ROUTERAI_API_KEY", "")
    ROUTERAI_BASE_URL: str = os.getenv(
        "ROUTERAI_BASE_URL", "https://routerai.ru/api/v1"
    )
    ROUTERAI_TIMEOUT: float = float(os.getenv("ROUTERAI_TIMEOUT", "300.0"))

    # Модели
    MODEL_MAIN: str = os.getenv("MODEL_MAIN", "deepseek/deepseek-v4.1-flash-1017")
    # Fallback для RECOMMENDED_MODEL_BY_MODE (см. telegram/handlers/project_utils.py).

    # Единый список моделей (B1): UI, роутер, дефолты.
    # Порядок и ID синхронизированы с chat_bot/chat_bot/models.py.
    # Метаданные — в `agent_coder.models._FALLBACK_CATALOG`.
    _curated_raw: str = os.getenv("CURATED_MODEL_IDS", "")
    CURATED_MODEL_IDS: ClassVar[list[str]] = [
        mid.strip() for mid in _curated_raw.split(",") if mid.strip()
    ] or [
        "deepseek/deepseek-v4.1-flash-1017",
        "anthropic/claude-haiku-5.5",
        "openai/gpt-6-luna",
        "deepseek/deepseek-v4-pro-0813",
        "openai/gpt-6.1-terra",
        "anthropic/claude-sonnet-5.5",
        "openai/gpt-6.1-sol",
        "anthropic/claude-opus-5.5",
    ]

    # Единый список моделей (B1): все модели, доступные в UI и роутере.
    # Порядок = приоритет авто-выбора (resolve берёт первую влезающую).
    # CURATED_MODEL_IDS оставлен как алиас на переходный период.
    MODEL_IDS: ClassVar[list[str]] = CURATED_MODEL_IDS

    # Доля context_limit модели, которую разрешено занимать входным токенам.
    # Если задача не влезает — модель пропускается (fallback берёт следующую).
    # 0.8 — запас на ответ и на неточность оценки токенов.
    CONTEXT_FILL_RATIO: float = _env_float("CONTEXT_FILL_RATIO", "0.8")

    # Роутер моделей: подставлять дефолт группы по режиму сессии, только
    # если пользователь не выбрал модель вручную (/model). Fallback-цепочки
    # при 429/timeout работают независимо от этого флага.
    MODEL_ROUTER_ENABLED: bool = os.getenv(
        "MODEL_ROUTER_ENABLED", "1"
    ).strip().lower() in ("1", "true", "yes", "on")

    # Модель по умолчанию (должна входить в MODEL_IDS)
    DEFAULT_MODEL_ID: str = os.getenv(
        "DEFAULT_MODEL_ID", "deepseek/deepseek-v4.1-flash-1017"
    )

    # B1: соответствие «модель → режимы, для которых подходит».
    # Один источник истины для UI-пометок 🎯 и для
    # RECOMMENDED_MODEL_BY_MODE (ниже выводится автоматически).
    # Пустой список = «универсальная, режим не указан» (разрешено,
    # не блокирует добавление новых моделей).
    # Порядок MODEL_IDS = приоритет авто-выбора (не порядок этого dict).
    MODEL_MODE_FIT: ClassVar[dict[str, list[str]]] = {
        # chat_bot fast-tier models. Keep the established mode winners while
        # exposing the same exact IDs as its runtime selector.
        "deepseek/deepseek-v4.1-flash-1017": ["act", "plan", "audit"],
        "anthropic/claude-haiku-5.5": ["act", "audit"],
        "openai/gpt-6-luna": ["plan", "act", "audit"],
        "deepseek/deepseek-v4-pro-0813": ["plan", "act"],
        "openai/gpt-6.1-terra": ["plan", "act"],
        "anthropic/claude-sonnet-5.5": [],
        "openai/gpt-6.1-sol": ["plan", "act"],
        "anthropic/claude-opus-5.5": [],
    }

    # Рекомендованная модель по режиму: ПЕРВАЯ в MODEL_IDS, для которой
    # mode ∈ MODEL_MODE_FIT[mid]. Выводится, а не задаётся руками — чтобы
    # UI-пометки 🎯 и авто-выбор (router.resolve) не разъезжались.
    # Fallback — DEFAULT_MODEL_ID, если ни одна модель не подошла (это
    # поймает validate() ниже, но код не упадёт на импорте).
    RECOMMENDED_MODEL_BY_MODE: ClassVar[dict[str, str]] = _recommended_from_fit(
        MODEL_IDS, MODEL_MODE_FIT, DEFAULT_MODEL_ID
    )

    # 2026-11-03 (weather-bot benchmark): audit — haiku-5.5.
    # v4.1-flash (B9.2g, 2026-10-23) давал широкий MINOR-охват, но
    # пропускал BLOCKER/MAJOR: weather-bot 37 файлов, 29.34₽ / 60 findings
    # / 0 BLOCKER vs haiku 11.30₽ / 40 findings / 1 BLOCKER + 5 MAJOR,
    # ×2.6 дешевле и ×2.5 быстрее. Precision выше: не подтверждает
    # by-design (README-проверка). Coverage 55% < 90% — рецепт «второй
    # прогон на непрочитанные файлы» (~16-18₽ за 90%, ×1.7 дешевле v4.1).
    # v4.1-flash остаётся в MODEL_MODE_FIT["audit"] для широкого MINOR-аудита.
    #
    # GLOBAL: применяется ко ВСЕМ проектам (agent_coder, na_shtile,
    # weather-bot, futures_3.0) — один агент, любой проект. Обоснование
    # выше — из benchmark weather-bot (2026-11-03, `fccd8f8`).
    # TODO: re-verify on na_shtile/futures (пока свой benchmark не гонялся).
    # Если per-project RECOMMENDED понадобится — выносить в отдельную
    # структуру с benchmark'ом, не менять этот словарь точечно.
    RECOMMENDED_MODEL_BY_MODE["audit"] = "openai/gpt-6-luna"
    # ACT winner (benchmark 6×3, 2026-10-24): haiku-5.5 — best
    # bootstrap signal (2/6 hard pass, 0 hard fails, fastest).
    # NOTE: fixture has testpaths bug (benchmark_target.py root
    # tests not collected) — 4/6 tasks soft-pass unverified.
    # Re-run after fixture fix; revision possible.
    RECOMMENDED_MODEL_BY_MODE["act"] = "openai/gpt-6-luna"

    # /verify: модель-верификатор по умолчанию. Не наследует
    # session.model/model_manual: цель verify — ДЕШЁВЫЙ фильтр ложных
    # findings. Для дорогой проверки — /verify <model_id> явно.
    # B9.2g verify-bench 2026-10-22: winner haiku-5.5.
    # 1.05₽/34 findings, 0 FP/FN на консенсусе, 0 галлюцинаций (audit-A 19/19).
    # glm-5.3 — 27.37₽ (26×) — заменён. glm-5.3-flash исключён (галлюцинации).
    VERIFY_MODEL_ID: str = os.getenv("VERIFY_MODEL_ID", "anthropic/claude-haiku-5.5")
    # Отдельный бюджет на verify, не съедает MAX_COST_PER_TASK.
    MAX_COST_VERIFY: float = _env_float("MAX_COST_VERIFY", "50.0")

    # /patch (B9.2): модель-исполнитель по confirmed findings. Механическая
    # задача — дешёвая модель. /patch <model> — override. Бюджет отдельный,
    # не съедает MAX_COST_PER_TASK (как MAX_COST_VERIFY).
    # B9.2g: glm-5.3 вместо deepseek v4-flash. В /verify glm следовал
    # промпту (7 итераций, 29 вердиктов); deepseek не тянет архитектурные
    # findings (B9.2: 3 прогона, 17.4₽, 2 BLOCKER не починены, ручной фикс).
    # B9.2g patch-bench 2026-10-22: winner deepseek-v4.1-flash
    # (patch-01 na_shtile: 1.88₽/50 строк/20 iter/108s). kimi не гонять
    # (50₽/патч), mimo удаляет код, qwen 0 files. env PATCH_MODEL_ID
    # для override (в .env не задан — дефолт из этой строки).
    PATCH_MODEL_ID: str = os.getenv(
        "PATCH_MODEL_ID", "deepseek/deepseek-v4.1-flash-1017"
    )
    MAX_COST_PATCH: float = _env_float("MAX_COST_PATCH", "50.0")
    # Потолок итераций /patch: обычно 5-15 на 10-15 findings. 30 — с запасом.
    MAX_PATCH_ITERATIONS: int = _env_int("MAX_PATCH_ITERATIONS", "60")
    # B9.2e: patch — механическая задача, reasoning="low" (medium даёт
    # 10-15K reasoning-токенов на сложных finding'ах без действия).
    PATCH_REASONING_EFFORT: str = os.getenv("PATCH_REASONING_EFFORT", "low")
    # Таймаут одного LLM-вызова в patch (сек). Без него при зависшем
    # провайдере цикл ждёт бесконечно.
    PATCH_CHAT_TIMEOUT: float = _env_float("PATCH_CHAT_TIMEOUT", "180.0")

    # Model catalog (кэш метаданных моделей из RouterAI)
    # TTL дискового кэша каталога моделей, часы (минимум 1)
    MODELS_CACHE_TTL: int = _env_int("MODELS_CACHE_TTL", "24")
    # Директория кэша. Пусто — использовать ~/.cache/agent-coder
    MODELS_CACHE_DIR: str = os.getenv("MODELS_CACHE_DIR", "")
    # Таймаут запроса /api/v1/models, секунды
    MODELS_API_TIMEOUT: float = _env_float("MODELS_API_TIMEOUT", "5.0")

    # Web search (встроенный в RouterAI, через plugins=[{id:web}])
    # engine: "native" (встроенный поиск провайдера) | "exa"
    # Дефолт — exa: замер 2026-11-21 на haiku-5.5, один и тот же вопрос дал
    # native 20 329 input-токенов (~0.26₽) против exa 818 (~0.04₽) при
    # одинаковом ответе — native тянет полные страницы в контекст (×16).
    WEB_SEARCH_ENGINE: str = os.getenv("WEB_SEARCH_ENGINE", "exa").strip().lower()
    WEB_SEARCH_MAX_RESULTS: int = _env_int("WEB_SEARCH_MAX_RESULTS", "5")
    # Модель для веб-поиска. Пусто — берётся активная модель сессии.
    WEB_SEARCH_MODEL: str = os.getenv("WEB_SEARCH_MODEL", "").strip()

    # Сжатие истории сессии
    # Верхняя граница input-токенов на один запрос (жёсткий потолок).
    # Без per-model override порог = min(model.context * 0.6, MAX_HISTORY_TOKENS).
    # B11.0: 60K при context=1M deepseek — 6% использования, compress
    # каждые ~7 итераций. 150K: 2.5x больше контекста, цена ~2.5x,
    # compress в 2.5x реже. env MAX_HISTORY_TOKENS для override.
    MAX_HISTORY_TOKENS: int = _env_int("MAX_HISTORY_TOKENS", "90000")
    # Опциональные per-model пороги: model_id=tokens,model_id=tokens.
    # Пусто — использовать MAX_HISTORY_TOKENS для всех моделей.
    MODEL_HISTORY_TOKEN_LIMITS: ClassVar[dict[str, int]] = (
        _parse_model_history_token_limits(
            os.getenv(
                "MODEL_HISTORY_TOKEN_LIMITS",
                "deepseek/deepseek-v4.1-flash-1017=400000,"
                "deepseek/deepseek-v4-pro-0813=400000,"
                "anthropic/claude-haiku-5.5=90000,"
                "openai/gpt-6-luna=250000,"
                "openai/gpt-6.1-terra=250000,"
                "openai/gpt-6.1-sol=250000,"
                "anthropic/claude-sonnet-5.5=400000,"
                "anthropic/claude-opus-5.5=400000",
            )
        )
    )

    # Дефолтная температура генерации (0.0–2.0). Для кода — 0.2.
    TEMPERATURE: float = _env_float("TEMPERATURE", "0.2")

    # Лимит токенов ОТВЕТА на один запрос (страховка от «улетевшей» генерации).
    # Важно: это не скидка — цена считается по фактически сгенерированным
    # токенам. Лимит ограничивает ХУДШИЙ случай: без него провайдер разрешает
    # до 128K–1M токенов выхода, и одна разболтавшаяся итерация может стоить
    # как весь остальной прогон. 0 — не отправлять (поведение провайдера).
    #
    # Передаётся как `max_tokens`: в endpoints (docs/ROUTERAI_API.md) он есть у
    # 5/5, 6/6, 49/49, 20/20 endpoint'ов, а `max_completion_tokens` — лишь у
    # 1–2 из N.
    #
    # 32768, а не меньше: в лимит упирается не только «болтовня», но и
    # аргументы tool_call. Один `write_file` на 1000 строк — это ~15K токенов
    # выхода; при лимите 8192 JSON обрезался бы и файл не записался. При этом
    # 32768 всё ещё в 4 раза ниже провайдерского максимума (128K у всех 8
    # моделей), т.е. худший случай ограничен: opus 32768×2136₽/1M ≈ 70₽ вместо
    # 273₽ без лимита.
    MAX_OUTPUT_TOKENS: int = _env_int("MAX_OUTPUT_TOKENS", "32768")
    # Модель для суммаризации старых сообщений. Должна быть в MODEL_IDS
    # (или в _FALLBACK_CATALOG). Дешёвая — для вспомогательной задачи.
    # B9.2g summary-bench 2026-10-22: winner haiku-5.5.
    # e4045517 (248 msgs, 163K tokens): 25/364 paths, 0.73₽, 1394 tok summary.
    # vs kimi 21/364 / 6.16₽ (8.4×); glm-flash 20/364 / 1.07₽.
    # ds-flash 8/364 / 0.46₽ — теряет больше половины фактов.
    # qwen 8/364 / 2.82₽ — дорого+плохо. 201K > context limit haiku
    # (~200K) — падает, для >200K fallback на kimi.
    SUMMARY_MODEL: str = os.getenv("SUMMARY_MODEL", "openai/gpt-6-luna")

    # Retention сессий по неактивности (last updated_at): старые данные удаляются
    # фоновой задачей бота раз в сутки + один раз при старте.
    SESSION_RETENTION_DAYS: int = _env_int("SESSION_RETENTION_DAYS", "30")

    # Retention медиа-вложений сессий: файлы старше N дней удаляются
    # фоновой задачей бота (раз в сутки + один раз при старте).
    MEDIA_RETENTION_DAYS: int = _env_int("MEDIA_RETENTION_DAYS", "30")

    # Service tier (приоритет обработки у провайдера)
    # flex — экономичнее (примерно −45% по контрольной пробе), медленнее;
    # при недоступности flex клиент повторяет запрос на default.
    SERVICE_TIER: str = os.getenv("SERVICE_TIER", "flex").strip().lower()

    # Retry
    MAX_RETRIES: int = int(os.getenv("MAX_RETRIES", "3"))
    RETRY_BACKOFF: float = float(os.getenv("RETRY_BACKOFF", "2.0"))

    # Агент
    DEFAULT_WORKSPACE: str = os.getenv(
        "DEFAULT_WORKSPACE", str(Path.home() / "projects")
    )
    # Каталог с шаблонами оформления проекта (pyproject-snippet.toml,
    # ci-template.yml, requirements-dev-base.in, .gitignore-base).
    MAX_ITERATIONS: int = int(os.getenv("MAX_ITERATIONS", "200"))
    MAX_ITERATIONS_PLAN: int = int(os.getenv("MAX_ITERATIONS_PLAN", "100"))
    MAX_ITERATIONS_ACT: int = int(os.getenv("MAX_ITERATIONS_ACT", "200"))
    MAX_ITERATIONS_AUDIT: int = int(os.getenv("MAX_ITERATIONS_AUDIT", "200"))

    # Авто-продолжение: сколько раз бот сам шлёт "продолжи", если агент
    # остановился на лимите, но задача не завершена.
    MAX_AUTO_CONTINUE: int = int(os.getenv("MAX_AUTO_CONTINUE", "3"))

    # Watchdog: если столько tool-результатов подряд начинаются с "Ошибка" —
    # останавливаемся, чтобы не зациклиться и не сжечь баланс.
    MAX_CONSECUTIVE_ERRORS: int = int(os.getenv("MAX_CONSECUTIVE_ERRORS", "5"))

    # Бюджет: жёсткие потолки трат. Ловят любое сжигание токенов
    # (loop на read_file, длинный аудит с автопродолжениями) — не только 429.
    MAX_COST_PER_TASK: float = _env_float("MAX_COST_PER_TASK", "200.0")
    MAX_COST_PER_SESSION: float = _env_float("MAX_COST_PER_SESSION", "300.0")

    # Watchdog прогресса: сколько итераций подряд без изменения work_state
    # и без успешной мутации (write_file/edit_file/git_commit) считать «залип».
    MAX_ITERATIONS_NO_PROGRESS: int = int(os.getenv("MAX_ITERATIONS_NO_PROGRESS", "10"))
    # ACT разрешает исследование проекта, но ограничивает последовательные
    # read-only итерации, чтобы новые пути не маскировали отсутствие выполнения.
    MAX_READ_ONLY_ITERATIONS_ACT: int = int(
        os.getenv("MAX_READ_ONLY_ITERATIONS_ACT", "20")
    )
    # Детектор повторов: столько одинаковых подряд ответов tool_calls останавливают цикл.
    MAX_IDENTICAL_CALLS: int = int(os.getenv("MAX_IDENTICAL_CALLS", "3"))

    # Защита кеша провайдера: если на большом промпте cache_read упал ниже
    # CACHE_GUARD_RATIO от размера предыдущего промпта (при том, что кеш
    # в предыдущем запросе был) — это «пропадание кеша». Подряд
    # CACHE_GUARD_STREAK таких запросов → остановка сессии (деньги жгутся
    # на полной записи префикса). CACHE_GUARD_MIN_INPUT — порог размера
    # промпта, ниже которого проверка не делается (короткие префиксы шумные).
    CACHE_GUARD_ENABLED: bool = os.getenv("CACHE_GUARD_ENABLED", "1") == "1"
    CACHE_GUARD_MIN_INPUT: int = int(os.getenv("CACHE_GUARD_MIN_INPUT", "20000"))
    CACHE_GUARD_RATIO: float = _env_float("CACHE_GUARD_RATIO", "0.5")
    CACHE_GUARD_STREAK: int = int(os.getenv("CACHE_GUARD_STREAK", "2"))

    # B9.4: дедуп findings по «файл:строка» в WorkStateHandle.update/render.
    # Схлопывает «services/pricing.py:13» и «pricing.py:13» в один
    # (оставляет более информативный: severity > длина). Default: 1 (вкл).
    WORK_STATE_DEDUP: bool = os.getenv("WORK_STATE_DEDUP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )

    # Логи
    # Зарезервировано на будущее (не используется в коде)
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # Telegram
    TELEGRAM_TOKEN: str = os.getenv("TELEGRAM_TOKEN", "")

    # GitHub integration (используется для /ghnew, /clone)
    GITHUB_TOKEN: str = os.getenv("GITHUB_TOKEN", "")
    TELEGRAM_USER_ID: int = int(os.getenv("TELEGRAM_USER_ID", "0"))
    _telegram_dirs_raw: str = os.getenv(
        "TELEGRAM_PROJECTS_DIRS",
        f"{Path.home() / 'projects'},{Path.home() / 'bots'}",
    )
    TELEGRAM_PROJECTS_DIRS: ClassVar[list[Path]] = [
        Path(p.strip()) for p in _telegram_dirs_raw.split(",") if p.strip()
    ]
    # Таймаут ожидания подтверждения опасной команды, секунды
    APPROVAL_TIMEOUT: float = float(os.getenv("APPROVAL_TIMEOUT", "900"))

    # Путь сессий
    SESSIONS_DIR: Path = _resolve_sessions_dir(BASE_DIR)

    @classmethod
    def validate(cls) -> bool:
        errors: list[str] = []
        if not cls.ROUTERAI_API_KEY:
            errors.append("ROUTERAI_API_KEY не установлен")

        if not cls.MODEL_IDS:
            errors.append(
                "MODEL_IDS пуст — задайте список моделей через .env (через запятую)"
            )
        else:
            seen: set[str] = set()
            dupes: list[str] = []
            for mid in cls.MODEL_IDS:
                if mid in seen and mid not in dupes:
                    dupes.append(mid)
                seen.add(mid)
            if dupes:
                errors.append(
                    "MODEL_IDS содержит дубли: " + ", ".join(repr(d) for d in dupes)
                )
            if cls.DEFAULT_MODEL_ID not in cls.MODEL_IDS:
                errors.append(
                    f"DEFAULT_MODEL_ID={cls.DEFAULT_MODEL_ID!r} не входит в "
                    f"MODEL_IDS={cls.MODEL_IDS!r}"
                )

            # Recommended-модели должны входить в CURATED (иначе дефолт
            # режима поставит модель, которой нет в UI/каталоге).
            for mode_name, mid in cls.RECOMMENDED_MODEL_BY_MODE.items():
                if mid not in seen:
                    errors.append(
                        f"RECOMMENDED_MODEL_BY_MODE[{mode_name!r}]={mid!r} "
                        f"не входит в MODEL_IDS"
                    )
            # RECOMMENDED[mode] должен подходить для mode по MODEL_MODE_FIT
            # (иначе 🎯 в UI противоречит FIT — источнику истины).
            for mode_name, mid in cls.RECOMMENDED_MODEL_BY_MODE.items():
                if mode_name == "verify":
                    continue
                if mode_name not in cls.MODEL_MODE_FIT.get(mid, []):
                    errors.append(
                        f"RECOMMENDED_MODEL_BY_MODE[{mode_name!r}]={mid!r} "
                        f"не подходит для режима (нет в MODEL_MODE_FIT[{mid!r}])"
                    )
            # VERIFY_MODEL_ID ∈ MODEL_IDS и подходит для audit.
            if cls.VERIFY_MODEL_ID not in seen:
                errors.append(
                    f"VERIFY_MODEL_ID={cls.VERIFY_MODEL_ID!r} не входит в MODEL_IDS"
                )
            elif "audit" not in cls.MODEL_MODE_FIT.get(cls.VERIFY_MODEL_ID, []):
                errors.append(
                    f"VERIFY_MODEL_ID={cls.VERIFY_MODEL_ID!r} не подходит "
                    f"для audit (нет в MODEL_MODE_FIT[VERIFY_MODEL_ID])"
                )

            # MODEL_MODE_FIT: ключи ∈ MODEL_IDS, режимы — известные.
            known_modes = {"act", "plan", "audit"}
            for mid, modes in cls.MODEL_MODE_FIT.items():
                if mid not in seen:
                    errors.append(
                        f"MODEL_MODE_FIT: модель {mid!r} не входит в MODEL_IDS"
                    )
                unknown_modes = [m for m in modes if m not in known_modes]
                if unknown_modes:
                    errors.append(
                        f"MODEL_MODE_FIT[{mid!r}]: неизвестные режимы "
                        + ", ".join(repr(m) for m in unknown_modes)
                    )

        # Доля контекста под входные токены: разумные границы.
        if not (0.1 <= cls.CONTEXT_FILL_RATIO <= 1.0):
            errors.append(
                f"CONTEXT_FILL_RATIO={cls.CONTEXT_FILL_RATIO} должен быть "
                "в диапазоне 0.1–1.0"
            )

        if cls.MODELS_CACHE_TTL < 1:
            errors.append(
                f"MODELS_CACHE_TTL={cls.MODELS_CACHE_TTL} должен быть >= 1 (часы)"
            )
        if cls.MODELS_API_TIMEOUT <= 0:
            errors.append(
                f"MODELS_API_TIMEOUT={cls.MODELS_API_TIMEOUT} должен быть > 0 (секунды)"
            )

        if cls.WEB_SEARCH_ENGINE not in ("native", "exa"):
            errors.append(
                f"WEB_SEARCH_ENGINE={cls.WEB_SEARCH_ENGINE!r} должен быть "
                f'"native" или "exa"'
            )
        if cls.WEB_SEARCH_MAX_RESULTS < 1:
            errors.append(
                f"WEB_SEARCH_MAX_RESULTS={cls.WEB_SEARCH_MAX_RESULTS} должен быть >= 1"
            )

        if cls.SERVICE_TIER not in ("default", "flex", "priority"):
            errors.append(
                f"SERVICE_TIER={cls.SERVICE_TIER!r} должен быть "
                f'"default", "flex" или "priority"'
            )

        if cls.MAX_HISTORY_TOKENS < 1000:
            errors.append(
                f"MAX_HISTORY_TOKENS={cls.MAX_HISTORY_TOKENS} должен быть >= 1000"
            )
        invalid_limits = {
            mid: limit
            for mid, limit in cls.MODEL_HISTORY_TOKEN_LIMITS.items()
            if limit < 1000
        }
        if invalid_limits:
            errors.append(
                "MODEL_HISTORY_TOKEN_LIMITS значения должны быть >= 1000: "
                + ", ".join(f"{mid}={limit}" for mid, limit in invalid_limits.items())
            )
        unknown_limit_models = sorted(
            set(cls.MODEL_HISTORY_TOKEN_LIMITS) - set(cls.MODEL_IDS)
        )
        if unknown_limit_models:
            errors.append(
                "MODEL_HISTORY_TOKEN_LIMITS содержит модели вне MODEL_IDS: "
                + ", ".join(unknown_limit_models)
            )
        # Проверяем максимум реально достижимых порогов активных моделей:
        # для известной модели учитываем 60% окна, иначе остаётся её cap.
        from agent_coder.model_catalog import catalog

        effective_limits = []
        for mid in cls.MODEL_IDS:
            configured = cls.MODEL_HISTORY_TOKEN_LIMITS.get(mid, cls.MAX_HISTORY_TOKENS)
            model = catalog.get(mid)
            effective_limits.append(
                min(int(model.context * 0.6), configured)
                if model and model.context
                else configured
            )
        summary_limit = max(effective_limits, default=cls.MAX_HISTORY_TOKENS)
        # Суммаризатор обязан влезать в собственный порог сжатия: old-блок
        # доходит до всего soft_limit, и если context модели меньше — сжатие
        # падает на 400 context-length уже в рантайме (после старта).
        from agent_coder.agent.compression import summary_model_problem

        problem = summary_model_problem(cls.SUMMARY_MODEL, soft=summary_limit)
        if problem:
            errors.append(problem)

        if cls.SESSION_RETENTION_DAYS < 1:
            errors.append(
                f"SESSION_RETENTION_DAYS={cls.SESSION_RETENTION_DAYS} должен быть >= 1"
            )
        if cls.MEDIA_RETENTION_DAYS < 1:
            errors.append(
                f"MEDIA_RETENTION_DAYS={cls.MEDIA_RETENTION_DAYS} должен быть >= 1"
            )

        if not (0.0 <= cls.TEMPERATURE <= 2.0):
            errors.append(
                f"TEMPERATURE={cls.TEMPERATURE} должен быть в диапазоне 0.0–2.0"
            )

        # 0 разрешён осознанно (не отправлять лимит). Отрицательный — опечатка.
        # Верхнюю границу не задаём статически: при отправке положительное значение
        # ограничивается минимальным известным endpoints.max_completion_tokens;
        # если метаданных нет, конфиг остаётся без дополнительного ограничения.
        if cls.MAX_OUTPUT_TOKENS < 0:
            errors.append(
                f"MAX_OUTPUT_TOKENS={cls.MAX_OUTPUT_TOKENS} должен быть >= 0 "
                f"(0 — не отправлять лимит)"
            )

        if errors:
            raise ValueError("\n".join(f"❌ {e}" for e in errors))
        return True


config = Config()
