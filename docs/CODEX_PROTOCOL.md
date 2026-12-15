# Codex App Server 0.177.4

Клиент этапа 1 рассчитан на Linux и Python 3.12+. Один контекст открывает один
процесс и выполняет один turn. Для следующего запроса нужно открыть новый
контекст и передать сохранённый доверенным вызывающим кодом thread ID.
Клиент не хранит привязки пользователей и не проверяет владельца диалога.

```python
async with asyncio.timeout(100), CodexClient(workspace, binary) as client:
    async for event in client.stream(prompt, resume=thread_id):
        if event["method"] == "item/agentMessage/delta":
            consume(event["params"]["delta"])
        if event["method"] == "turn/completed":
            status = event["params"]["turn"]["status"]
    thread_id = client.thread_id
```

Передавайте доверенные абсолютные пути к каталогу и исполняемому файлу.
Общий дедлайн задаёт вызывающий код. Каждый RPC ограничен 20 секундами.
Для остановки активного turn вызовите `await client.interrupt()`.
Подтверждение interrupt и терминальное событие ожидаются до 10 секунд.
Исходы `completed`, `failed`, `interrupted` различает потребитель.
Потеря соединения до терминального события считается ошибкой.
Содержимое событий может включать данные проекта. Не журналируйте его целиком.

## Проверка контракта

```bash
codex --version
schema_dir=$(mktemp -d)
codex app-server generate-json-schema --out "$schema_dir"
```

Сверены ClientRequest, ClientNotification, ServerRequest, ServerNotification,
v1/Initialize*, v2/GetAccount*, v2/ThreadStart*, v2/ThreadResume* и v2/Turn*.
[Документация протокола](https://developers.openai.com/codex/app-server/).

- Запуск через `codex app-server --stdio`. В stdout одна JSON-запись на строку
  без поля jsonrpc. Stderr вычитывается отдельно и отбрасывается.
- После initialize и initialized клиент проверяет account/read без
  принудительного обновления токенов. Допускается тип chatgpt.
- thread/start и thread/resume получают sandbox=read-only, approvalPolicy=on-request
  и approvalsReviewer=user. Проверяются cwd, провайдер openai и фактическая
  политика ответа. В turn/start передаётся sandboxPolicy с type=readOnly
  и networkAccess=false. Управляющее соединение Codex с OpenAI требует сети.
- Запросы разрешений получают отказ или пустой набор прав. Остальные
  входящие методы получают ошибку -32601. Интерактивного UI нет.
- Размер строки ограничен 8 МиБ, очередь ограничена 256 событиями.
  Переполнение завершает чтение с ошибкой. Повторного запуска задачи нет.
- На время жизни процесса клиент удерживает flock на каталоге ближайшего
  Git worktree или на самом workspace. Эту блокировку соблюдают только
  экземпляры клиента. Она не координирует AgentLoop, IDE и внешний CLI.
  Аварийное завершение родителя и потомки вне группы требуют отдельной защиты.

## Тестирование

```bash
python3 -m pytest -q tests/test_codex_client.py
CODEX_SMOKE=1 python3 -m pytest -q -s tests/test_codex_smoke.py
```

Вторая команда использует локальную авторизацию ChatGPT, расходует квоту
и создаёт диалог в профиле Codex. Она проверяет дельты, восстановление
контекста в новом процессе, interrupt и пустоту временного workspace.
Проверка не моделирует попытку записи или доступ к секретам через инструменты.
