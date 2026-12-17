# Autonomous development: isolated clone and offline verification

This change does not alter the Codex sandbox, systemd, sudo or network policy.

## Workflow (Telegram, both executors)

1. Select the source project, with write access, but no running task.
2. `/isolate my-project-refactor feature/refactor` → confirm. An independent
   Git repository is created from the current committed HEAD and reachable
   history. Dirty and untracked files, other branches, local Git config,
   hooks, origin and virtual environment are not copied. The source is not
   changed. Review the committed history for sensitive content first; name
   checks cannot detect secrets in source text or historical commits.
3. Select the new project in /projects, select/create a session; /bootstrap
   prepares its own virtual environment (trusted code only, as before).
4. `/test preflight` → confirm. It probes socketpair, asyncio.to_thread,
   local TCP bind, temporary SQLite, and the local pytest installation.
   `/test pytest` or `/test ruff` → confirm. Preflight runs before either.
5. Existing /stage and /commit operate on the clone after confirmation.
   No automatic push or merge. Clone deliberately has no remote; the owner
   must configure a reviewed origin before using /push.
   Integration of the refactor into the source remains operator-controlled.

Tests run in bwrap, with new user, network, PID, IPC and UTS namespaces,
a read-only selected workspace, /usr as read-only system runtime,
private /tmp, no host HOME, /run, systemd socket or sibling projects.
Git metadata and project work/cache directories are masked. Only a
standalone clone is supported. Obvious sensitive paths and links are
rejected; never put credentials or production data in a test clone.
This is not a content scanner, nor a resource quota. Tests requiring
writes to the source directory must use temporary fixtures instead.
No host dependency install, arbitrary shell, network fallback, or sudo.
The app refuses if namespaces are unavailable. Do not relax system-wide
security settings just to make this feature work.

## Optional automatic checks in Codex

After successful /test preflight, an operator may explicitly set
`TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES` in the bot service environment to exact,
colon-separated canonical paths of reviewed test clones, e.g.

    TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES=/home/botuser/bots/my-project-refactor

Default is off. This is separate from network and write allowlists.
In a new write-enabled Codex session, the experimental App Server
dynamic tool `agent_coder_check` offers only preflight, pytest or ruff
under the already admitted lease. The same opt-in grants the fixed
`agent_coder_checkpoint` tool for local commits on a non-main/master branch
of a standalone clone: explicit file list, empty index at start, existing
managed Git validations, no remote access. A failed operation may leave
staged changes for manual review. Existing threads may need a new session.
Read-only and other workspaces cannot call it. If the installed App Server
does not accept dynamic tools, leave the opt-in unset and use /test.
The tools do not authorize arbitrary external commands, push or merge.
Agent Coder can use the same manual /test command; its model-facing
tool registry is not changed by this patch.

Codex write sessions use .codex-work/tmp for temporary files, without
adding writable roots. The directory is private and ignored locally;
managed Git stage, commit and push reject this artifact path.
