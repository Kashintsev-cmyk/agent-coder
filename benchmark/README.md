# Live model benchmark

Набор содержит 12 задач (6 create, 3 refactor и 3 fix) и запускает каждую
запускает каждую в отдельном git worktree. Сравниваются семь базовых моделей проекта и новые кандидаты. DeepSeek V4.1 Flash
и Gemini 3.8 Flash присутствуют в обоих списках, поэтому в прогоне каждый ID
встречается один раз — всего 11 моделей:

**Базовые модели проекта**

- `deepseek/deepseek-v4.1-flash`
- `openai/gpt-5.6-luna`
- `z-ai/glm-5.3-flash`
- `google/gemini-3.8-flash`
- `moonshotai/kimi-k2.7-code`
- `anthropic/claude-sonnet-5.5`
- `x-ai/grok-4.7`

**Новые кандидаты**

- `anthropic/claude-opus-5.5`
- `openai/gpt-6-astra`
- `moonshotai/kimi-k3`
- `z-ai/glm-5.3`

## Мини-пилот: Telegram-бот прогноза погоды

Чтобы быстро сравнить стиль работы моделей на одной одинаковой задаче создания,
используйте пустой starter-проект и задачу в `weather_task.json`. Fixture создаёт
одинаковую структуру в отдельном worktree для каждого кандидата. Реализуется бот,
который отвечает на `/weather <город>` и получает прогноз через Open-Meteo.

Сначала проверьте план (6 моделей — 6 запусков, без расходов):

```bash
python -m benchmark.runner --tasks benchmark/weather_task.json \\
  --models anthropic/claude-opus-5.5 openai/gpt-6-astra google/gemini-3.8-flash \\
  moonshotai/kimi-k3 deepseek/deepseek-v4.1-flash z-ai/glm-5.3
```

Запуск с реальными вызовами провайдера:

```bash
python -m benchmark.runner --run --tasks benchmark/weather_task.json \\
  --models anthropic/claude-opus-5.5 openai/gpt-6-astra google/gemini-3.8-flash \\
  moonshotai/kimi-k3 deepseek/deepseek-v4.1-flash z-ai/glm-5.3 --case-timeout 900
```

Это будет именно **сравнение новых шести кандидатов**, а не семи базовых моделей.
Если нужен контрольный baseline — добавьте их ID в `--models`.

## Запуск

Сначала проверьте план без расходов:

```bash
python -m benchmark.runner
```

Один тестовый кейс на всех моделях:

```bash
python -m benchmark.runner --run --task-id fix-01 --case-timeout 900
```

Полный раунд:

```bash
python -m benchmark.runner --run --max-iterations 12
```

Результаты, логи и worktree-сессии сохраняются в абсолютном каталоге
`benchmark/results/<timestamp>/`. Worktree запускается с `--cwd .`, чтобы путь
рабочей директории не дублировался внутри самого worktree.
Для сопоставимости запускайте раунд с одного commit и не меняйте `.env` между
моделями. `--run` намеренно обязателен: он вызывает RouterAI и расходует баланс. По умолчанию
на один кейс отводится 900 секунд; измените `--case-timeout` или задайте `0`,
чтобы отключить лимит. При таймауте кейс получает `returncode: 124`, сохраняется
в `results.json`, а раунд продолжает работу.

## Интерпретация

У задач есть setup-скрипты в `benchmark/fixtures/`: они разворачивают
отдельный проект или bug в worktree до запуска модели.

`results.json` собирает return code, время, число запросов/инструментов, RouterAI
usage/cost, результаты тестов и список изменённых или новых файлов.
Успех — технический сигнал: качество решения, прохождение тестов и лишние
изменения нужно проверить по логам и диффам.

Перед сравнением полезно повторить каждый кейс 2–3 раза и считать средние, медиану стоимости и success rate отдельно по категориям. Не делайте
вывод о превосходстве модели по одному прогону.

## A/B-пилот workflow-подсказок

`workflow_tasks.json` содержит четыре сопоставимых кейса: небольшую пару PLAN/ACT,
а также задачи на async cancellation и многомодульный CLI. Оба профиля используют
те же задачи, фикстуры, модель и код агента: `baseline` запускает исходный текст
задачи, а `optimized` добавляет короткую workflow-подсказку
(раньше остановить исследование в PLAN, группировать связанные действия в ACT).
Это **пилот пользовательских prompt-протоколов**, а не сравнение system prompt
или конфигурации ядра. Для проверки изменений самих системных промптов нужен
отдельный кодовый профиль/commit.

Сначала dry-run, он не вызывает модель и не расходует баланс:

```bash
.venv/bin/python -m benchmark.runner \\
  --tasks benchmark/workflow_tasks.json \\
  --models deepseek/deepseek-v4.1-flash \\
  --variants baseline optimized --repeats 2
```

Если план выглядит корректно, добавьте `--run` для живого прогона. Для первого
пилота рекомендуется один недорогой model ID и `--max-cost` как общий лимит:

```bash
.venv/bin/python -m benchmark.runner --run \\
  --tasks benchmark/workflow_tasks.json \\
  --models deepseek/deepseek-v4.1-flash \\
  --variants baseline optimized --repeats 2 --max-cost 20
```

Каждая пара получает отдельный worktree и каталог сессии; A/B-кейсы идут рядом,
а результат маркируется `mode`, `variant`, `repeat`, числом LLM-запросов и tool
calls. `success` — только технический сигнал, **не оценка качества**. Сверьте
логи и `quality_review` в `results.json`; сравнивайте стоимость, запросы, время и
качество минимум по двум-трём повторам. `iterations` и `llm_requests` обозначают
запросы к модели, `tool_calls` считает ответы инструментов, а `tool_metrics`
содержит разбивку по инструментам и повторы чтения/поиска.
