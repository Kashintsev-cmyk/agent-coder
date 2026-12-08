# Настройки LLM в сессии

Параметры Reasoning и Verbosity задаются явно через меню сессии
(`/reasoning`) и сохраняются вместе с сессией. Значение по умолчанию —
`default_reasoning_for(model)` (`none`, для Claude 5.5 и `gpt-6.1-sol` —
`low`). Источник истины — [`docs/REASONING.md`](REASONING.md).

## Reasoning

Меню предлагает доступные для выбранной модели уровни (`reasoning_levels_for`).
Значение отправляется как `extra_body.reasoning.effort`. Если уровень
не выбран явно — используется дефолт из `default_reasoning_for`.

`none` принимается не всеми моделями:
- `REASONING_NO_NONE_MODELS` (Claude 5.5: haiku/sonnet/opus) — `none` → 400,
  клиент подменяет на `low`;
- `GPT6_NO_NONE_MODELS` (`openai/gpt-6.1-sol`) — `none` → 400, клиент
  подменяет на `low`.

## Verbosity

В настройках доступны уровни `low`, `medium`, `high` (+ `xhigh`/`max` в UI,
если модель поддерживает). Отправляется как top-level `verbosity`. Если
модель не поддерживает — параметр не передаётся.

## Миграция старых сессий

- `deepseek_thinking=true` → `reasoning_effort="high"`;
- `deepseek_thinking=false` → `reasoning_effort="low"` для Claude 5.5 и
  `gpt-6.1-sol`, иначе `"none"`;
- `deepseek_thinking` отсутствует, `explicit_settings_version < 2` →
  `reasoning_effort=""` (провайдерский дефолт не навязывается);
- ключ `deepseek_thinking` из JSON удаляется.

Подробности — `agent_coder/agent/session.py::from_dict`.
