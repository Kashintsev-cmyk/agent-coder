# Настройки LLM в сессии

Параметры Reasoning и Verbosity задаются через меню сессии
(`/reasoning`) и сохраняются вместе с сессией. Для новой сессии значения
рекомендуются по модели через `default_reasoning_for(model)` и
`default_verbosity_for(model)`. При смене модели автоматически обновляются
только значения, которые пользователь не задавал вручную; явный сброс
на «не задано» также сохраняется. Источник истины для уровней reasoning —
[`docs/REASONING.md`](REASONING.md).

Рекомендуемые defaults reasoning: Claude Fable 5.2 — `high`; Claude Opus 5.5
и Sonnet 5.5 — `medium`; Haiku 5.5 — `low`; GPT-6.2 Sol — `medium`;
GPT-6 Luna — `low`; DeepSeek V4.1 Flash — `none`. Для остальных моделей
используется `DEFAULT_REASONING` (`none`), кроме моделей, не принимающих
`none`, для которых выбирается `low`.

Рекомендуемый verbosity — `medium` для GPT-6.2 Sol и GPT-6 Luna; для других
моделей по умолчанию параметр не отправляется.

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
