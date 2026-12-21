# FINDINGS — архитектурные находки и долги

Baseline: 2026-10-18, после self-migration `ai_image_bot` и переноса
инфраструктуры в `agent-coder`. Обновлять при закрытии/появлении пунктов.

Общие инициативы и приоритеты проекта: [`ROADMAP.md`](ROADMAP.md).

> **Примечание об актуальности:** это исторический реестр находок. Статусы и ссылки на старые коммиты отражают состояние на дату соответствующего аудита и не гарантируют, что пункт открыт сейчас. Перед исправлением повторно проверь код и тесты. Активные задачи ведутся только в [`ROADMAP.md`](ROADMAP.md).

Поля: **ID | severity | what | fix | status | source**.
Severity: major (ломает цикл/данные), minor (долг/неудобство).

## Инфраструктура агента

| ID | sev | what | fix | status | source |
|---|---|---|---|---|---|
| V2-01 | major | Фиктивный lock и smoke без импорта скрывали неготовое окружение | Отдельный bootstrap, uv sync --locked, проверка импорта | исправлено в ветке v2 | scaffold |
| V2-02 | major | Checker определял Python по подстроке и пропускал dependency-groups | Разбор спецификаторов Python, проверка групп dev и src | исправлено в ветке v2 | checker |
| S1/F10 | major | `_migrations/generate.py` импортировал приватные `_collect_issues`/`_summarize` | публичный `agent_coder.standard` (adapter; ядро не переписано — отдельный ACT) | **done** `40fa7aa` | arch review |
| S2/F1/D9 | major | `generate.py` перетирает ручные `## Deferred`/`## Done` | `state.json` (machine) + `notes.md` (manual), `.md` — view; либо маркеры `<!-- BEGIN manual -->` | **done** `3d21b50` (render) + `7e11186` (state) + `3171837` (CLI) + `77d9736` (TG); generate.py удалён (`3266021`) | ai_image_bot 2026-10-18 |
| S3 | major | agent-coder не знал про `_shared-dev`/`_migrations` | templates в пакете, state в `~/.agent-coder/` (шаги 2–3) | partial: templates `80c6e9f` | arch review |
| S4/F15 | major | fix-hints — текст, ACT не мог применить по id | `FixSpec` (issue_id, kind, hint) в `standard/fixes.py` | **done** `40fa7aa` | arch review |
| S5/F2 | major | `BOTS_DIR` хардкод в `generate.py` | `standard/paths.py`, env `AGENT_CODER_BOTS_DIR` | **done** `40fa7aa` | arch review |
| S6/F11 | major | bootstrap с 0 отсутствует как tool | `tools/scaffold_project.py` + CLI `scaffold` | **done** `d95afd7` (core) + `3e88e4f` (CLI) + `f7f6ce4` (/new, B) | arch review |
| S7/F14 | minor | `MANUAL_NOTES` в `generate.py` — второй источник | убрать, notes в `notes.md` | **closed** (MANUAL_NOTES не найден в коде; единый источник — `standard/notes.py` → `<project>.notes.md`) | arch review |

## Агентный цикл и память

| ID | sev | what | fix | status | source |
|---|---|---|---|---|---|
| A1 | major | tool-выводы 85–95% контента; худший случай — 3 062 201 симв. в одной сессии (search/grep), модель зависала; всё уезжало в LLM каждый запрос и оплачивалось | per-tool extraction (без LLM: regex + head/tail + счётчики) + полный текст в `history_archive` (search_history) + `format_for_summary` через `extract(2048)` | **done** `ff28184` (extract+loop) + `af226b5` (compression) + `5974e69` (фикстуры, агрессивные дефолты; 93.5% взвешенно, 71–79% per-fixture) | session 2026-10-19 |
| A2 | major | error-path `_append_tool_result` (`tool is None` / `not allowed` / `rejected`) не сохранял сессию на диск — только success-path | `save()` внутрь `_append_tool_result` (одна точка, покрывает все 4 call-site) | **done** `ff28184` | session 2026-10-19 |
| A3 | major | `run_command` с heredoc (`python3 - <<'PYEOF'`): `exit code: N` на строке 50+, форматер сохранял только первые 2 строки → терялся. Найдено на реальных фикстурах, синтетика не ловила | `exit code` regex всегда; `$ cmd` обрезается до 200 симв. (`[команда сокращена]`); stdout/stderr маркеры сохраняются | **done** `5974e69` | session 2026-10-19 |
| A4 | minor | `git_diff` режет тело через `_truncate(MAX_OUTPUT)` **до** extract → `+N -M` недосчитывает на огромных diff'ах | детект маркера `_truncate` → header помечается «неполные: точные — search_history»; целый diff — без пометки. На реальных фикстурах усечение не воспроизводится (страховка) | **done** (отдельный коммит после `2776d10`) | session 2026-10-19 |
| A5 | major | модель «искала заново» после compress: детали теряются LLM-суммаризацией, structured memory нет. Подтверждено на реальных сессиях (галлюцинации, повторный поиск) | `Session.work_state` (user_requests/findings/done/todo/open_questions) + tool `update_work_state` (точечный patch: set/+/−) + `[WORK_STATE]` в system prompt **каждую итерацию** + правило 14 в `SYSTEM_ACT` | **done** `f3e879e` | session 2026-10-19 |
| A6 | major | `compress()` терял факты: LLM-narrative + нет детерминированного скелета; work_state-факты, которых нет в transcript, ложно помечались `(не подтверждено)` | work_state как скелет: `[ИЗВЕСТНЫЕ ФАКТЫ]` для LLM + детерминированный suffix после валидатора (не LLM-генерирован); `_validate_summary(extra_known=...)` | **done** `d102286` | session 2026-10-19 |
| A7 | major | AUDIT не видел work_state: `system_prompt()` делал ранний return `build_audit_prompt()` до инъекции `[WORK_STATE]`, правила про `update_work_state` не было в `audit_standard.md`. На живой аудит-сессии `93108d9a` — 11 сжатий, `work_state_items=0` (самый дорогой режим: 300 итераций × 3 автопродолжения) | единое правило `_WORK_STATE_RULE` (одна константа, не копии) инжектится в PLAN/ACT/AUDIT + блок `[WORK_STATE]`; из `SYSTEM_ACT` правило 14 убрано (один источник); AUDIT без `_with_rules` (вариант a) | **done** `0ed979b` | session 2026-10-19 |
| A8 | major | три риска после A1–A7: (1) `MIN_OLD_SHARE` блокировал сжатие при огромном recent (несколько `read_file` по 80–200 КБ) → old копится, loop может упереться; (2) `read_file.MAX_BYTES=200k` → одно чтение ~51k токенов (85% soft); (3) `MAX_ITERATIONS_AUDIT=300 × 4 = 1200` итераций за запуск — дорого | (1) аварийный режим: total > soft×2 И old ≥ 3000 → сжимать принудительно; (2) MAX_BYTES 200k→80k (~20k токенов); (3) AUDIT 300→200 (800 макс) | **done** `3d1d70f` + `a499783` + `983560b` | session 2026-10-19 |
| A9 | major | аудит `93108d9a` сжёг ~1000₽ с нулевым результатом: (1) loop на `read_file` — watchdog по ошибкам молчал (результат «успешный»); (2) ротация моделей при 429/timeout множила расход (итерация × 3 модели); (3) не было потолка трат | (1) бюджетные cap `MAX_COST_PER_TASK=200₽` / `MAX_COST_PER_SESSION=300₽`; (2) ротация убрана: 429/timeout → стоп `provider_error` (сессия сохранена, продолжение кнопкой), 402 → `LLMError(retryable=False)`; (3) watchdog «нет прогресса» `MAX_ITERATIONS_NO_PROGRESS=10` (прогресс = изменение work_state или успешный мутирующий tool) | **done** (коммит в сессии 2026-10-19) | session 2026-10-19 |
| A10 | major | рассинхрон UI и истории при смене режима: `/mode audit` менял только `session.mode`, `session.model` оставался deepseek-v4-flash; UI показывал deepseek, роутер при запуске подменял на kimi. Плюс `Session.new(model=MODEL_MAIN)` при создании AUDIT-сессии сразу ставил coding-модель | `config.RECOMMENDED_MODEL_BY_MODE` (рекомендация, не ограничение) + `_apply_recommended_model` при смене режима (обе точки) + `Session.new` по режиму; `model_manual=True` не перекрывается; валидация recommended ∈ CURATED. Группы/роутер не тронуты (единый `MODEL_IDS` — отдельный ACT) | **done** (коммит в сессии 2026-10-19) | session 2026-10-19 |
| A11 | major | прогон `pytest --noconftest` (так запускает `run_checks`) не грузит `tests/conftest.py` → `SESSIONS_DIR` не изолирован → каждый прогон оставлял в боевом `sessions/` ~56 файлов (`model="m"`, `workspace="/tmp"`, `messages=[]`). Замер: 341 → 397 за один прогон; всего накопилось 66 таких файлов + 122 с пустым title | изоляция — в коде, а не только в фикстуре: `config._resolve_sessions_dir()` (SESSIONS_DIR из env → уважается; прогон pytest без env → `tempfile.mkdtemp()`; иначе `<repo>/sessions`) + `_running_under_pytest()` (маркеры читаются через `os.environ`, чтобы не попасть в `.env.example`/README) | **done** (дельта 341→397 стала 0; `tests/test_sessions_dir_guard.py`, 5 тестов) | session 2026-11-20 |
| A12 | major | `Session.save()` на «лёгкой» сессии из `list_all()`/`from_meta()` (объект без `messages`/`read_paths`/`work_state`) затирал историю файла на диске пустым списком. Следы: сессия `a6a74ebf` — `cost=75.99₽`, `messages=0`, при заполненном `work_state`; ещё 11 записей «cost>1 при request_count=0» | `Session._light` (флаг происхождения: `repr=False, compare=False, init=False`, из `to_dict()` вырезается) выставляется в `from_meta()`; `save()` на light-сессии бросает `RuntimeError` с указанием на `Session.load(id)` | **done** (`tests/test_session_light_save_guard.py`, 5 тестов) | session 2026-11-20 |
| A13 | major | `telegram_state.json` лежит в `SESSIONS_DIR` рядом с сессиями. `list_all()` считал его сессией (`glob *.json` минус `index.json`), а `rebuild()` пропускал → счётчики на диске и в индексе не сходились НИКОГДА → полная пересборка индекса (ре-парс всех файлов) при каждом `/sessions`, `/open`, `cb_sessions_page`. Замер: 0.294s на первый вызов после починки, 0.002s повторный | `session_index.NON_SESSION_FILES` + `is_session_file(name)` — единый предикат для `list_all()` и `rebuild()` (одно место, а не два разных условия) | **done** (`tests/test_session_index_non_session_files.py`, 3 теста; rebuild на каждом вызове → 0) | session 2026-11-20 |
| A14 | major | `/sessions` и пагинация (`cb_sessions`, `cb_sessions_page`) показывали **весь** каталог сессий без привязки к чату: 346 сессий = 44 страницы карусели, из них 203 — мусор от pytest (`workspace=/tmp`, `model="m"`), остальные неотличимы от своих. Юзер листал чужой каталог и попадал в пустые сессии (`messages=0`) → выглядело как «после рестарта пропала история» (`/current`, `/cost`, `/mode` при этом работали верно — они берут активную сессию из `telegram_state.json`). Данные целы: `Session.load()` по всем 346 — 0 ошибок, cost индекс/файл — 0 расхождений | владелец сессии: `Session.chat_id` (0 = неизвестен: legacy/CLI) + `Session.new(chat_id=)`, прокинут из `_create_session`; `SessionMeta.chat_id`/`project` в sidecar (`INDEX_VERSION=2` → старый индекс пересобирается сам); `list_all(chat_id=)`/`latest(chat_id=)` фильтруют, хендлеры передают `message.chat.id`; одноразовый `Session.backfill_chat_id()` на старте бота (мусор `/tmp` намеренно остаётся без владельца) + `scripts/backfill_chat_id.py` (dry-run по умолчанию). Итог: 346 → 142 своих, 44 → 18 страниц | **done** (`tests/test_session_chat_id.py`, 23 теста; полный pytest 1273 passed; ruff/bandit чисто; миграция применена на 143 сессиях) | session 2026-11-20 |
| A15 | major | 203 сессии-фикстуры pytest (`workspace=/tmp`) остались на диске после фикса A11 — файлы уже были, код их больше не создаёт. Существующий `cleanup_cheap_sessions.py` их **не берёт**: критерий там — цена, а 21 из 203 дороже 1₽, и 196 имеют непустой `work_state` (`findings: f0,f1,f2` — литералы фикстуры), т.е. попадают под «ценное, не удалять». `--no-keep-valuable` тоже не годится: он сносит и настоящие дешёвые сессии юзера | критерий — происхождение, не цена: `scripts/cleanup_scrap_sessions.py` (только `session_index.is_scrap_workspace()`, т.е. workspace в tempdir); `Session.delete()` как в UI (json, archive, audits, media, индекс); бэкап json в `sessions/.cleanup-backup-<ts>/` (откат — копирование обратно), `--dry-run`/`--no-backup`. Чистка выполнена: 203 сессии / 233 файла, осталось 143 (у всех `chat_id=201821839`), 0 битых; проверено после прогона — `sessions/*.json` без записи в индексе нет, сирот в `sessions/archive` чистка не оставила (155 сиротских `.jsonl` имеют mtime не позже 14:31, т.е. появились от удалений ДО этой сессии, все по 0–2 КБ) | **done** (`tests/test_cleanup_scrap_sessions.py`, 5 тестов; полный pytest 1281 passed; ruff чисто) | session 2026-11-20 |
| A16 | major | смена режима (`/mode`, кнопка режима в меню сессии, CLI `/plan` `/act` `/audit`) обнуляла `session.messages` — юзер терял контекст диалога, хотя режим влияет только на system prompt и набор инструментов, а system prompt пересобирается на каждом запуске (`AgentLoop._refresh_system_prompt`) | убран `session.messages = []` во всех четырёх местах (`commands.py` cmd_mode/cb_mode, `__main__.py` plan/act/audit); новое поле/флаг не вводилось — достаточно не стирать | **done** (`tests/test_mode_switch_keeps_history.py`, 3 теста: Telegram cmd, Telegram callback, CLI; проверено, что на старом коде 2 из 3 падают) | session 2026-11-20 |
| A18 | major | `/models` отдаёт АГРЕГАТ `supported_parameters` по всем провайдерам, и он может обещать параметр, которого нет ни у одного endpoint: `reasoning_effort` заявлен у всех 8 curated-моделей, а в `/models/{id}/endpoints` — 0/N у haiku/gpt-6-*/sonnet/opus, 11/49 у deepseek-flash, 1/20 у deepseek-v4-pro (`agg ⊃ union`). Код отправлял параметр безусловно (`Session.reasoning_effort="medium"` по умолчанию), UI показывал уровень, который ни на что не влияет (probe 2026-11-21: RouterAI молча игнорирует, HTTP 200, жёсткого 400 нет) | (1) `model_catalog._refresh_endpoints`/`_merge_endpoints`: capability-флаги считаются по ПЕРЕСЕЧЕНИЮ endpoint'ов (балансировщик может увести на любой), `web_search` — по объединению (важно, есть ли поиск хоть где-то); graceful failure — недоступность endpoints не роняет каталог; (2) `client._supports(model, cap)` + гейт `reasoning_effort`/`verbosity` в `_build_request_kwargs` (`None` = модель неизвестна → legacy); (3) UI: меню/команда `/reasoning` и кнопка сессии гейтятся по `reasoning_effort`, а не `reasoning` | **done** (`tests/test_model_catalog.py`, `tests/test_model_profiles.py`, `tests/test_web_search.py`) | session 2026-11-21 |
| A19 | major | Long-context тир был захардкожен под одну модель: `TIER_THRESHOLD_TOKENS=100_000`, `TIER_FACTOR=5.0` применялись ко ВСЕМ моделям. Реальные тиры разные: haiku >100K вход и выход ×5; gpt-6-luna/terra/sol >272K вход ×2, а ВЫХОД только ×1.5; у deepseek-*, sonnet-5.5, opus-5.5 тиров нет вовсе. Оценка стоимости на gpt-6* завышалась в 2.5 раза, на deepseek — в 5 раз выше реального порога | тиры парсятся из `/models/{id}/endpoints` → `variable_pricings[type=prompt-threshold]` в `ModelInfo.tier_threshold`/`tier_input_factor`/`tier_output_factor` (три состояния: `None` = endpoints нет → legacy-пара; `0` = тира нет; `>0` = порог). `compression._tier_factors()` применяет множители раздельно ко входу и выходу. `_FALLBACK_CATALOG` заполнен реальными значениями из API | **done** (`tests/test_cost_growth.py`, `tests/test_compression.py`; матрица и ловушки — `docs/ROUTERAI_API.md`) | session 2026-11-21 |
| A20 | major | сессионный «🌐 Web search» (`/web_toggle`, `session.web_search`) не работал вовсе: `_build_request_kwargs` клал `plugins` в top-level kwargs, а `AsyncCompletions.create` такого параметра не знает → `TypeError: unexpected keyword argument 'plugins'` на каждом запросе с включённым поиском. Баг маскировался тестом: `tests/test_client_kwargs_compat.py` держал `KNOWN_EXTENSIONS = {"plugins"}` с комментарием «проверено на проде» — проверка сигнатуры SDK просто исключала этот ключ из проверки. Найден живым прогоном нового инструмента `web_search`, не тестами (1360 passed) | `plugins` → `kwargs.setdefault("extra_body", {})["plugins"]` (провайдерские поля только через `extra_body`); `KNOWN_EXTENSIONS = set()` — белый список убран, теперь любой модельный kwarg проверяется по сигнатуре SDK; 3 теста в `tests/test_llm_client.py` переведены на `extra_body.plugins`. Замер: `engine=native` 20 329 input-токенов (~0.26₽), `engine=exa` 818 (~0.04₽), `web_search_options={}` 1 284 (~0.05₽) — native дороже в 16 раз при том же ответе | **done** (`tests/test_llm_client.py`, `tests/test_client_kwargs_compat.py`, `tests/test_web_search.py`; замеры — `docs/ROUTERAI_API.md` §5) | session 2026-11-21 |
| A21 | major | лимит токенов ответа не отправлялся вообще (`grep max_tokens` по `agent_coder/` — только парсинг каталога): каждая итерация могла сгенерировать до провайдерского максимума, 128K у всех 8 моделей. Худший случай на opus: 128K × 2136₽/1M ≈ 273₽ за один ответ. Плюс `WEB_SEARCH_ENGINE` по умолчанию был `native`, который тянет полные страницы в контекст: замер на один и тот же вопрос — 20 329 input-токенов (~0.26₽) против 818 у `exa` (~0.04₽), ответ идентичный, т.е. ×16 переплаты за поиск | (1) `config.MAX_OUTPUT_TOKENS` (default 32768) → `max_tokens` в `_build_request_kwargs` (передаётся именно `max_tokens`, а не `max_completion_tokens`: по endpoints он поддержан у 5/5, 6/6, 49/49, 20/20 против 1–2 из N; живой probe — все 8 моделей приняли). Значение 32768, а не меньше: в лимит упираются аргументы tool_call (`write_file` на 1000 строк ≈15K токенов выхода), при 8192 JSON обрезался бы; (2) `WEB_SEARCH_ENGINE` default `native` → `exa`; (3) валидация `MAX_OUTPUT_TOKENS` (`<0` — ошибка, `0` — осознанно не отправлять) | **done** (`tests/test_llm_client.py`: default/explicit/zero; замеры — `docs/ROUTERAI_API.md` §5) | session 2026-11-21 |
| A22 | major | `max_prompt_tokens` провайдера игнорировался: `router.max_input_tokens` считал лимит только как `context * CONTEXT_FILL_RATIO`. У gpt-6* `context=1_050_000` (→ 840 000), но провайдер принимает вход лишь до 922 000 — при других данных (max_prompt < context×0.8) задача считалась бы влезающей, а провайдер вернул бы 400 уже после оплаты промпта. Плюс `time-of-day` тариф не учитывался вовсе: у deepseek ночная ставка ×0.5, пиковая ×2.0 — оценка стоимости расходилась с реальным счётом в 2 раза | (1) `ModelInfo.max_prompt_tokens` парсится из `/endpoints` (`min` по провайдерам), `router.max_input_tokens` = `min(context*fill_ratio, max_prompt_tokens)`; (2) `ModelInfo.tod_windows` + `model_catalog._extract_tod` (сотни часов → часы, `utc_end=0` → 24, отсутствие `utc_days` → все дни) + `compression._tod_factors`; `model_price(when=...)` принимает момент UTC. **Честное ограничение:** окна принадлежат конкретному провайдеру, а цена `/models` — другому; на 2026-11-21 базы не совпали ни у одной из 8 моделей (flash: 4.70 ₽ от Sail против окон BytePlus 35.26 ₽), поэтому множитель применяется только при совпадении базы и иначе = 1.0 — фича работает, но на текущих данных дремлет | **done** (`tests/test_tod_pricing.py`, 18 тестов; `tests/test_router.py` +2; см. B7) | session 2026-11-21 |
| A29 | major | `router.max_input_tokens` ограничивал задачу по агрегированному `/models.context_length` и `max_prompt_tokens`, игнорируя меньший `context_length` отдельных endpoint'ов; задача могла попасть к endpoint с меньшим контекстом и завершиться ошибкой | `ModelInfo.endpoint_context_length` агрегирует минимум положительных `endpoints[].context_length`; router ограничивает вход по `min(/models.context_length, endpoint_context_length) * CONTEXT_FILL_RATIO`, затем учитывает `max_prompt_tokens`; неизвестный endpoint context сохраняет прежнее поведение. API гарантирует наличие endpoint-specific поля, но не гарантирует выбор endpoint по нему; живой probe не проводился | исправлено локально; целевые тесты `test_router.py` и `test_provider_pricing.py` проходят | сверка документации RouterAI, 2026-12-05 |
| A32 | minor | CLI `--model` не ставил `model_manual=True`: явный выбор модели перекрывался роутером при `MODEL_ROUTER_ENABLED=1`, в Telegram `setmodel` флаг ставил — поведение режимов расходилось | `__main__.py:658,669` передают `model_manual=args.model is not None`; регресс-тест `tests/test_recommended_model.py` | **done** (код уже исправлен; AGENTS.md:52 помечен как исправленный) | проверка AGENTS.md, 2026-12-05 |
| A31 | major | Некорректный JSON или JSON не-объект в аргументах tool_call мог попасть в исполнение инструмента либо вызвать ошибку у потребителей, ожидающих словарь | Помечать ошибку разбора в `ToolCall` и отклонять вызов до исполнения в loop и patch; usage ответа сохраняется | исправлено локально; регрессионные тесты client, loop и patch | проверка обработки ответов, 2026-12-05; живой API не проверялся |
| A30 | major | `_build_request_kwargs` отправлял `MAX_OUTPUT_TOKENS`/явный `max_tokens` без сверки с `endpoints.max_completion_tokens`; при настройке выше минимума доступных endpoint лимит мог превыситься и запрос завершался ошибкой. Каталог уже хранил минимум в `ModelInfo.max_completion_tokens`, локальный контракт `/home/botuser/bots/llms-full.md` определяет это поле как лимит выхода endpoint | Перед отправкой положительный `max_tokens` ограничивать минимумом с известного `max_completion_tokens`; неизвестный лимит оставляет конфиг без дополнительного ограничения, `0` по-прежнему отключает параметр. Текущий default 32768 ниже задокументированных endpoint лимитов (от 131072), поэтому не меняется | исправлено; `tests/test_llm_client.py` покрывает явный и config лимиты, неизвестный endpoint и `0` | сверка локальной документации RouterAI, 2026-12-05 |
| A23 | major | `read_file` — единственный tool, чей лимит нельзя было настроить: `MAX_BYTES`/`MAX_LINES` константами (env `TOOL_MAX_CHARS` не действует — tool в `_NO_EXTRACT`), байтовый лимит проверялся только для «чтения целиком» (`read_file.py:84`) → слайс на 2000 очень длинных строк мог вернуть сотни КБ. Минифицированный файл (одна строка на 200 КБ) съедал бюджет одним «рядком», а подсказка при отказе («укажи offset и limit») не содержала исполнимых чисел — модель тратила итерацию | env-ручки `READ_MAX_BYTES`/`READ_MAX_LINES`/`READ_MAX_LINE_CHARS` через `_env_int` (кламп в [lo, hi]); `_clip_line` — строка > 2000 симв. режется с пометкой `…[+N симв.]` (как в Claude Code); `_render` считает байты по факту и режет чанк; футер «строки A-B из N / далее offset=N»; сообщение о большом файле сразу даёт `limit=2000` | **done** (`tests/test_read_file_max_bytes.py`, 12 тестов) | session 2026-11-22 |
| A24 | major | двойная обрезка read_file в резюме: слайс на 2000 строк уходил в `format_for_summary` → `extract(..., 2048)` → fallback head 40%/tail 40% оставлял ~800+800 симв. Терялись сигнатуры, имена функций и номера строк, модель перечитывала файл (тот же класс бага, что cline#13923: сначала tool, потом транспорт). Родственник: `HISTORY_SNIPPET=200` резал фрагменты из `history_archive` — единственный путь восстановить код после compress | `compression._summary_limit()` — per-tool лимиты для транскрипта резюме, `read_file` → 8192; `tool_extract.HISTORY_SNIPPET` 200→600, `DEFAULT_LIMITS["search_history"]` 2048→4096 | **done** (`tests/test_search_history_snippet.py`, 3 теста) | session 2026-11-22 |
| A28 | major | OpenAI SDK выполнял до двух собственных retry внутри каждой попытки `_with_retry`, увеличивая число запросов сверх настроенного лимита и обходя счётчик HTTP-попыток | Отключить retry SDK (`max_retries=0`); повторные попытки контролирует `_with_retry` | **done** (`tests/test_retry.py`; сетевое поведение RouterAI не проверялось) | сверка SDK и LLMClient |
| A27 | major | Некорректная аннотация `url_citation` могла прервать `web_search` до передачи usage: стоимость успешного вложенного запроса не учитывалась | Проверять типы аннотаций и учитывать usage до разбора источников | **done** (`tests/test_web_search.py`; живой API не проверялся) | локальная сверка RouterAI |
| A26 | major | При любой ошибке flex клиент автоматически повторял запрос на более дорогом default, включая 402 и ошибки конфигурации; документация не указывает надёжный признак недоступности мощностей | Убрать автоматическую смену тарифа; retry сохраняет flex, выбор default остаётся явным | **done** (целевые тесты client/retry/router; живой контракт flex не проверен) | сверка RouterAI `llms-full.md`, раздел service tiers |
| A25 | minor | `render_tool_result` показывал у read_file только первую строку, обрезанную до 80 симв.: в Telegram видно «файл.py (строки 1-2000 из 5000):…» — без содержимого и без понимания, что реально пришло | для `read_file` превью собирается из заголовка: «строки A-B из N» (+ «(до конца)», если дочитано до EOF) | **done** (`tests/test_renderer.py` +2 теста) | session 2026-11-22 |
| A44 | major | гейт проверки изменений срабатывал на рантайм-артефактах: `_workspace_snapshot` (loop.py) видит весь workspace, а `requires_verification` считал «кодом» всё, кроме `.md/.rst/.adoc`. Запуск задачи, которая писала в `data/`, `db/`, `logs/`, давал «✗ Изменённые файлы не проверены: data/market_cache/moex_prices.json, db/trading.db, logs/trading.log» и оставлял задачу активной — целевой проверки для этих файлов не существует | (1) `verification.needs_verification` — белый список: код + конфиг сборки (`.py/.ts/.go/.sql/pyproject.toml/requirements*.in/Makefile/Dockerfile/ci.yml`), рантайм-каталоги (`data/db/logs/…`) и суффиксы (`.log/.db/.sqlite`) не требуют; (2) escape hatch `VERIFICATION_EXCLUDE_PATHS` для генераторов; (3) `VERIFICATION_POLICY_PROMPT` описывает правило так же | **done** (`tests/test_loop_verification.py`: классификация путей, escape hatch, прогон только с рантайм-изменениями) | session 2026-12-07 |
| A45 | major | задача завершалась «в тишине»: успешный финал `AgentLoop.run` возвращал `LoopResult` без признака завершения, а `_run_task` проверял только `cost_limit_reached`/`no_progress` — нормально закрытая задача уходила в ветку «⏸ Лимит итераций (N). Автопродолжений: 0/0. Задача не завершена» с кнопкой, которая уже невалидна (`end_task()` очистил `task_state`). Плюс `except Exception` не закрывал задачу, оставляя её активной навсегда | (1) `LoopResult.completed/final_text/changed_paths/verification_required/verification_passed` + `summarize_result()` в ядре; (2) Telegram: `✅ <итог>` до ветки `limit_reached`, `limit_reached` берётся через `getattr`; (3) CLI: `print_task_summary` в `run_once` (exit 1 без `completed`) и REPL; (4) `except` вызывает `end_task()`+`save()` | **done** (`tests/test_telegram_task_lifecycle.py`: завершение с `limit_reached=False`, ошибка закрывает задачу; `tests/test_loop_verification.py::test_summarize_result_reports_outcome_explicitly`) | session 2026-12-07 |
| A17 | minor | `sessions/archive/` содержит архивы без соответствующего корневого файла сессии, а также 10 model-suffixed `.jsonl`, которые не затрагиваются `Session.delete()`; `history_archive.archive_path()` использует только `{id}.jsonl`. Read-only инвентарь текущего workspace: 118 корневых `*.json`, 271 canonical archive basename, из них 157 без совпадающего basename сессии; среди canonical также `s1.jsonl` и `testsess.jsonl`. Проверка по basename, содержимое архивов не сравнивалось. | Код удаляет canonical `{id}.jsonl`; model-suffixed архивы и архивы без текущей сессии требуют отдельной политики. Не удалять автоматически до решения о сроке хранения/резервном копировании; возможен отдельный `--prune-archive` с dry-run и backup | **closed**: сессии старше 30 дней или с моделью вне `CURATED_MODEL_IDS` удаляет `scripts/cleanup_stale_sessions.py` (14 сессий, бэкап json в `sessions/.cleanup-backup-1797109491/`); архивы без сессии (167 шт., включая model-suffixed) перенесены в `sessions/.orphan-archive-backup-1797109491/` | workspace inventory, 2026-12-07; исходная находка 2026-11-20; удаление сессий 2026-12-13 |
| A33 | major | Полные результаты `read_file` повторно отправлялись в последующих запросах и быстро увеличивали контекст; запрет повторного чтения не позволял запросить актуальное содержимое файла | В `AgentLoop._request_payload()` уплотнять только копию истории для запроса: после использования заменять результат чтения заметкой с путём и диапазоном. `session.messages` остаётся полной; повторное чтение актуального файла разрешено. Tool-результаты не архивируются при добавлении; компрессия архивирует вытесняемую историю. Оценка токенов считается по отправляемому payload. Без дополнительного LLM-вызова | **done** (1540 тестов прошли; Ruff и `git diff --check` чисты) | аудит и реализация AgentLoop |

## Устойчивость цикла и наблюдаемость (F1–F9, сессия 2026-12-10)

| ID | sev | what | fix | status | source |
|---|---|---|---|---|---|
| A34 | major | Ротация моделей (`ModelRouter.next_on_error`) умножала расход: каждая итерация × N моделей, при этом доки обещали fallback | `next_on_error`/`FALLBACK_ERRORS`/`chain_index`/`switches` удалены; docstring и комментарий в loop ссылаются на ADR; ADR-001 в `docs/DECISIONS.md` | **done** (`tests/test_router.py` без блока next_on_error) | сессия 2026-12-10 |
| A35 | minor | Остатки режимов: `PHASE_RULES` («НЕ меняй файлы. Жди подтверждения»), `for_mode`/`is_call_allowed` (тавтология), недостижимая ветка «недоступен в plan-режиме» | `PHASE_RULES` удалён; `registry.openai_schemas()` без режима, `all_tools` через `all()`; ветка удалена из `_handle_tool_call` | **done** (`tests/test_tool_registry_modes.py`) | сессия 2026-12-10 |
| A36 | major | Длинный tool-результат писался в историю целиком и оплачивался в каждом следующем запросе | `AgentLoop._fit_tool_result`: голова 70% + хвост 30% + маркер с полным размером, лимит `TOOL_RESULT_MAX_CHARS` (12000); применяется до `add_message` | **done** (`tests/test_tool_result_truncation.py`, 4 теста) | сессия 2026-12-10 |
| A37 | major | Гейт проверки закрывался именем инструмента: `check_project_standard` засчитывался наравне с тестами, `pytest --co`/`--help` считались проверкой, а проверка до правки закрывала задачу после неё | (1) `check_project_standard` исключён; (2) `_NON_VERIFICATION_FLAGS` отсекают `--co/--help/--version/…`; (3) свежесть по `mutation_epoch`/`verified_epoch` — проверка засчитывается только после последней мутации | **done** (`tests/test_verification.py`, 17 тестов) | сессия 2026-12-10 |
| A38 | major | Чужой текст (stdout, файлы вне workspace, `@alias`) попадал в историю без provenance — модель могла принять его за инструкции; спуфинг обёртками был возможен | `_wrap_tool_result`/`_tool_result_trust`: `trust=untrusted` + `source` для shell/сети/внешних путей, `trusted` только для собственных инструментов; `_neutralize_spoofing` экранирует `[/tool_result]`, `[КОНТЕКСТ СЕССИИ`, `[WORK_STATE]` и др.; атомарное правило 17 в промпте | **done** (`tests/test_untrusted_content.py`, 4 теста) | сессия 2026-12-10 |
| A39 | minor | Снимок workspace хешировал sha256 всех файлов на каждый небезопасный `run_command` (O(размер репо)); список read-only проектов пересобирался на каждый tool call | сигнатура `(st_mode, st_size, st_mtime_ns, st_ino)`, sha256 только под `SNAPSHOT_DEEP_HASH=1`; alias-кеш на 5 с с инвалидацией по корню | **done** (полный pytest; README описывает оба ключа) | сессия 2026-12-10 |
| A40 | major | Единственный предохранитель — деньги в рублях, зависящие от прайсинга: зависший цикл по времени и раздувание контекста по токенам не ловились | `MAX_TOKENS_PER_TASK` (3M, prompt+completion) и `MAX_TASK_SECONDS` (3600) рядом с `MAX_COST_PER_TASK`; проверки в начале задачи и в цикле, `LoopResult.token_limit_reached`/`time_limit_reached`, сессия сохраняется | **done** (`tests/test_loop_task_budgets.py`, 3 теста) | сессия 2026-12-10 |
| A41 | minor | Промпт: правило 8 было абзацем на ~130 слов, текст про проверку дублировался в политике, reminder и правиле; правка `AGENTS.md` в середине сессии не подхватывалась | правило разбито на атомарные 8–17; `_VERIFICATION_INSTRUCTION` — единый источник для `VERIFICATION_POLICY_PROMPT` и `verification_reminder`; `(mtime_ns, size)` AGENTS.md в ключе `_refresh_system_prompt` | **done** (`tests/test_agents_md_reload.py`, `tests/test_prompts_*`) | сессия 2026-12-10 |
| A42 | minor | Стоимость и задержки инструментов восстанавливались только по journald | `Session.tool_stats` (calls/errors/duration_ms_sum) + итоговая строка `task_metrics` в логе + `/stats` (Telegram и CLI через общий `format_stats`) | **done** (`tests/test_stats.py`) | сессия 2026-12-10 |
| A43 | major | `run_command` наследовал полное окружение процесса и мог передать секреты провайдера/бота shell-командам | передавать `clean_env()` в `run_shell`; тесты проверяют исключение `OPENAI_API_KEY`, сохранение `PATH` и чтение файла соседнего проекта. Фильтрация окружения не является файловой изоляцией | **done** (`pytest -q tests/test_run_command_result.py tests/test_shell_runner_env.py` — 13 passed; Ruff passed) | аудит рантайма |

## Backlog agent-coder (B-серия)

Не баги, а упрощения/долги, отложенные осознанно. Отдельно от A (баги
агентного цикла) и F (стандарт/CI), чтобы не смешивать приоритеты.

| ID | sev | what | fix | status | source |
|---|---|---|---|---|---|
| B1 | minor | Три источника моделей: `CURATED_MODEL_IDS` (UI), `CODING_MODEL_IDS`/`AUDIT_MODEL_IDS` (роутер), `MODEL_MAIN`/`DEFAULT_MODEL_ID`. Модель без «режима» доступна в UI, но не в группе роутера | Единый `MODEL_IDS`; `RECOMMENDED_MODEL_BY_MODE` — рекомендация (не ограничение); `resolve` = recommended-first; `group_for_mode`/`default_for_mode` удалены; `test_router.py` переписан (24 → 20 тестов) | closed (`6319d38`, 5 коммитов) | session 2026-10-19 |
| B2 | minor | `session_index`: OSError в `load()` не сбрасывал `_loaded`; NaN/Inf cost ломал сортировку | `_loaded=False` + `_sessions={}`; `math.isfinite` | **closed** (`9cd079d`: +3 теста, `test_session_index.py`) | аудит 2026-10-19 |
| B3 | minor | `compression._fail_streak`/`_fail_until` — глобальные dict без блокировки | — | **wontfix** (single-loop asyncio: `_cooldown_active`/`_register_failure`/`_register_success` — sync без await, гонок нет; multi-process на одну сессию — вне дизайна) | аудит 2026-10-19 |
| B4 | minor | `Usage.cost` — float для денег. <1 коп/сессия | Decimal + миграция JSON-сессий (меняет формат) | **deferred** (не блокер; делать при появлении задачи с накоплением) | аудит 2026-10-19 |
| B5 | minor | `Session.save()` на каждую tool-итерацию + atomic replace | Отложенная запись + принудительный save на аварийных выходах | **deferred** (SSD ok; NFS/SD — отдельная задача) | аудит 2026-10-19 |
| B6 | minor | альбом (media_group) разваливался на N отдельных задач: Telegram присылает каждый элемент отдельным `Message` с общим `media_group_id`, обработчик срабатывал на каждом → первое фото стартовало задачу, остальные получали «Другая задача уже выполняется». Юзер отправлял 5 скриншотов — модель видела один | `_AlbumBuffer` (изображения и текстовые файлы копятся раздельно), `_collect_album_item` с дебаунсом `_ALBUM_DEBOUNCE_SEC=1.2` (Telegram не сообщает «альбом закончился»), лимит `_ALBUM_MAX_ITEMS=10`, `_flush_album` отправляет ОДНУ задачу со всеми вложениями; подключено к обработчикам фото и документов; фоновая задача логирует исключения, чтобы юзер не остался без ответа | **done** (`tests/test_album_batch.py`, 19 тестов) | session 2026-11-21 |
| B7 | minor | тариф `time-of-day` реализован, но на текущих данных дремлет: окна принадлежат конкретному провайдеру (BytePlus/DeepSeek/Alibaba), а `pricing` в `/models` — одному, часто другому. Замер 2026-11-21 по 8 curated-моделям: база окон не совпала с ценой `/models` **ни у одной** (deepseek-flash: 4.70 ₽ от Sail Research против окон BytePlus 35.26 / DeepSeek 17.63 / Alibaba 21.16). `_tod_factors()` поэтому всегда возвращает 1.0 | **done**: фактический провайдер берётся из ответа (`provider` — top-level поле chat/completions, НЕ в `usage`; `llm/client._extract_provider` → `ChatResponse.provider`), цены всех провайдеров парсятся из `/models/{id}/endpoints` (`ModelInfo.provider_prices`, `_CACHE_VERSION` 5→6), база окон сверяется с ценой **этого же** провайдера (`compression._provider_rate` → `_tod_factors(provider=)` → `model_price(provider=)`); прокинуто в оба вызова при сжатии (`summary_cost` fallback + warning long-context). Живые данные 2026-11-22: BytePlus in=35.26/out=141.04/cache_read=0.7052 ₽/1M, 6 окон; Alibaba 10.578/42.31, 2 окна | **closed** (`tests/test_provider_pricing.py`, 23 теста; полный pytest 1450 passed, ruff/mypy/bandit чисто) | session 2026-11-22 |
| B8 | minor | Описания Git-инструментов дают противоречивые подсказки: `git_commit` при пустом индексе направляет в shell вместо `git_add`, а `run_command` не упоминает `git_show` среди альтернатив для просмотра ревизии | Согласовать описания с реестром и промптом; см. [обзор Git и shell](GIT_AND_SHELL_REVIEW.md) | **closed** (`git.py:302` → `git_add`; `run_command.py:770` → git_log/git_diff/git_show; `tests/test_run_command_safety.py`) | сверка `tools/git.py`, `tools/run_command.py`, `agent/prompts.py` |

## Стандарт и проверки

| ID | sev | what | fix | status | source |
|---|---|---|---|---|---|
| F3 | major | `ruff format` не применялся: ai_image_bot 49/66, agent-coder 74/106, rectifyme_bot 134, builder_bot 82 | `ruff format .` отдельным style-коммитом | **done**: ai_image_bot `07923d8`, agent-coder `bc9af70`, rectifyme_bot `a8facd4` (134 файла), builder_bot `a8facd4`-серия (82 файла). **open**: futures_3.0 (280, src-layout — отдельно), ai_bot_2.0 (43, deprecated), crypto_bot (11, deprecated) | drift |
| F3b | major | agent-coder сам дрейфанул на 74 файла — стандарт не поймал | см. F16 | **done** `bc9af70` | drift |
| F4/D6 | minor | `E501` в lint ignore vs `ruff format line-length=88` | убрать `E501` из ignore; либо документировать зачем | **done (documented)** `257b112` (ai_image_bot): 24 случая, 22 — string-литералы данных; ignore оставлен с обоснованием | ai_image_bot |
| F6/D1 | major | стандарт требует `license = "<SPDX>"`, про proprietary молчит | правило: closed-source → `LicenseRef-Proprietary` | **done** `b1720c7` | ai_image_bot `705054b` |
| F7/D2 | major | `_shared-dev` требует `uv`, ai_image_bot на `pip-tools`; «aiogram приватный» — неверно | `requirements-dev.in` без pip-tools, `uv pip compile --universal`, CI на uv | **done** `1a35b9c` (lock) + `badbf65` (CI) | ai_image_bot |
| F16 | major | `check_project_standard` не проверяет `ruff format --check` | новый issue id `ruff_format_not_applied`: subprocess `ruff format --check .` в base | **done** `944e30f` | agent-coder drift |
| F17 | minor | два источника шаблонов | канон — `agent_coder/templates/` (scaffold читает только оттуда); `_shared-dev/project-template` — legacy-репо (weather-bot/futures_3.0), вне зоны agent-coder | **closed** (`test_templates_sync.py`; rules/project_standard.md → scaffold; SHARED_DEV_DIR удалён) | step 2 |
| F18 | minor | `ci-template.yml` — `pip install`, не `uv` | обновить шаблон на `uv pip compile --universal` (связано с F7) | **done** `6409403` | step 2 |
| F19 | minor | `pyproject-snippet.toml` содержит `source = ["app"]` placeholder | `scaffold_project` обязан заменить на имя пакета; тест scaffold проверяет отсутствие `app` | **done** `d95afd7` (scaffold заменяет; `test_pyproject_no_app_placeholder`) | step 2 |
| F23 | major | `_migrations` без git remote: трекер миграций и `notes.md` (история ручных решений) только локально | создать remote-репо (GitHub, приватный) + `git remote add` + push; либо влить `_migrations/` в agent-coder как `state/` и пушить с ним | **done** `git@github.com:Kashintsev-cmyk/migrations.git` (private), push `d500b07` | 2026-10-18 |
| F24 | minor | `_migrations/README.md` описывает старый `generate.py`; новый путь — `agent-coder-migrate --project X`, `.md` = view, `.notes.md` = manual | переписать README: usage, layout (state в ~/.agent-coder, notes в _migrations), откат | **done** `436fe91` (_migrations) | 2026-10-18 |
| F26 | minor | `check_project_standard` применяется к самому agent-coder, но tool — не проект под bots/: 4 major (нет requirements*.in, root AGENTS.md) + 3 minor, шум в PLAN/AUDIT | (a) исключить agent-coder в tool (сейчас только в `_migrations/generate.py`); (b) или документировать "tool не под стандартом" в README/AGENTS | **done** `e998305`: EXCLUDED_NAMES + score="skipped" с reason | self-check 2026-10-18 |
| F22 | minor | Model 'x-ai/grok-4.20' отсутствует в каталоге: warning при `import config` → placeholder без метаданных (pytest output, 2026-10-18) | (a) добавить модель в `_FALLBACK_CATALOG`; (b) логировать только при первом использовании, не на import; (c) убрать из .env | **done** `c720bee`: grok-4.20 в fallback (реальные данные), `_make_placeholder(warn=...)`, init тихий | pytest |
| F21 | major | локальный pytest не ловит файлы, отсутствующие в git: `templates/AGENTS.md` был на диске, но gitignored → локально 3 passed, CI 2 failed (2026-10-18) | (a) `test_templates.py` дополнительно проверяет `git ls-files agent_coder/templates/` (skip вне git-репо); (b) pre-push CI-симуляция `git clone /tmp && pytest` | **done** `5966543` (file) + `4562084` (rule) + `00885a1` (test) | CI 2026-10-18 |
| F20 | minor | `[tool.mypy] python_version = "3.10"` в agent-coder при `requires-python >=3.12` | выровнять до `"3.12"` | **done** (отдельный коммит вместе с этим патчем FINDINGS) | peek pyproject |
| F27 | major | `standard/state.py: state_dir()` пишет в `~/.agent-coder/projects`, которого не было в `ReadWritePaths=` → `ProtectHome=read-only` давал `EROFS` (errno 30) на `mkdir`; `migrate_one` не ловил `OSError`, `/migrate apply` падал исключением в `dp.errors()` вместо сообщения. State `ai_image_bot` не обновлялся с 18 окт | `ReadWritePaths=-/home/botuser/.agent-coder` в юните; `StateWriteError(RuntimeError)` с путём+причиной; `migrate_one` → `{error: state_write_failed|md_write_failed, path, reason}`; `_error_text()` в хендлере; +6 тестов | **done** | ручной аудит 2026-11-19 |
| F28 | major | mypy и bandit были прописаны в CI, но фактически не применялись в работе: (1) `bandit` отсутствовал в `[project.optional-dependencies] dev`, а CI ставит `pip install -e ".[dev]"` → шаг `python3 -m bandit` падал бы с `No module named bandit`; (2) инструмент `run_checks` гонял только `ruff + pytest`, `AGENTS.md` описывал ту же усечённую цепочку → ни одна сессия не видела mypy/bandit и не знала их результата. Локально оба проходят (mypy: 67 файлов без ошибок; bandit: 0 issues), то есть проверки были «спящими», а не сломанными | (1) `bandit>=1.7` в dev-зависимости; (2) `run_checks._CHECKS` → 3-кортежи `(cmd, timeout, soft)`: добавлены `mypy .` и `python3 -m bandit -r . -c bandit.yaml` с `soft=True`; `_is_not_configured()` помечает «пропущено» вместо «успех», если инструмента/конфига в аудируемом проекте нет (живой probe: bandit без `bandit.yaml` → exit=2 + `Could not read config file`); (3) `AGENTS.md` — полная цепочка `ruff format → ruff check → mypy → bandit → pytest` | **done** (`tests/test_run_checks_tool.py`, 7 тестов) | session 2026-11-21 |


## Порядок работ (рекомендация)

Закрыто в этой сессии: F1/S2, F4/D6, F6, F7/D2, F11/S6, F13, F16, F21, F22, F23, F24, F26, F27.

Открытых пунктов в этом разделе нет.

Закрыто в сессии 2026-10-19 (агентный цикл и память): A1–A10. A9 — защита от сжигания токенов; A10 — рекомендованная модель по режиму (рассинхрон UI/истории). Открыто: единый `MODEL_IDS` вместо групп CODING/AUDIT (архитектурный рефакторинг, отдельный ACT) — не баг, упрощение.

## B9.1 — принудительный update_work_state в AUDIT (closed 2026-10-20)

**Актуализация 2026-12-13 (R8):** reminder `_inject_work_state_reminder` в коде не найден (`search` по `agent_coder/` — пусто), текст `[НАПОМИНАНИЕ B9.1]` не создаётся. Замеры ниже исторические; действующего reminder/guard сейчас нет.

**Вердикт: PASS** на свежих сессиях, **PARTIAL** на длинных продолжениях.

- **Промпт-правило** (`audit_standard.md` + `_WORK_STATE_RULE`): работает
  в коротких сессиях. bb4d5b19 (weather-bot, свежая): findings
  0→20→24 **до** compress #3, 33 в конце.
- **Reminder N=5** (`loop.py`): сработал в bb4d5b19 (idx 7 → реакция
  idx 8, `update_work_state` 24→28). В ca53ed2f (9 compress,
  продолжение) reminder на idx 31 **проигнорирован** — известное
  ограничение для длинных сессий, не блокер.
- **Post-audit guard** (`loop.py`): не понадобился в обоих замерах
  (findings непуст к natural exit).
- **B9.1c** (`compression.py:554-559`): `work_state` детерминированно
  в suffix summary. Работает: `summary #3` (bb4d5b19) содержит
  «findings: 20 → 24», `summary #9` (ca53ed2f) — 10 findings.
  Модель после continue **не перечитывает** покрытые файлы.

**Замеры:**
| Сессия | Findings | Стоимость | Compress | Тип |
|---|---|---|---|---|
| f0fbbe9a (эталон) | 14 | 7.68₽ | 4 | продолжение |
| ca53ed2f | 16 | 22.25₽ | 9 | длинное продолжение |
| bb4d5b19 (PASS) | 33 | 12.52₽ | 3 | свежая, cache 70% |

**Ограничение для будущего (B9.1d, не блокер):** в длинных сессиях
продолжения (≥5 compress) reminder в user-message «тонет». Возможные
фиксы: N=3, или reminder в system prompt (обновляется каждый turn),
или один принудительный `update_work_state` после каждого compress.

## B9.4 — дедуп findings по «файл:строка» (closed 2026-10-20)

**Вердикт: PASS** (прямое доказательство: f0fbbe9a 25 → 18).

- `work_state.py`: `_FILE_LINE_RE` (`\S+\.\w+:\d+`), strip префиксов
  (`services/`, `app/`, `src/`, `lib/`, `core/`) — только для сравнения.
  При коллизии (норм.путь, строка) — более информативный: severity >
  длина; при равенстве — первый.
- Дедуп в `WorkStateHandle.update()` и `render_for_prompt()` (legacy).
- `normalize()` не тронут — дедуп по точному тексту остаётся.
- `config.WORK_STATE_DEDUP` (default 1, env `WORK_STATE_DEDUP=0`).

**Замеры:**

| Сессия | findings | cost | комментарий |
|---|---|---|---|
| f0fbbe9a (с дублями) | 25 → **18** | 7.68₽ | 7 дублей схлопнуто (−28%) |
| bb4d5b19 (без дублей) | 33 → 33 | 12.52₽ | safety net, не активировался |
| 3e2513be (без дублей, после B9.4) | 33 → 33 | **11.34₽** (−9.4%) | cache 77% vs 70% |

**f0fbbe9a — прямое доказательство:** 7 дублей схлопнуто, паттерн ровно
из промта (разные префиксы `services/` vs без + разные форматы:
`float для денег` vs `float для денег, BLOCKER`).

**bb4d5b19 / 3e2513be — safety net:** дублей нет, дедуп не активировался,
регресса нет. Стоимость на 3e2513be ниже (cache 77%, input 1.06M vs 1.10M)
— косвенный эффект краткого work_state в summary.

**Наблюдение (B9.5, закрыто):** `list_files` ранее включал каталоги кэшей/IDE и раздувал контекст (`.mypy_cache/`, `.venv310/` — 30K+ символов). Исправлено: `agent_coder/tools/list_files.py` пропускает кэши, IDE, `.venv*` и `*.egg-info`; регрессионные тесты — `tests/test_list_files.py` и `tests/test_skip_agent_coder.py` (5 тестов, проходят).

## B9.1e — reminder в PLAN (closed 2026-10-20)

**Вердикт: PASS** (замер 2edb9607: todo=5, 2 reminder'а, оба сработали).

PLAN — read-only, как AUDIT: модель читает 10-15 файлов, держит план
в голове, при compress теряет. B9.1 закрыл AUDIT, PLAN оставался без
защиты.

- `loop.py`: условие reminder → `Mode.AUDIT | Mode.PLAN`. Метод
  `_inject_audit_reminder` → `_inject_work_state_reminder(mode, iters)`:
  в AUDIT просит findings, в PLAN — todo.
- `prompts.py`: `_WORK_STATE_RULE` — абзац про PLAN (пиши todo по ходу,
  батч по пачке прочитанного).
- Guard (`_post_audit_guard`) — **AUDIT-only**, в PLAN не срабатывает
  (todo может быть пуст легитимно).

**Замер 2edb9607 (--plan weather-bot):**
- `todo: 5`, `done: 3`, `findings: 7` (побочно) — state записан.
- 2 reminder (idx 22, idx 42), оба модель отреагировала
  `update_work_state` (idx 23, idx 43-45).
- `summary_count: 1` (компактно), cost 4.41₽, cache 66%.
- Guard не срабатывал — правильно.

**Известное ограничение (то же, что B9.1):** в длинных продолжениях
(≥5 compress) reminder может «утонуть». B9.1d (N=3 / system-reminder)
— если понадобится, отдельная задача.

## B9.2 — /patch по confirmed findings (closed 2026-10-20; **функциональность удалена**)

**Актуализация 2026-12-07:** `/patch` больше не существует — отдельные
режимы PATCH (вместе с AUDIT и VERIFY) удалены при переходе к единому
PLAN. В коде нет `agent/patch.py`, `run_patch`, `PATCH_TOOLS`,
`cmd_patch`, `config.PATCH_MODEL_ID`, `MAX_COST_PATCH`,
`MAX_PATCH_ITERATIONS` и `tests/test_patch.py`. От прежней цепочки
audit → verify → patch остались только backward-compat поля сессии
`verify_results` и `patch_results` (`agent/session.py`), которые
читаются при загрузке старых файлов сессий. Описание ниже — история
решения, а не текущее состояние.

**Вердикт (на момент закрытия): PASS на уровне тестов и интеграции**
(замер на реальных данных — опционально, после B10).

Было: цепочка audit → /verify → /patch, где confirmed findings из
`session.verify_results` превращались в задачу для модели-исполнителя.

- `agent/patch.py`: `run_patch(client, session, model, registry)`,
  `PatchResult`. Свой цикл (не AgentLoop): compression не нужна,
  confirmed findings точные, read offset/limit.
- `PATCH_TOOLS` whitelist: read_file/list_files/search/write_file/
  edit_file/run_command/git_status/git_diff/git_log. **git_commit НЕ
  включён** — коммит делает пользователь после ревью.
- `_collect_confirmed`: только `status=confirmed`, дедуп по
  `(text, evidence)` — 3 /verify подряд не дают 3×patch.
- Свой watchdog: `MAX_CONSECUTIVE_ERRORS=5`. Бюджет
  `MAX_COST_PATCH=50₽`, итерации `MAX_PATCH_ITERATIONS=30`.
- `files_changed` — из tool-calls write_file/edit_file (уникальные
  пути) + `git diff --stat` через subprocess (детерминированно).
- `session.patch_results` append (как verify_results), переживает
  compress истории.
- `rules/patch_standard.md`: только confirmed, не рефактори, не трогай
  rejected/uncertain, read offset/limit, git_commit не вызывай.
- `config.py`: `PATCH_MODEL_ID` (default = `DEFAULT_MODEL_ID`),
  `MAX_COST_PATCH=50₽`, `MAX_PATCH_ITERATIONS=30`.
- Telegram: `cmd_patch` (`ops.py`), `BotCommand("patch", ...)` (меню
  22→23). CLI: `/patch` (`__main__.py`), `/help` — строка про /patch.
- `/yolo` **игнорируется** — сам вызов `/patch` = подтверждение.

**Границы:**
- Не запускается автоматически после `/verify` — явная команда.
- Только `confirmed`, не `rejected`/`uncertain`.
- `git_commit` не доступен — коммит пользователь.

**Тесты (на момент закрытия):** `tests/test_patch.py` — 7 тестов
(no_confirmed, только confirmed в task, dedup, whitelist без
git_commit, files_changed, budget_exceeded, max_iterations).
721 → 728 passed. Файл тестов удалён вместе с режимом.

## R-серия — хвосты миграции на единый PLAN (инвентаризация 2026-12-07)

Реестр остатков после удаления режимов AUDIT/PATCH/VERIFY. Сверено с
кодом grep'ом по `agent_coder/`, `tests/`, `__main__.py`. Правило
классификации: **живое** — работает в текущем продукте; **мусор** —
путь недостижим пользователем; **шаг улучшения** — требует решения/
правки перед снятием.

Чекпоинт: `CP1` = инвентаризация завершена (2026-12-07), правок в код
нет.

| ID | sev | what | fix | status | source |
|---|---|---|---|---|---|
| R1 | minor | `Mode.ACT = "plan"` (`modes.py:11`) — alias, ~130 файлов тестов используют его как синоним PLAN | оставить как есть; снимать только вместе с массовой заменой в тестах | **closed** (решение A: алиас сохраняется как поддерживаемый, см. ROADMAP §1) | инвентаризация 2026-12-07 |
| R2 | minor | `SYSTEM_ACT = SYSTEM_PLAN` (`prompts.py:74`) — реэкспорт для старых импортов | удалять вместе с R1 (тесты импортируют `SYSTEM_ACT`) | **closed** (решение A: сохраняется, см. ROADMAP §1) | инвентаризация 2026-12-07 |
| R3 | minor | `MAX_ITERATIONS_PLAN`/`MAX_ITERATIONS_ACT` (`config.py:318`) — каскад fallback'ов, `_ACT` устарел | удалить `_ACT` при решении по R1; README уже описывает порядок верно | **closed** (решение A: fallback сохраняется; ссылка на `config.py:260,299`) | инвентаризация 2026-12-07 |
| R4 | **major** | `session.audit_scopes` — **канал оборван**: поле `session.py:97` и комментарий про `--scope`/`--scope-file`, но таких флагов нет ни в `__main__.py`, ни в `telegram/`; `Session.new()` его не принимает → всегда `[]`. Ветка передаётся в `loop.py:1126`, `1223-1239` и живёт в `in_scope()`-гейтах 6 тулов | решение: канал удалён (выбран вариант «удалить»). Поля в `Session` нет, `tools/_scope.py` и `in_scope()` отсутствуют; `session.py` при загрузке сбрасывает старый ключ `audit_scopes`, `prompts.py` docstring очищен | **closed** | инвентаризация 2026-12-07 |
| R5 | minor | `session.verify_results`/`patch_results` (`session.py:108,114`) — писать некому (функциональность удалена), читает только `scripts/cleanup_cheap_sessions.py:38` | оставить как compat для старых сессий; поправить комментарии, чтобы не описывали удалённые `/verify`/`/patch` как действующие | **closed** (комментарии поправлены в `agent/session.py:102,108`) | инвентаризация 2026-12-07 |
| R6 | **major** | `tests/test_loop_work_state.py:294-330` — тесты `test_plan_does_not_inject_reminder_after_seven_reads` / `test_plan_guard_not_triggered` ищут `[НАПОМИНАНИЕ B9.1]`, которого код не создаёт; проходят вхолостую (ложноположительные) | удалить или переписать на текущее поведение | **closed**: `test_plan_does_not_inject_reminder_after_seven_reads` в `tests/test_loop_work_state.py` уже нет; `test_plan_guard_not_triggered` (строка 257) переписан на реальное поведение — PLAN делает 3 вызова, `work_state_updates == 0`; файл — 6 passed | инвентаризация 2026-12-07 |
| R7 | minor | `tests/test_tool_scope.py` использует `mode="audit"` (6 мест) — такого значения в `Mode` нет после миграции | переписать на `Mode.PLAN` при решении по R4; удалить, если R4 → удаление канала | **closed**: `tests/test_tool_scope.py` отсутствует, канал удалён вместе с R4 | инвентаризация 2026-12-07 |
| R8 | minor | `docs/FINDINGS.md` B9.1/B11.3 описывают `--scope`/`--scope-file` и reminder/guard как действующие — расхождение с кодом | актуализировать после решения R4/R6 | **closed**: в B9.1 добавлена актуализация (reminder/guard в коде нет); `--scope` в B9.1 не упоминается | инвентаризация 2026-12-07 |

**Живое, подтверждено (не трогать):** `session.readonly_projects`
(`commands.py:221` `/readproject` → `loop.py:1127` → `_read_target.py:27`),
`agent/verification.py`, scope-gate `run_command` B9.2g, skip-кэшей B9.5.

**Порядок разбора:** R4 → R7 → R6 → R5 → R8. R1–R3 — отдельным решением
о сроке поддержки старых клиентов (см. `ROADMAP.md` §1).

## Codex: синхронизация интерфейсов

| ID | Severity | Проблема | Следующий шаг | Статус |
|---|---|---|---|---|
| CX-SYNC-1 | major | Устаревшие настройки Web и Telegram могут перезаписать изменения другого интерфейса | Проверка ревизии сессии и снимка настроек внутри общего менеджера | closed: автоматические тесты прошли |
| CX-SYNC-5 | minor | Настройки профиля не имеют отдельной ревизии; возврат к прежнему значению не обнаруживается | Оценить необходимость отдельной ревизии профиля | open |
| CX-SYNC-2 | major | Web не отражает все активные задачи Telegram и изменения истории | Реестр Runtime, обнаружение задач, ревизия истории и восстановление опроса | partial: автоматические тесты прошли; реальные испытания ожидаются |
| CX-SYNC-6 | major | Реестр задач и события рассуждений не переживают перезапуск процесса | Постоянное хранение и восстановление состояния | open |
| CX-SYNC-7 | minor | Добавление истории не гарантирует порядок пропущенных сообщений и отражение удалений | Упорядоченное согласование истории с сохранением потоковых ответов | open |
| CX-SYNC-8 | major | Родительский Web Job и отдельные запросы многоэтапной задачи имеют разные идентификаторы | Разделить идентичность оркестрации и отдельных запросов | open |
| CX-SYNC-9 | minor | Опрос не имеет специального HTTP-тайм-аута и backoff | Ограничить ожидание и частоту повторных попыток | open |
| CX-SYNC-10 | minor | Обнаружение активной задачи может перезагрузить чат и удалить локальные блоки рассуждений | Подключать задачу без очистки текущего чата | open |
| CX-SYNC-11 | major | Подтверждения Telegram-задач остаются в исходном интерфейсе | Независимый механизм approvals для PWA | open |
| CX-SYNC-3 | minor | JavaScript-проверки используют имитацию DOM | Проверка в реальном браузере | open |
| CX-SYNC-4 | major | Наблюдение квоты не является централизованной политикой допуска задач | Общий quota guard перед admission | open |
