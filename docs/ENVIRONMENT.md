# Окружение botuser (host-level)

Знание о host-tooling, которое **не хранится в репо** (root-owned или
multi-project). При переносе на другой хост — воспроизвести вручную.

## Docker read-only для /server (M6)

Бот **не входит** в docker-группу (членство = root-эквивалент через socket:
`docker run -v /:/host` даёт полный доступ к FS хоста). Read-only docker
диагностика (`/server → 🐳`) идёт через `sudo -n /usr/bin/docker …` с узким
sudoers — только `ps/images/stats --no-stream/inspect/logs`.

Установка (один раз, root) — команды с 4-пробельным отступом:

    # 1. Шаблон из репо
    sudo install -o root -g root -m 0440 deploy/agent-coder-docker.sudoers \
         /etc/sudoers.d/agent-coder-docker

    # 2. Синтаксис
    sudo visudo -c -f /etc/sudoers.d/agent-coder-docker

    # 3. Путь docker — сверить с `which docker` (шаблон: /usr/bin/docker)
    which docker

    # 4. Smoke от botuser
    sudo -u botuser sudo -n /usr/bin/docker ps

Если docker в `/usr/local/bin/docker` — поправить пути в
`deploy/agent-coder-docker.sudoers` **и** в
`agent_coder/tools/run_command.py` (`_SAFE_PATTERNS`, те же regex).

Строки в `run_command._SAFE_PATTERNS` строгие (с `$`): `sudo -n
/usr/bin/docker ps; rm -rf /` не пройдёт — `_FORBIDDEN` блокирует `;`/`&&`/
`>`, а pipe с `sudo` не матчится `_ALLOWED_PIPES`. Write-команды
(`run/exec/rm/...`) не входят ни в `_SAFE_PATTERNS`, ни в sudoers.

---

## Workspace-write и systemd

Перед первой установкой создайте каталоги от имени botuser с режимом 0700
командой `install -d -m 700 ~/.agent-coder/sessions ~/.codex ~/.cache/agent-coder`.
Для существующего хоста сначала сделайте резервную копию. Согласуйте
`SESSIONS_DIR=/home/botuser/.agent-coder/sessions` с unit. Не переносите
уже перенесённое хранилище повторно. После остановки всех писателей
`python3 scripts/repair_session_paths.py` показывает число исправимых ключей.
Опция `--apply-with-backup /абсолютный/новый/каталог` сохраняет копии
изменяемых JSON и обновляет только read_paths для существующих файлов.
work_state содержит текстовые заметки, изображения в сообщениях встроены.

Сервису нужны RW для проектов, профиля и состояния. Для выбранного проекта
Codex получает отдельную политику sandbox. Внутри unit исходники редактируемы,
.env и .venv доступны только для чтения. Это не обеспечивает секретность .env.
После проверки изменений кода учитывайте их выполнение при следующем запуске.
Проверяйте монтирования из namespace работающего сервиса через
`sudo nsenter -t "$(systemctl show -p MainPID --value agent-coder-bot)" -m findmnt -T /home/botuser/bots/agent-coder/.env`
и аналогично для .venv, agent_coder, ~/.codex и ~/.agent-coder/sessions.

Ранее созданные `AUDIT_REPORT.md` не удаляются автоматически. Их
дальнейшее хранение и права доступа определяются настройками файловой
системы; агент больше не создаёт такие отчёты.

---

## botctl — управление systemd-ботами

`/usr/local/bin/botctl` (`root:root`, `0755`) — обёртка над `systemctl` и
`journalctl` для 11 ботов (включая `agent-coder-bot`). Список сервисов —
переменная `SERVICES` внутри файла, правится там же (sudoers не трогаем).

```
sudo botctl list                          # все боты: статус + enabled
sudo botctl status agent-coder-bot        # один бот
sudo botctl restart agent-coder-bot       # рестарт
sudo botctl logs agent-coder-bot          # journalctl -n 100
sudo botctl logs-follow agent-coder-bot   # journalctl -f
```

**Имя юнита — `agent-coder-bot.service`**, не `agent-coder`. Исторически
`SERVICES` содержал `agent-coder` — исправлено 2026-10-19 (сессия B7):
`agent-coder-bot` вместо `agent-coder`. Если команда `botctl ... agent-coder`
падает с `Unit ... could not be found` — значит правка откатилась.

## ~/.bashrc — universal multi-project

301 строка, без секретов (`export *_KEY/_TOKEN/_SECRET` отсутствуют).
Проект-релевантное для agent-coder:

- **Автоактивация venv при `cd` в `~/bots/<project>`**: ищет
  `venv/bin/activate` **или** `.venv/bin/activate` (правка 2026-10-19,
  B7: раньше `.venv` не находился, `agent-coder` оставался без venv).
- `p <name>` — переход в `~/bots/<name>` с автовенв и `export PROJECT`.
- `ptail`, `plog`, `pdb` — для проектов с `logs/trading.log` и
  `db/trading.db` (carry-farm и т.п.), **не** для agent-coder.
- `prestart` — рестарт сервиса; маппинг `futures_3.0 → carry-farm`.
- Цветные хелперы `ok/fail/warn/info/note`, `hdr/subhdr/sep` — для
  оформления вывода в интерактиве.

## Установка на новом хосте

1. Скопировать `botctl` в `/usr/local/bin/`, `chmod 755`,
   `chown root:root`, добавить NOPASSWD в `/etc/sudoers.d/` (по вкусу).
2. `.bashrc` — минимум: `PROJECTS_DIR`, `__auto_project` с `venv`/`.venv`,
   `PATH="$HOME/.local/bin:$HOME/bin:$PATH"`.
3. `agent-coder-bot.service` — симлинк из `deploy/` в
   `/etc/systemd/system/`, `systemctl daemon-reload`, `systemctl enable`.
4. Проверка: `sudo botctl list | grep agent-coder-bot` → `active`,
   `bash -ic 'cd ~/bots/agent-coder && echo $VIRTUAL_ENV'` → `.venv`.

## GitHub CLI (`gh`) — host-level, боту не нужен

`gh` нужен человеку, а не боту: смотреть CI с хоста — `gh run list`,
`gh run watch`, `gh pr checks`. Бот в `gh` не ходит вовсе:
GitHub-интеграция — `httpx` + `GITHUB_TOKEN` (`agent_coder/github_api.py`),
push — обычный `git` по SSH.

В apt-репозиториях Ubuntu 22.04 (jammy) пакета `gh` нет — только
официальный репозиторий `cli.github.com`:

```bash
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
  | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
sudo apt update && sudo apt install -y gh
gh auth login          # или GH_TOKEN=… из .env
```

Пакет ставится в `/usr/bin/gh` — этот путь есть и в
`PATH` юнита (`deploy/agent-coder-bot.service:15`).

**Грабли:**

- **Ставится только из интерактивного шелла.** Юнит идёт с
  `NoNewPrivileges=true` (`deploy/agent-coder-bot.service:40`), поэтому
  `sudo` из-под бота падает: `sudo: The "no new privileges" flag is set`.
  Это by design (hardening), а не баг.
- `~/.local/bin/gh` бот не увидит: этого пути нет в `PATH` юнита.
- Если `gh` когда-нибудь понадобится **боту** — он пишет конфиг в
  `~/.config/gh`, а `ProtectHome=read-only` (`:42`) сделает это
  `EROFS`. Нужен `ReadWritePaths=-/home/botuser/.config/gh` либо
  аутентификация через `Environment=GH_TOKEN=…`.

## См. также

- `deploy/agent-coder-bot.service` — юнит (версионируется).
- `AGENTS.md` — принципы проекта и известные расхождения.
- `docs/FINDINGS.md` — backlog B1–B5 и история багов.
