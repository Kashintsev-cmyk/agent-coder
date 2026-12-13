# Настройки LLM в сессии

Профиль в `agent_coder/models/` (`get_profile`, данные в `families/*.json`) задаёт значения явно, а сессия вычисляет
применяемые настройки для CLI, Web, Telegram и запроса к RouterAI.
Совместимые ручные значения имеют приоритет над профилем.

| Модель | Reasoning | Service tier | Verbosity |
|---|---|---|---|
| Claude Fable 5.2 | `high` | `default` | не отправляется |
| Claude Opus 5.5 | `medium` | `default` | не отправляется |
| Claude Sonnet 5.5 | `high` | `default` | не отправляется |
| Claude Haiku 5.5 | `medium` | `default` | не отправляется |
| GPT-6.2 Sol | `medium` | `default` | `medium` |
| GPT-6 Luna | `medium` | `default` (вручную: `flex`) | `medium` |
| DeepSeek V4.1 Flash | `high` | `default` | не отправляется |

Источники reasoning: нативные карточки Anthropic ([Fable](https://platform.claude.com/docs/en/models/fable-5-2/overview), [Opus](https://platform.claude.com/docs/en/models/opus-5-5/overview), [Sonnet](https://platform.claude.com/docs/en/models/sonnet-5-5/overview), [Haiku](https://platform.claude.com/docs/en/models/haiku-5-5/overview)), [карточка Luna](https://developers.openai.com/api/docs/models/gpt-6-luna.md) и [Thinking Mode DeepSeek](https://api-docs.deepseek.com/guides/thinking_mode.md). Для Sol `medium` — стартовая рекомендация из [гайда OpenAI](https://developers.openai.com/api/docs/guides/latest-model), не подтверждённый дефолт модели.

`default` — явный выбор стандартного тарифа в запросе RouterAI, а не отсутствие поля. `medium` для verbosity GPT — выбор проекта, не нативный дефолт. Возможности нативных API не гарантируют поддержку через RouterAI. В частности, ограничения tool calling нативных Sol/Luna не переносятся автоматически на прокси.

CLI: `/reasoning`, `/verbosity`, `/tier`; `auto` в командах `/verbosity` и `/tier` возвращает профиль. В Web профиль и ручные параметры выбираются в форме запуска; в Telegram — в меню сессии.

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
