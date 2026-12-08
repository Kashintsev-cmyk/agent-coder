# Reasoning и verbosity: справочник по моделям

Сгенерировано из `agent_coder/models.py`. При изменении наборов — перегенерировать.

## Уровни reasoning

| Модель | Уровни (`reasoning_effort`) | Дефолт | `none` принимается? |
|---|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | none, low, medium, high, xhigh, max | `none` | да |
| `deepseek/deepseek-v4-pro-0813` | none, low, medium, high, xhigh, max | `none` | да |
| `openai/gpt-6-luna` | none, low, medium, high, xhigh, max | `none` | да |
| `openai/gpt-6.1-terra` | none, low, medium, high, xhigh, max | `none` | да |
| `openai/gpt-6.1-sol` | low, medium, high, xhigh, max | `low` | нет (→ low) |
| `anthropic/claude-haiku-5.5` | low, medium, high, xhigh, max | `low` | нет (→ low) |
| `anthropic/claude-sonnet-5.5` | low, medium, high, xhigh, max | `low` | нет (→ low) |
| `anthropic/claude-opus-5.5` | low, medium, high, xhigh, max | `low` |

> **Про DeepSeek:** в таблице уровни указаны потому, что каталог RouterAI
> может отдавать `verbosity=True`, но фактически DeepSeek verbosity не
> использует (дефолт `—`, параметр не отправляется). Решение о том, скрывать
> ли verbosity для DeepSeek в UI, отложено — см. историю задачи 2026-12-08.
 нет (→ low) |

## Verbosity

| Модель | Уровни (`verbosity`) | Дефолт |
|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | low, medium, high, xhigh, max | `—` |
| `deepseek/deepseek-v4-pro-0813` | low, medium, high, xhigh, max | `—` |
| `openai/gpt-6-luna` | low, medium, high, xhigh, max | `low` |
| `openai/gpt-6.1-terra` | low, medium, high, xhigh, max | `low` |
| `openai/gpt-6.1-sol` | low, medium, high, xhigh, max | `low` |
| `anthropic/claude-haiku-5.5` | low, medium, high, xhigh, max | `low` |
| `anthropic/claude-sonnet-5.5` | low, medium, high, xhigh, max | `low` |
| `anthropic/claude-opus-5.5` | low, medium, high, xhigh, max | `low` |

## Как это уходит в запрос

- `reasoning_effort` → `extra_body.reasoning.effort`.
- `verbosity` → top-level `verbosity`.
- Для моделей без `none` в списке: `none` клиентом заменяется на `low` (страховка), UI `none` не показывает.
- Sampling (`temperature`/`top_p`/`top_k`) для этих моделей не отправляется: профили пустые (`llm/profiles.py`).
- `LLMError` при пустом ответе провайдера теперь содержит текст `error`
  из `model_extra` (патч 2026-12-08) — для диагностики.

## Проверено живыми запросами (2026-12-08)

| Модель | Уровень | Результат |
|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | `none` | OK, reasoning_tokens=0 |
| `deepseek/deepseek-v4.1-flash-1017` | `high` | OK, reasoning_tokens>0 |
| `deepseek/deepseek-v4-pro-0813` | `none` | OK, reasoning_tokens=0 |
| `deepseek/deepseek-v4-pro-0813` | `max` | OK, reasoning_tokens>0 |
| `openai/gpt-6-luna` | `none` | OK, reasoning_tokens=0 |
| `openai/gpt-6-luna` | `medium + verbosity=xhigh` | OK |
| `openai/gpt-6.1-terra` | `none` | OK, reasoning_tokens=0 |
| `openai/gpt-6.1-terra` | `xhigh` | OK |
| `openai/gpt-6.1-sol` | `none` | FAIL до патча (RouterAI error); после — none→low, OK |
| `openai/gpt-6.1-sol` | `low` | OK |
| `anthropic/claude-haiku-5.5` | `none` | OK (→low), reasoning_tokens=0 |
| `anthropic/claude-haiku-5.5` | `xhigh` | OK |
| `anthropic/claude-sonnet-5.5` | `high` | OK |
| `anthropic/claude-opus-5.5` | `max` | OK |
