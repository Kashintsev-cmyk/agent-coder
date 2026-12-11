"""Инструмент: выполнение команды в терминале с whitelist безопасных команд."""

from __future__ import annotations

import re
import shlex
from typing import Any

from agent_coder.shell_runner import clean_env, run_shell
from agent_coder.tools._scope import in_scope
from agent_coder.tools.registry import (
    Tool,
    ToolContext,
    ToolExecutionResult,
    ToolStatus,
)

TIMEOUT_SEC = 300
MAX_OUTPUT = 64_000


# --- Whitelist безопасных read-only команд ---
# Если команда матчится хотя бы одному шаблону И не содержит опасных символов,
# она выполняется БЕЗ approval.

# Опасные символы: редиректы, подстановки, точки с запятой, backticks, &&/||.
_FORBIDDEN = re.compile(r"[;&`$><\n(){}]|&&|\|\|")

# Секретные пути — всегда требуют approval.
_FORBIDDEN_PATHS = re.compile(
    r"(/etc/(shadow|gshadow|sudoers)(\.d)?|"
    r"\.ssh/|id_rsa|id_ed25519|id_ecdsa|"
    r"\.env(\.|$|\s)|\.credentials|\.netrc|\.pgpass|\.my\.cnf|"
    r"\.aws/|\.gcloud/|\.kube/|\.docker/config\.json|"
    r"\.npmrc|\.pypirc|\.git-credentials|"
    r"/proc/(?:\d+|self|thread-self)/environ)",
    re.IGNORECASE,
)

# Hard-block: команды, запрещённые ВСЕГДА, даже с yolo.
# Эти команды стирают данные без возможности восстановления —
# никакая автономность не оправдывает их выполнение агентом.
_HARD_BLOCK = re.compile(
    r"(?:"
    r"\brm\s+-[a-z]*[rf][a-z]*\s+/(?:\s|$)"  # rm -rf /
    r"|\brm\s+-[a-z]*[rf][a-z]*\s+/\*"  # rm -rf /*
    r"|\brm\s+-[a-z]*[rf][a-z]*\s+/(?:bin|boot|dev|etc|home|lib|proc|root|sbin|sys|usr|var)\b"
    r"|\bmkfs(?:\.\w+)?\b"  # mkfs, mkfs.ext4, ...
    r"|\bdd\s+.*of=/dev/(?:sd|nvme|hd|vd)"
    r"|\bdd\s+.*of=/dev/mmcblk"
    r"|:\s*\(\s*\)\s*\{"  # fork bomb :(){ :|:& };:
    r"|\bshred\s+/dev/"
    r"|\bwipefs\b"
    r"|\b>\s*/dev/(?:sd|nvme|hd)"
    r")",
    re.IGNORECASE,
)


# B9.2g.4: rm с -r И -f на критичный путь. Regex _HARD_BLOCK
# (`-[a-z]*[rf][a-z]*`) матчил только слитный кластер `-rf`/`-fr` —
# `rm -r -f /` (раздельные флаги) проходил. Хелпер парсит токены.
_RM_CRITICAL_PATHS = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/usr",
        "/var",
    }
)
_RM_INVOCATION = re.compile(r"(?:^|[\s;|&()])rm\s+([^\n;|&()]+)")


def _is_destructive_rm(command: str) -> bool:
    """rm с -r/-R (recursive) И -f/--force на критичный путь."""
    for m in _RM_INVOCATION.finditer(command):
        tokens = m.group(1).split()
        has_r = has_f = False
        targets: list[str] = []
        after_ddash = False
        for tok in tokens:
            if after_ddash:
                targets.append(tok)
                continue
            if tok == "--":
                after_ddash = True
                continue
            if tok.startswith("--"):
                low = tok.lower()
                if low == "--recursive":
                    has_r = True
                elif low == "--force":
                    has_f = True
                continue
            if tok.startswith("-") and len(tok) > 1:
                if "r" in tok or "R" in tok:
                    has_r = True
                if "f" in tok:
                    has_f = True
                continue
            targets.append(tok)
        if not (has_r and has_f):
            continue
        for t in targets:
            base = t.rstrip("/*")
            if (
                t in _RM_CRITICAL_PATHS
                or base in _RM_CRITICAL_PATHS
                or t.startswith(("/*", "~/"))
                or t in ("~", "$HOME")
            ):
                return True
    return False


# Каждый шаблон — regex, заякоренный с начала строки (^).
_SAFE_PATTERNS: list[re.Pattern] = [
    # --- Ресурсы ---
    re.compile(r"^df(\s+-\w+)*(\s+\S+)*$"),
    re.compile(r"^free(\s+-\w+)*$"),
    re.compile(r"^uptime(\s+-\w+)*$"),
    re.compile(r"^du(\s+-\w+)*(\s+\S+)+$"),
    re.compile(r"^lsblk(\s+-\w+)*$"),
    re.compile(r"^blkid(\s+\S+)?$"),
    re.compile(r"^swapon(\s+--show|\s+-s)?$"),
    re.compile(r"^swapoff\s+--show$"),
    re.compile(r"^mount(\s+\|\s+column\s+-t)?$"),
    re.compile(r"^findmnt(\s+\S+)?$"),
    re.compile(r"^stat\s+\S+$"),
    re.compile(r"^file\s+\S+$"),
    re.compile(r"^readlink\s+\S+$"),
    re.compile(r"^realpath\s+\S+$"),
    # --- Система ---
    re.compile(r"^whoami$"),
    re.compile(r"^id(\s+\S+)*$"),
    re.compile(r"^hostname(\s+-\w+)*$"),
    re.compile(r"^uname(\s+-\w+)*$"),
    re.compile(
        r"^date(?:\s+(?:-u|--utc|--universal|--rfc-email|-R|"
        r"--rfc-3339=\w+|-I(?:seconds|secs|ns|date|hours|minutes)?|"
        r"--iso-8601=\S+|--debug|--date=\S+|-d\s+\S+|\+\S+))*$"
    ),
    re.compile(r"^timedatectl(\s+status)?$"),
    re.compile(r"^locale(\s+-\w+)?$"),
    # --- /proc: глобальные ---
    re.compile(
        r"^cat\s+/proc/(loadavg|meminfo|cpuinfo|uptime|version|swaps|vmstat|"
        r"zoneinfo|filesystems|mounts|diskstats|interrupts|softirqs|buddyinfo|"
        r"slabinfo|pagetypeinfo|modules|partitions)$"
    ),
    re.compile(r"^cat\s+/proc/pressure/(cpu|memory|io)$"),
    # --- /proc: процесс ---
    re.compile(
        r"^cat\s+/proc/\d+/(status|smaps|smaps_rollup|statm|stat|cmdline|comm|"
        r"io|limits|maps|numa_maps|wchan|oom_score|oom_adj|oom_score_adj|"
        r"cgroup|mountinfo|net/dev|sched|schedstat|stack|syscall|timers|"
        r"uid_map|gid_map|autogroup)$"
    ),
    re.compile(r"^cat\s+/sys/fs/cgroup/[^\s]+$"),
    re.compile(r"^ls\s+/proc/\d+/$"),
    re.compile(r"^ls(\s+-\w+)*\s+/proc/\d+/(fd|cwd|exe|root|task)/$"),
    re.compile(r"^ls(\s+-\w+)*\s+/sys/fs/cgroup/[^\s]+$"),
    # --- Процессы ---
    re.compile(r"^ps\s+aux(\s+--sort=\S+)?$"),
    re.compile(r"^ps\s+-ef$"),
    re.compile(r"^ps\s+-eo\s+\S+$"),
    re.compile(r"^ps\s+-p\s+\d+$"),
    re.compile(r"^ps\s+-o\s+\S+\s+-p\s+\d+$"),
    re.compile(r"^pgrep(\s+-\w+)*\s+\S+$"),
    re.compile(r"^pstree(\s+-\w+)*(\s+\d+)?$"),
    re.compile(r"^top\s+-bn1(\s+-o\s+\S+)?$"),
    # --- Systemd ---
    re.compile(
        r"^systemctl\s+status\s+[\w@.\-]+"
        r"(\s+--no-pager|\s+--lines=\d+|\s+-n\s*\d+|\s+-l)*$"
    ),
    re.compile(r"^systemctl\s+is-active\s+[\w@.\-]+$"),
    re.compile(r"^systemctl\s+is-enabled\s+[\w@.\-]+$"),
    re.compile(r"^systemctl\s+show\s+[\w@.\-]+$"),
    re.compile(r"^systemctl\s+cat\s+[\w@.\-]+$"),
    re.compile(r"^systemctl\s+list-units(\s+--\S+)*$"),
    re.compile(r"^systemctl\s+list-unit-files(\s+--\S+)*$"),
    re.compile(r"^systemctl\s+list-timers(\s+--\S+)*$"),
    re.compile(r"^systemctl\s+--failed(\s+--no-pager)?$"),
    re.compile(r"^systemd-cgtop(\s+-\w+)*$"),
    # --- Docker (M6: только read-only через sudo -n, точный путь) ---
    # Без sudo docker-группы больше нет — прямой `docker ...` упадёт с
    # permission denied на socket. Whitelist пропускает только sudo -n
    # с абсолютным путём; sudoers (deploy/agent-coder-docker.sudoers)
    # ограничивает те же подкоманды. `run/exec/rm/...` не матчатся
    # (строгие regex с $). Pipe с sudo не проходит _ALLOWED_PIPES.
    re.compile(r"^sudo\s+-n\s+/usr/bin/docker\s+ps(\s+-\w+)*$"),
    re.compile(r"^sudo\s+-n\s+/usr/bin/docker\s+images(\s+-\w+)*$"),
    re.compile(r"^sudo\s+-n\s+/usr/bin/docker\s+stats\s+--no-stream$"),
    re.compile(r"^sudo\s+-n\s+/usr/bin/docker\s+inspect\s+\S+$"),
    re.compile(r"^sudo\s+-n\s+/usr/bin/docker\s+logs(\s+--tail\s+\d+)?\s+\S+$"),
    # --- Сеть ---
    re.compile(r"^ss(\s+-\w+)*$"),
    re.compile(r"^netstat\s+-t\w*$"),
    re.compile(
        r"^ip(?:\s+-br)?\s+"
        r"(?:a|addr|address|link|l|neigh|neighbor|n|route|r|rule|"
        r"netns|net|maddr|maddress|mroute|tunnel|tun|vrf|xfrm)"
        r"(?:\s+(?:show|list|get)(?:\s+\S+)*)?$"
    ),
    re.compile(r"^ping\s+-c\s+\d+\s+\S+$"),
    # --- Логи ---
    re.compile(
        r"^journalctl(\s+-u\s+[\w@.\-]+)?(\s+-n\s+\d+)?"
        r"(\s+--since\s+\S+)?(\s+--no-pager)?(\s+-p\s+\w+)?$"
    ),
    re.compile(r"^dmesg(\s+\S+)*$"),
    # --- Файлы (read-only) ---
    re.compile(r"^ls(\s+-\w+)*(\s+\S+)*$"),
    re.compile(r"^pwd$"),
    re.compile(r"^cat\s+\S+$"),
    re.compile(r"^head\s+(-\d+\s+)?\S+$"),
    re.compile(r"^tail\s+(-\d+\s+)?\S+$"),
    re.compile(r"^wc\s+(-\w+\s+)?\S+$"),
    re.compile(r"^find\s+\S+(\s+-name\s+\S+)?(\s+-type\s+\w+)?(\s+-maxdepth\s+\d+)?$"),
    re.compile(r"^tree(\s+-\w+)*(\s+\S+)?$"),
    # --- Контрольные суммы (read-only) ---
    re.compile(r"^md5sum(\s+-\S+)*(\s+\S+)*$"),
    re.compile(r"^sha(?:1|224|256|384|512)sum(\s+-\S+)*(\s+\S+)*$"),
    re.compile(r"^b2sum(\s+-\S+)*(\s+\S+)*$"),
    re.compile(r"^cksum(\s+-\S+)*(\s+\S+)*$"),
    # --- Система (read-only) ---
    re.compile(r"^lscpu(\s+-\w+)*$"),
    re.compile(r"^lsmem(\s+-\w+)*$"),
    re.compile(r"^lsmod$"),
    re.compile(r"^lspci(\s+-\w+)*$"),
    re.compile(r"^lsusb(\s+-\w+)*$"),
    # --- Процессы ---
    re.compile(r"^pidof\s+\S+$"),
    # --- Текст ---
    re.compile(r"^strings(\s+-\w+)*\s+\S+$"),
    re.compile(r"^paste(\s+-\w+)*\s+\S+(\s+\S+)*$"),
    re.compile(r"^fold(\s+-\w+)*\s+\S+$"),
    # --- Утилиты ---
    re.compile(r"^whereis\s+\S+$"),
    re.compile(r"^type\s+\S+$"),
    re.compile(r"^basename\s+\S+$"),
    re.compile(r"^dirname\s+\S+$"),
    # --- Утилиты ---
    re.compile(r"^which\s+\S+$"),
    re.compile(
        r"^nvidia-smi(?:\s+(?:-q|--query|--query-gpu=\S+|"
        r"--query-compute-apps=\S+|--format=\S+|-L|--list-gpus|"
        r"-l\s+\d+|--loop=\d+|-i\s+\S+|--id=\S+|"
        r"--filename=\S+|-h|--help))*$"
    ),
    re.compile(r"^lsof\s+-p\s+\d+$"),
    re.compile(r"^pmap(\s+-x)?\s+\d+$"),
    re.compile(r"^smem(\s+-\w+)*$"),
    re.compile(r"^vmstat(\s+\d+(\s+\d+)?)?$"),
    re.compile(r"^iostat(\s+-\w+)*$"),
    re.compile(r"^mpstat(\s+\d+(\s+\d+)?)?$"),
]


# Разрешённые команды для pipe: только read-only.
_ALLOWED_PIPES = re.compile(
    r"^(ps|cat|free|df|uptime|ss|ip|ls|head|tail|grep|wc|sort|uniq|cut|tr|"
    r"systemctl|journalctl|docker|lsof|du|smem|pmap|vmstat|iostat|mpstat|"
    r"which|uname|id|whoami|hostname|date|findmnt|stat|file|"
    r"lsblk|blkid|swapon|pstree|tree|readlink|realpath|locale|"
    r"find|sort|column|nl|rev|xxd|od|hexdump|"
    # B9.2g.6: текстовые утилиты (sed/awk дополнительно
    # проверяются в _is_read_only_part).
    r"sed|awk|rg|diff|cmp|comm|git|md5sum|sha(?:1|224|256|384|512)sum|b2sum|cksum|lscpu|lsmem|lsmod|lspci|lsusb|pidof|strings|paste|fold|whereis|type|basename|dirname)(?:\s+|$)",
    re.IGNORECASE,
)


# B9.2g.2 (BLOCKER): мутирующие подкоманды в pipe — запрещены.
# _ALLOWED_PIPES матчил только basename (docker, systemctl, ip, sort,
# find), поэтому `docker rm -f X | cat`, `systemctl restart foo | cat`,
# `ip link set eth0 down | cat`, `sort -o out.txt | ...`,
# `find . -delete | ...` проходили pipe-ветку без _SAFE_PATTERNS.
_MUTATING_PIPE_PATTERNS = re.compile(
    r"^(?:"
    r"docker\s+(?:rm|rmi|kill|stop|restart|start|run|exec|create|commit|"
    r"build|push|pull|tag|update|prune|system|volume|network|secret|"
    r"config|swarm|stack|node|service|image|container|plugin|context|"
    r"trust|rename|pause|unpause|attach|cp|diff|export|import|load|"
    r"save|login|logout|wait|events)\b"
    r"|systemctl\s+(?:start|stop|restart|reload|try-restart|"
    r"reload-or-restart|force-reload|enable|disable|reenable|preset|"
    r"mask|unmask|kill|link|revert|set-property|edit|isolate|halt|"
    r"poweroff|reboot|suspend|hibernate|hybrid-sleep|sleep|"
    r"daemon-reload|daemon-reexec|switch-root|exit|freeze|cancel|"
    r"clean|reset-failed|set-environment|unset-environment|"
    r"import-environment)\b"
    r"|ip\s+(?:link|addr|address|route|rule|neigh|netns|tunnel|"
    r"maddress|mroute|vrf|xdp)\s+(?:add|del|delete|set|change|replace|"
    r"flush|append|prepend|save|restore)\b"
    r"|date\s+-s\b"
    r"|timedatectl\s+set-\w+"
    r"|nvidia-smi\s+-(?:pl|pm|lgc|ac|rac|am)\b"
    r"|find\b[^\n;|&]*\s-(?:delete|exec(?:dir)?|ok(?:dir)?|fls|fprint0?|fprintf)\b"
    r"|sort\b[^\n;|&]*(?:\s-o\b|\s--output\b)"
    r"|git\s+(?:push|pull|fetch|commit|add|rm|mv|reset|checkout|"
    r"switch|rebase|merge|cherry-pick|stash|clean|gc|prune|"
    r"filter-branch|update-ref|replace|am|apply|bisect|notes|"
    r"submodule|worktree|config|branch\s+-[dDmMcC]|"
    r"tag\s+-[dasf]|remote\s+(?:add|remove|set-url|rename|set-head|prune)|"
    r"reflog\s+(?:expire|delete))\b"
    # B9.2g.6: rg умеет исполнение через --pre (препроцессор).
    r"|rg\s[^;|&]*--pre(?:-glob)?(?:=|\s)"
    r")",
    re.IGNORECASE,
)


def _split_pipes_safe(cmd: str) -> list[str] | None:
    """Разбить команду по `|` вне кавычек.

    Возвращает None, если кавычки не сбалансированы (подозрительная команда).
    Уважает одинарные и двойные кавычки, escape через \\.
    """
    parts: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escape = False

    for ch in cmd:
        if escape:
            current.append(ch)
            escape = False
            continue
        if ch == "\\" and not in_single:
            current.append(ch)
            escape = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
            continue
        if ch == "|" and not in_single and not in_double:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)

    if in_single or in_double:
        return None

    last = "".join(current).strip()
    if last:
        parts.append(last)
    return parts


def _is_safe_git_metadata(cmd: str) -> bool:
    """git read-only commands, которые выводят только метаданные/имена
    файлов, никогда — содержимое. Безопасны даже если pathspec содержит
    секретный путь (`.env` в `git log -- .env` только фильтрует, не читает).

    Блокируются: -p/--patch/-u/--full-diff/-U<n> (diff = content),
    :<path> (git show HEAD:.env), pipe (обрабатывается отдельно).
    Не в whitelist: show/diff/blame/grep/cat-file — они по умолчанию
    или по флагам выводят content.
    """
    if not cmd.startswith("git "):
        return False
    if _FORBIDDEN.search(cmd) or "|" in cmd:
        return False
    if re.search(
        r"(?:^|\s)(?:-p|--patch|-u|--full-diff|-U\d+|--unified)(?:\s|=|$)",
        cmd,
    ):
        return False
    # B9.2g.5 (BLOCKER): флаги записи в файл. `git log --output=/tmp/x`
    # пишет на диск, оставаясь в SAFE_SUBCOMMANDS (log). `-o` запрещаем
    # здесь же — для archive/bundle/format-patch/fast-export.
    if re.search(r"(?:^|\s)(?:--output(?:=|\s)|-o\s+\S)", cmd):
        return False
    if ":" in cmd:
        return False
    rest = cmd[len("git ") :].lstrip()
    if not rest:
        return False
    parts = rest.split()
    sub = parts[0]
    args = parts[1:]

    SAFE_SUBCOMMANDS = {
        "status",
        "log",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "rev-list",
        "describe",
        "shortlog",
        "show-ref",
        "for-each-ref",
    }
    if sub in SAFE_SUBCOMMANDS:
        return True

    if sub == "branch":
        # только listing, без мутаций
        MUT = {
            "-d",
            "-D",
            "-m",
            "-M",
            "-c",
            "-C",
            "-f",
            "--force",
            "--delete",
            "--move",
            "--copy",
            # B9.2g.7: -u/--set-upstream-to и --edit-description пишут
            # в .git/config (или зовут редактор), хотя sub выводит «список».
            "-u",
            "--set-upstream-to",
            "--unset-upstream",
            "--edit-description",
        }
        for a in args:
            if a in MUT or a.startswith(("-d", "-D", "-m", "-M", "-c", "-C", "-u")):
                return False
            if a.startswith(
                (
                    "--force",
                    "--delete",
                    "--move",
                    "--set-upstream-to",
                    "--edit-description",
                )
            ):
                return False
        return True

    if sub == "tag":
        # listing: без args или с -l/--list/-n/-v; любой positional = создание
        MUT = {
            "-a",
            "-s",
            "-f",
            "-d",
            "-m",
            "-F",
            "-u",
            "-e",
            "--annotate",
            "--sign",
            "--force",
            "--delete",
            "--message",
            "--file",
            "--local-user",
        }
        for a in args:
            if a in MUT or a.startswith(
                ("-a", "-s", "-f", "-d", "-m", "-F", "-u", "-e")
            ):
                return False
            if a.startswith(("--annotate", "--sign", "--force", "--delete")):
                return False
            if not a.startswith("-"):
                return False  # positional = name → create
        return True

    if sub == "remote":
        MUT = {
            "add",
            "remove",
            "rm",
            "set-url",
            "rename",
            "set-head",
            "prune",
            "update",
        }
        return all(arg not in MUT for arg in args)

    return False


# B9.2g.7: пишущие флаги у «в целом read-only» команд.
# Шаблоны вида `^dmesg(\\s+\\S+)*$` / `^tree(\\s+-\\w+)*(\\s+\\S+)?$`
# пропускали ЛЮБОЙ аргумент, включая флаги, которые пишут на диск или
# чистят состояние ядра:
#   dmesg -C/-c -D/-E -n  — очистка/правка ring buffer'а ядра;
#   tree -o FILE          — запись вывода в произвольный файл;
#   nvidia-smi --filename=/-l/--loop — запись в файл, бесконечный цикл;
#   file -C -m            — компиляция magic-файла на диск.
# Проверяем токены, а не регулярку: один список и на одиночные команды,
# и на части pipe, чтобы ветки не разъезжались.
_MUTATING_FLAGS: dict[str, tuple[str, ...]] = {
    "dmesg": (
        "-C",
        "-c",
        "-D",
        "-E",
        "-n",
        "-T",
        "-w",  # follow: не пишет, но висит до таймаута 300с
        "--follow",
        "--clear",
        "--read-clear",
        "--console-off",
        "--console-on",
        "--console-level",
    ),
    "tree": ("-o", "--output"),
    "nvidia-smi": ("-l", "-f", "--loop", "--filename"),
    "file": ("-C", "-c", "-m", "-f"),
}


def _has_mutating_flag(cmd: str) -> bool:
    """Есть ли у read-only команды флаг, который пишет/чистит (B9.2g.7)."""
    if not cmd:
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return True  # не разобрали — safe-side: аргументы непрозрачны
    if not tokens:
        return False
    flags = _MUTATING_FLAGS.get(tokens[0].rsplit("/", 1)[-1])
    if not flags:
        return False
    for tok in tokens[1:]:
        if tok == "--":
            break
        for flag in flags:
            if tok == flag or tok.startswith(flag + "="):
                return True
            # слитный кластер коротких флагов: `-lC`, `-no`
            if (
                len(flag) == 2
                and not flag.startswith("--")
                and tok.startswith("-")
                and not tok.startswith("--")
                and flag[1] in tok[1:]
            ):
                return True
    return False


def _strip_sq(text: str) -> str:
    """Вырезать одинарные кавычки: внутри '...' shell НЕ интерпретирует
    $, {}, () и т.д. Двойные кавычки не трогаем: там shell расширяет
    $ и backticks."""
    return re.sub(r"'[^']*'", "''", text)


def _is_safe_sed(cmd: str) -> bool:
    """sed — read-only печать. Обязателен -n (выборочная печать).

    Запрещены: -i/--in-place, -f/--file (скрипт из файла), команды
    w/W (запись в файл), r/R (вставка файла), e (исполнение) —
    включая флаги s///w и s///e. Эвристика по позиции команды."""
    if not re.match(r"^sed(\s|$)", cmd):
        return False
    if re.search(r"\s-i|--in-place|\s-f(?:\s|=)|--file=", cmd):
        return False
    if not re.search(r"\s-n(?:\s|$)", cmd):
        return False
    return not re.search(r"(?:^|[;{}\d,$/])\s*[wWrRe](?:\s|['\x22]|$)", cmd)


def _is_safe_awk(cmd: str) -> bool:
    """awk — read-only фильтрация/печать (B9.2g.6, строгая версия).

    Запрещены: -f/--file (программа из файла), -W exec/source,
    system(), getline, close(), fflush — внешние процессы/IO.
    Запрещены | и > в сырой строке: output-redirect awk
    ('{print > "f"}', '{print | "cmd"}') прячется в одинарных
    кавычках — _strip_sq в _is_read_only_part вырезал бы его.
    Известные FP (safe-side, уходят в approval): сравнения '> N'
    и разделитель -F'|' внутри программы.
    """
    if not re.match(r"^awk(\s|$)", cmd):
        return False
    if re.search(r"\s-f(?:\s|=|$)|--file=|\s-W\s*(?:exec|source)\b", cmd):
        return False
    if re.search(
        r"\bsystem\s*\(|\bgetline\b|\bclose\s*\(|\bfflush\b", cmd, re.IGNORECASE
    ):
        return False
    return not re.search(r"[>|]", cmd)


def _is_read_only_part(part: str) -> bool:
    """Единый предикат read-only сегмента (B9.2g.5, шаг 2).

    Одна логика на часть pipe: запрещённые символы, basename,
    мутации, git-метаданные. Одиночная команда переедет сюда
    после расширения аргументов (шаг 3-4) — тогда whitelist
    перестанет разъезжаться между ветками.
    """
    if not part:
        return False
    # ; & ` $ < > ( ) { } и \n (\n — разделитель команд в shell,
    # B9.2g.2: `ls | cat\nrm -rf X` шёл в shell).
    if re.search(r"[;&`$<>(){}\n]", _strip_sq(part)):
        return False
    if not _ALLOWED_PIPES.match(part):
        return False
    if _MUTATING_PIPE_PATTERNS.match(part):
        return False
    # B9.2g.7: пишущий флаг у read-only команды (`tree -o`, `dmesg -C`).
    if _has_mutating_flag(part):
        return False
    # B9.2g.5: git в pipe — только read-only метаданные
    # (git log --output=..., archive, bundle, format-patch, fast-export).
    if part.startswith("git ") and not _is_safe_git_metadata(part):
        return False
    # B9.2g.6: sed/awk — только печать, без записи/исполнения.
    if part.startswith("sed") and not _is_safe_sed(part):
        return False
    return not (part.startswith("awk") and not _is_safe_awk(part))


def _is_safe_command(args: dict[str, Any]) -> bool:
    """Проверяет, безопасна ли команда (whitelisted, без опасных символов)."""
    cmd = (args.get("command") or "").strip()
    if not cmd or len(cmd) > 300:
        return False

    # Safe read-only git metadata (logs, ls-files, status) — не выводит
    # содержимое, pathspec-фильтр не читает файл. Bypass _FORBIDDEN_PATHS.
    if _is_safe_git_metadata(cmd):
        return True

    # Секретные пути — всегда требуют approval
    if _FORBIDDEN_PATHS.search(cmd):
        return False

    # B9.2g.2 (BLOCKER): hard-block ДО pipe-split. Раньше `rm -rf / | cat`
    # проходил pipe-ветку (она не звала _HARD_BLOCK), а _execute блокировал
    # только после того, как is_call_allowed в PLAN уже вернул True.
    if _HARD_BLOCK.search(cmd) or _is_destructive_rm(cmd):
        return False

    # Pipe — если есть `|` (не только внутри кавычек), разбираем аккуратно
    if "|" in cmd:
        parts = _split_pipes_safe(cmd)
        if parts is None:
            return False
        # B9.2g.5 (шаг 2): единый предикат на каждую часть.
        return all(_is_read_only_part(part) for part in parts)

    # Одиночная команда
    if _FORBIDDEN.search(_strip_sq(cmd)):
        return False
    # B9.2g.7: флаг записи не пропускаем даже если regex шаблона совпал.
    if _has_mutating_flag(cmd):
        return False
    return _is_read_only_part(cmd) or any(p.match(cmd) for p in _SAFE_PATTERNS)


# --- B9.2h: scope-gate run_command (B11.3) ---
# В AUDIT с заданными audit_scopes команды, читающие файлы, ограничены
# областью аудита. Системные диагностики (df/ps/journalctl/docker ps/...)
# в гейт-набор не входят и проходят как раньше.
_SCOPE_ALL_PATH_CMDS = frozenset(
    [
        "cat",
        "head",
        "tail",
        "less",
        "more",
        "wc",
        "file",
        "stat",
        "strings",
        "nl",
        "xxd",
        "od",
        "hexdump",
        "tree",
    ]
)
_SCOPE_FIND_CMDS = frozenset({"find"})
# grep/rg/sed/awk: первый не-флаговый арг — паттерн/программа, пути после.
_SCOPE_ARGS_AFTER_FIRST = frozenset(
    ["grep", "egrep", "fgrep", "rg", "sed", "awk", "gawk"]
)
# Фрагменты программ (sed/awk), не пути: '{print $1}', 's/a/b/', 'x=1'...
_PROG_FRAGMENT = re.compile(r"[{}$()|;&=]")


def _gate_candidates(basename: str, tokens: list[str]) -> list[str] | None:
    """Кандидаты-пути для гейта; None — команда вне гейт-набора."""
    if basename in _SCOPE_ALL_PATH_CMDS:
        return tokens[1:]
    if basename in _SCOPE_FIND_CMDS:
        return tokens[1:2]  # у find путь — первый аргумент
    if basename in _SCOPE_ARGS_AFTER_FIRST:
        non_flag = [t for t in tokens[1:] if not t.startswith("-") and not t.isdigit()]
        return non_flag[1:]  # [0] — паттерн/программа
    return None


def _scope_violation(cmd: str, scopes: list[str]) -> str | None:
    """Текст ошибки, если cmd читает пути вне scopes; иначе None.

    Кавычки разбирает shlex; значения флагов (-n 5, -A 2, -c %s) и
    фрагменты программ пропускаются. Глоб ('bot/*.py') проверяется по
    каталогу-префиксу. Известные FP (safe-side): -e-паттерны grep и
    второй -e-скрипт sed попадут в кандидаты.
    """
    parts = _split_pipes_safe(cmd) if "|" in cmd else [cmd]
    if parts is None:
        return f"Ошибка: не удалось разобрать команду для scope-гейта: {cmd!r}"
    for part in parts:
        try:
            tokens = shlex.split(part)
        except ValueError:
            return f"Ошибка: не удалось разобрать часть команды: {part!r}"
        if not tokens:
            continue
        cands = _gate_candidates(tokens[0].split("/")[-1].lower(), tokens)
        if cands is None:
            continue
        for tok in cands:
            if (
                not tok
                or tok.startswith(("-", "%"))
                or tok.isdigit()
                or _PROG_FRAGMENT.search(tok)
            ):
                continue
            if tok.startswith("~"):
                return (
                    f"Ошибка: путь {tok!r} (вне workspace) вне области аудита {scopes}"
                )
            rel = tok
            globbed = re.split(r"[*?\[]", tok)[0]
            if globbed != tok and globbed.endswith("/"):
                rel = globbed  # каталог глоба: 'bot/*.py' -> 'bot/'
            if not in_scope(rel, scopes):
                return (
                    f"Ошибка: путь {tok!r} вне области аудита {scopes}. "
                    f"В PLAN читай только файлы из указанных путей."
                )
    return None


async def _execute(args: dict[str, Any], ctx: ToolContext) -> ToolExecutionResult:
    command = args.get("command", "").strip()
    if not command:
        return ToolExecutionResult("Ошибка: пустая команда", ToolStatus.ERROR)

    if _HARD_BLOCK.search(command) or _is_destructive_rm(command):
        return ToolExecutionResult(
            "🛑 Команда заблокирована на уровне безопасности: "
            "потенциально разрушительная операция "
            "(rm -rf /, mkfs, dd на диск, fork bomb и т.п.). "
            "Выполни вручную, если уверен.",
            ToolStatus.REJECTED,
        )

    if ctx.audit_scopes:
        gate_err = _scope_violation(command, ctx.audit_scopes)
        if gate_err:
            return ToolExecutionResult(gate_err, ToolStatus.REJECTED)

    result = await run_shell(
        command,
        cwd=ctx.workspace,
        timeout=TIMEOUT_SEC,
        max_bytes=MAX_OUTPUT,
        mask=True,
        env=clean_env(),
        pipefail=True,
    )
    if result.error and not result.timed_out:
        return ToolExecutionResult(
            f"Ошибка запуска: {result.error}",
            ToolStatus.ERROR,
            exit_code=result.returncode,
        )

    parts = [f"$ {command}"]
    if result.timed_out:
        parts.append(f"Команда прервана по таймауту ({TIMEOUT_SEC}с)")
    else:
        parts.append(f"exit code: {result.returncode}")
    if result.stdout:
        parts.extend(["--- stdout ---", result.stdout])
    if result.stderr:
        parts.extend(["--- stderr ---", result.stderr])
    if result.stdout_truncated or result.stderr_truncated:
        parts.append(
            f"⚠️ ВЫВОД ОБРЕЗАН: лимит захвата — {MAX_OUTPUT} байт на поток. "
            "Хвост не передан и недоступен из этого результата. "
            "Если нужен фрагмент файла проекта, используй search, read_file "
            "или read_files. Для другого безопасного read-only результата "
            "запроси только нужную часть. "
            "Не повторяй команды с возможными побочными эффектами ради вывода."
        )

    if result.timed_out or result.returncode != 0:
        status = ToolStatus.ERROR
    elif _is_safe_command({"command": command}):
        status = ToolStatus.SUCCESS_NO_CHANGE
    else:
        status = ToolStatus.SUCCESS_EFFECT_UNKNOWN

    return ToolExecutionResult(
        output="\n".join(parts),
        status=status,
        exit_code=result.returncode,
    )


run_command_tool = Tool(
    name="run_command",
    description=(
        "Выполнить shell-команду в рабочей директории. Для поиска и чтения "
        "файлов проекта используй search, read_file или read_files, а не shell. "
        "В PLAN без "
        "подтверждения разрешены только read-only формы из whitelist "
        "(аргументы и флаги тоже ограничены): df, free, uptime, du, lsblk, "
        "blkid, swapon, swapoff --show, mount, findmnt, stat, file, readlink, "
        "realpath, whoami, id, hostname, uname, date, timedatectl status, "
        "locale, cat, ps, pgrep, pstree, top, systemctl status/is-active/"
        "is-enabled/show/cat/list-units/list-unit-files/list-timers/--failed, "
        "sudo -n /usr/bin/docker ps/images/stats --no-stream/inspect/logs, "
        "ss, netstat, ip (только просмотр), ping, journalctl, dmesg, ls, pwd, "
        "head, tail, wc, find (без записи), tree, md5sum, sha1sum, sha224sum, "
        "sha256sum, sha384sum, sha512sum, b2sum, cksum, lscpu, lsmem, lsmod, "
        "lspci, lsusb, pidof, strings, paste, fold, whereis, type, basename, "
        "dirname, which, nvidia-smi (только просмотр), lsof, pmap, smem, "
        "vmstat, iostat, mpstat. Для pipe разрешены read-only части: ps, cat, "
        "free, df, uptime, ss, ip, ls, head, tail, grep, wc, sort, uniq, cut, "
        "tr, systemctl, journalctl, docker, lsof, du, smem, pmap, vmstat, "
        "iostat, mpstat, which, uname, id, whoami, hostname, date, findmnt, "
        "stat, file, lsblk, blkid, swapon, pstree, tree, readlink, realpath, "
        "locale, find, column, nl, rev, xxd, od, hexdump, sed, awk, rg, diff, "
        "cmp, comm, git, md5sum, sha1sum, sha224sum, sha256sum, sha384sum, "
        "sha512sum, b2sum, cksum, lscpu, lsmem, lsmod, lspci, lsusb, pidof, "
        "strings, paste, fold, whereis, type, basename, dirname. Для git "
        "разрешены только read-only метаданные: git status, git log, git ls-files, "
        "git ls-tree, git rev-parse, git rev-list, git describe, git shortlog, "
        "git show-ref, git for-each-ref, а также списки git branch/tag/remote. "
        "git diff и git show не входят в whitelist run_command; для истории и "
        "содержимого коммитов используй git_log/git_diff, не run_command. "
        "Pipe (|) разрешён только между "
        "read-only частями. Всё остальное (например, rm, kill, redirects, `;` "
        "и sudo кроме указанного docker) требует approval. Таймаут 300 секунд. "
        "Вывод ограничен 64000 байт на поток."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "Команда целиком"},
        },
        "required": ["command"],
    },
    executor=_execute,
    requires_approval=True,
    read_only=False,
    is_safe_call=_is_safe_command,
)
