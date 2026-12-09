
Жизненный цикл задачи (AgentLoop): бюджеты, прогресс, сжатие
Описание того, как AgentLoop.run() управляет итерациями, контекстом
и автопродолжением. Любая правка этих механизмов — обновить документ
и прогнать tests/test_loop_doc.py.

1. Итерации и выход из цикла
Жёсткий лимит: config.MAX_ITERATIONS (по умолчанию 200).
while iteration < max_iter — каждая итерация: LLM → tools → результат.
Выход из цикла:
естественное завершение — completed=True (агент сказал «готово»);
лимит итераций — limit_reached=True (упёрлись в 200);
watchdog — no_progress=True (см. §3);
ошибки — consecutive_errors >= MAX_CONSECUTIVE_ERRORS.
2. Размер контекста и калибровка
estimate_tokens() — эвристика (кириллица/2 + латиница/4). На коде и JSON
она завышает в 1.5–2 раза, поэтому для решений о сжатии применяется
калибровка по факту:

text
Копировать
effective = last_input_tokens + estimate(new_messages)
last_input_tokens — фактический usage.input_tokens прошлого запроса;
new_messages — сообщения, которых LLM ещё не видела (tool results и т.п.);
если факта нет (первый запрос) — используется сырая эвристика.
Порог сжатия: soft_limit = min(context * 0.6, MODEL_HISTORY_TOKEN_LIMITS[model]).
Лимиты: Haiku 95K (ниже tier ×5), остальные 250K (tier только у Haiku/Luna).
Tier-aware суммаризатор: при превышении tier_threshold кандидата →
deepseek-flash (tier=0).

3. Watchdog-и (защита от зацикливания)
| Watchdog | Условие | Что считается прогрессом |
|---|---|---|
| consecutive_errors | ошибки подряд | — (ошибки = плохо) |
| consecutive_read_only_iterations | только чтение подряд | новые прочитанные файлы |
| iterations_since_progress | нет прогресса | правки, work_state, проверки, новые файлы |
| limit_reached | 200 итераций | автопродолжение, если прогресс был |

Ключевое: new_files_read (файлы, которых не было в session.read_paths)
считается прогрессом. Это позволяет агенту изучать большой проект (30+ файлов),
не срабатывая на watchdog «только чтение». Повторное чтение тех же файлов
прогрессом не считается.

4. Автопродолжение
При limit_reached=True:

если был прогресс (files_changed > 0 или new_work_state_facts > 0
или successful_checks > 0 или new_files_read > 0) и
auto_continue < config.MAX_AUTO_CONTINUE — бот сам запускает новый цикл
с задачей «продолжи»;

иначе — показывает кнопку «Продолжить» с auto_continue/MAX.
5. Инварианты (не ломать)
1. estimate_tokens не используется напрямую для решения о сжатии —
только через калибровку last_input_tokens + delta.
2. verification_reminder (служебный user) не считается началом хода
(_is_turn_start) — иначе сдвигается граница компакции и ломается
prefix-кэш (см. docs/CACHE.md).
3. new_files_read инкрементится только для файлов, которых ещё нет
в session.read_paths.
4. MAX_AUTO_CONTINUE ограничивает автопродолжение, чтобы не сжечь бюджет
при реальном зацикливании.

6. Проверка
tests/test_loop_doc.py — страж: ключевые константы и поля есть в коде
и упомянуты в документе.

tests/test_cache_prefix_stable.py — граница хода не сдвигается.
tests/test_summary_model_tier.py — tier-aware суммаризатор.
