# Параметры моделей: настройки, факты и порядок сверки

Справочник по тому, **какие параметры уходят провайдеру**, **что из них
реально работает** и **как это перепроверить**. Нужен, чтобы не гадать при
добавлении модели и не ломать стоимость незаметно.

Сверено живыми probe 2026-11-22 и 2026-12-08 (`scripts/reasoning_probe.py`).
Официальные доки — вторичный источник: RouterAI их частично не соблюдает
(см. §4).

## 1. Политика по умолчанию: всё выключено

**Принцип:** провайдер не выбирает за нас параметры. Любой параметр, влияющий
на поведение или стоимость, по умолчанию **не отправляется или отправляется
как «выключено»**. Управление — за пользователем (`/reasoning`, меню сессии).

Почему: незаданный `reasoning_effort` у DeepSeek включал рассуждения сам —
18 reasoning-токенов на тривиальном запросе. `effort=none` гасит их в 0 и
снижает стоимость **в 5 раз** (0.002250 → 0.000429 ₽).

Константы в `agent_coder/models.py`:

| Константа | Значение | Смысл |
|---|---|---|
| `DEFAULT_REASONING` | `"none"` | базовый fallback; для отдельных моделей defaults задаёт `default_reasoning_for()` |
| `REASONING_LEVELS` | none, low, medium, high, xhigh, max, ultra | **без `minimal`** — см. §3 |
| `REASONING_NONE_MODELS` | deepseek-flash-1017, deepseek-pro-0813, gpt-6-luna | где `none` проверен и работает |
| `REASONING_NO_NONE_MODELS` | claude-fable-5.2, claude-haiku-5.5, claude-sonnet-5.5, claude-opus-5.5 | где `none` даёт 400 (→ `low`) |
| `GPT6_NO_NONE_MODELS` | openai/gpt-6.2-sol | где `none` даёт 400 (→ `low`) |

Модельные defaults задаются функциями `default_reasoning_for()` и
`default_verbosity_for()` в `agent_coder/models.py`. Текущие рекомендации:
Fable 5.2 — reasoning `high`; Claude Opus/Sonnet 5.5 — `medium`; Haiku 5.5 —
`low`; GPT-6.2 Sol — `medium`; GPT-6 Luna — `low`; DeepSeek V4.1 Flash —
`none`. Для GPT-6.2 Sol и GPT-6 Luna verbosity — `medium`; для остальных
моделей параметр по умолчанию не отправляется. При смене модели сессия
обновляет автоматические defaults, но сохраняет вручную заданные значения,
включая явный сброс параметра.

## 2. Форма запроса

Отправляется **unified-объект** `reasoning` через `extra_body`:

```python
extra_body = {"reasoning": {"effort": "none"}}
```

Так рекомендует OpenRouter (RouterAI совместим по контракту), и probe
подтвердил: RouterAI транслирует `reasoning.effort` → `reasoning_effort`
у всех трёх проверенных провайдеров (DeepSeek, Anthropic, OpenAI).

Top-level `reasoning_effort` больше не используется.

## 3. Матрица параметров по моделям

Замеры probe 2026-11-22. `reasoning_tokens` — из usage ответа.

| Модель | `none` | `minimal` | Уровни, что реально включают | `verbosity` |
|---|---|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | ✅ 18→0 | принят, без эффекта | `low`/`high` ≈ шум (18–25) | `high` влияет нестабильно |
| `deepseek/deepseek-v4-pro-0813` | ✅ (тот же класс) | — | не проверялось | не проверялось |
| `openai/gpt-6-luna` | ✅ 13→0 | ❌ **400** | medium/high (13→15) | не влияет (13–14) |
| `openai/gpt-6.1-terra` | ✅ 13→0 | — | xhigh (проверено) | — |
| `openai/gpt-6.1-sol` | ❌ **400** (→ `low`) | — | low (проверено) | — |
| `anthropic/claude-haiku-5.5` | ❌ **400** (→ `low`) | ❌ не входит в список API | только `high` (output 3→20); `xhigh` принят | не влияет вообще |
| `anthropic/claude-sonnet-5.5` | ❌ **400** (→ `low`) | — | high (проверено) | — |
| `anthropic/claude-opus-5.5` | ❌ **400** (→ `low`) | — | max (проверено) | — |

Точный ответ API по Haiku:
```
Invalid value for reasoning_effort on model "anthropic/claude-haiku-5.5": "none".
Supported values are: low, medium, high, xhigh, max
```

**Следствие:** «выключено» для Haiku выражается **отсутствием параметра**
(reasoning остаётся на дефолте провайдера — по пробе это output 3 токена,
фактически выключено).

## 4. Ловушки

### Anthropic `thinking` через RouterAI не работает

Официальная дока Anthropic говорит, что reasoning включается так:
```json
"thinking": {"type": "enabled", "budget_tokens": 4096}
```
Probe 2026-11-22: RouterAI принимает эту форму с HTTP 200, но **эффекта
ноль** — output 3 токена при `budget_tokens` 1024 и 4096, как и при
`disabled`. Работает только `reasoning.effort` → `reasoning_effort`.

### DeepSeek не документирует `reasoning_effort`

В официальном API DeepSeek такого параметра нет: режим выбирается **именем
модели** (`deepseek-reasoner` vs `deepseek-chat`). Наш `effort` уходит через
прокси-слой RouterAI, поэтому поведение не гарантировано контрактом
провайдера. Значения `low`/`medium`/`high` для DeepSeek — не документированная
им градация, а трансляция.

### `exclude` скрывает рассуждения, но не экономит

`reasoning: {"effort": "high", "exclude": true}` у Haiku убирает reasoning
из ответа (len 83 → 0), но `output_tokens` и `cost` **те же** (20,
0.001407 ₽). Это косметика вывода, а не рычаг стоимости. У DeepSeek
`exclude` не работает вовсе.

### `minimal` — дырявый уровень

GPT-5.1-семейство (и `gpt-6-luna` с ним) отвечает **400** на `minimal`.
Поэтому уровень убран из `REASONING_LEVELS` целиком: предлагать в UI
значение, которое ломает запрос, нельзя.

## 5. Как перепроверить

Все данные получены `scripts/reasoning_probe.py` — он гоняет **боевой**
`_build_request_kwargs` и `LLMClient`, а не копию логики.

```bash
# все модели и все кейсы (реальные платные запросы)
.venv/bin/python scripts/reasoning_probe.py

# одна модель
.venv/bin/python scripts/reasoning_probe.py --models anthropic/claude-haiku-5.5
```

Скрипт проверяет два набора кейсов:

- `CASES` — наши параметры (`reasoning_effort`, `verbosity`, `temperature`,
  `max_tokens`) через боевую сборку kwargs;
- `FORM_CASES` — сырые формы (`reasoning`, `thinking`, `include_reasoning`)
  через `extra_body` напрямую.

Метрики: `reasoning_tokens`, `output_tokens`, `input_tokens`, `cost`,
длина и начало текста рассуждений.

### Важно при интерпретации

Рассуждения **недетерминированы**: один и тот же кейс в двух прогонах дал
18 и 25 reasoning-токенов. Разброс сопоставим с разницей между уровнями
effort. Устойчив только бинарный эффект (`none` → 0). Для утверждений
о градации нужно 5–10 повторов на кейс.

## 6. Порядок сверки при добавлении модели

1. Добавить профиль в `agent_coder/llm/profiles.py` (пустой `{}` = sampling
   не отправляется).
2. Добавить ID в `agent_coder/config.py` (`CURATED_MODEL_IDS`).
3. Прогнать `scripts/reasoning_probe.py --models <id>`.
4. По результату:
   - `none` работает → добавить в `REASONING_NONE_MODELS`;
   - `none` даёт 400 → добавить в `REASONING_NO_NONE_MODELS`;
   - какие уровни реально включают reasoning → зафиксировать здесь в §3.
5. Обновить тесты в `tests/test_models.py` и `tests/test_model_profiles.py`.

## 7. Замеры и даты

| Дата | Что проверено | Итог |
|---|---|---|
| 2026-11-21 | `/models` vs `/models/{id}/endpoints` | агрегат врёт: `reasoning_effort` 0/5 у Haiku |
| 2026-11-22 | 3 модели × 10 кейсов через боевой клиент | `none` гасит reasoning у DeepSeek/Luna, 400 у Haiku |
| 2026-11-22 | unified `reasoning`, `thinking`, `include_reasoning` | RouterAI транслирует `reasoning.effort`; `thinking` игнорируется |

## 6. Дефолты и UI: Claude 5.5 и GPT-6 Luna

Настройки применяются к запросам через RouterAI; принятие параметра API не
гарантирует одинаковый эффект на всех задачах.

### Reasoning effort

- Claude Haiku 5.5, Sonnet 5.5 и Opus 5.5: дефолт `low`; в UI доступны
  `low`, `medium`, `high`, `xhigh`, `max`. `none` не предлагаем: Haiku его
  отвергает, Opus требует adaptive thinking, а проба Sonnet не подтвердила,
  что `none` действительно выключает reasoning.
- GPT-6 Luna: дефолт `none`; в UI доступны `none`, `low`, `medium`, `high`,
  `xhigh`, `max`. Пробы RouterAI приняли эти уровни; `minimal` вернул 400,
  `ultra` не проверялся и в UI не включён.

### Verbosity

Для Claude 5.5 и GPT-6 Luna дефолт `low`; в UI доступны `low`, `medium`,
`high`, `xhigh`, `max`. Пробы RouterAI приняли эти значения. Однако в
небольших экспериментах длина ответа не росла монотонно с уровнем, поэтому
verbosity — настройка подробности, а не лимит токенов и не гарантированный
способ снизить стоимость. Результаты зависят от задачи и модели.

`max_tokens` и общий лимит ответа не менялись: низкий потолок может обрезать
код или аргументы вызова инструмента.

## Суммаризация и tier-множители

Порог сжатия выбирается как `min(доля контекста, pricing cliff − margin)`
(индустриальный паттерн: `go-steer/core-agent`, Claude Code авто-сжимает
1M-модели около 400K, а не на 100% окна).

Суммаризатор — **tier-aware** (`_summary_model_for`):
- Claude → Haiku 5.5 (tier 100K);
- GPT/остальные → Luna (tier 272K);
- при превышении `tier_threshold` кандидата → `deepseek/deepseek-v4.1-flash-1017`
  (tier_threshold=0, без ×2/×5).

Лимиты истории: Claude Sonnet/Opus — **95K** (ниже ×5 у Haiku);
DeepSeek — 400K (у DeepSeek tier=0, скачка нет).

## Суммаризатор: выбор и сравнение

**Дефолт — `deepseek/deepseek-v4.1-flash-1017`** (tier=0, без ×2/×5).

Живое сравнение 2026-12-09 (одинаковый фрагмент кода, `reasoning_effort=none`):

| Модель | out tokens | cost | Закончил? | Комментарий |
|---|---|---|---|---|
| `deepseek-v4.1-flash-1017` | 339 | $0.000203 | ✅ | точен в коде, ёмкий |
| `qwen/qwen3.8-omni-flash` | 800 (упёрся в лимит) | $0.000376 | ❌ | дешевле за токен, но раздувается и обрезается |

Вывод: DeepSeek-flash — предсказуемее и дешевле **по факту** (несмотря на более
высокую цену за токен), потому что не раздувается и заканчивает мысль.

**Переключение:** `SUMMARY_MODEL=qwen/qwen3.8-omni-flash` в `.env` —
принудительный суммаризатор (для экспериментов).

**Tier-aware:** при превышении `tier_threshold` кандидата (Haiku 100K,
Luna 272K) — fallback на `deepseek-flash` (tier=0).
