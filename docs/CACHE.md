# Кэш промпта провайдера: архитектура

Цель: prefix-кэш RouterAI/провайдеров должен попадать на каждом запросе
внутри хода. Любая правка, меняющая префикс между запросами одного хода,
ломает кэш и умножает стоимость.

## Инварианты

1. **System prompt стабилен.** Волатильные блоки (`[WORK_STATE]`,
   `[ПРОЧИТАННЫЕ ФАЙЛЫ]`) — в `volatile_block()`, добавляются в
   turn-start user message, не в system.
2. **Граница компакции — turn-start.** `_compactable_before()` возвращает
   индекс task-`user`. Внутри хода не сдвигается: `verification_reminder`
   (служебный `user`) не считается началом хода (`_is_turn_start`).
3. **Компакция read results — один раз на границе хода.** Внутри хода
   read results остаются полными; на старте следующего хода — маркер.
   Один cache miss на ход, дальше стабильно.
4. **`make_read_digest` детерминирован.** Чистая функция от содержимого,
   без mtime/времени.
5. **`prompt_cache_key` не используется.** Партиционирует кэш: первый
   запрос с новым ключом всегда промахивается. Стабильность держит
   `x-session-id` (sticky-роутинг RouterAI).
6. **Anthropic — `cache_control` на последнем стабильном сообщении**
   (`_apply_cache_anchor`), не top-level. Top-level ставит точку в конец
   запроса — на волатильный хвост.

## Защита: CacheGuard

`agent/cache_guard.py` — чистая логика: если `cache_read` упал ниже
`ratio` от предыдущего при `input >= min_input` `streak` раз подряд —
сессия останавливается (`cache_guard_tripped`). Настройки —
`config.CACHE_GUARD_*` (min_input=20000, ratio=0.5, streak=2).

## Проверка

- `tests/test_cache_prefix_stable.py` — граница не сдвигается внутри хода.
- `tests/test_cache_anchor_is_idempotent.py` — `_apply_cache_anchor`
  идемпотентен.
- Живой probe: два одинаковых запроса с одним `session_id` → второй
  `cache_read > 0`.
