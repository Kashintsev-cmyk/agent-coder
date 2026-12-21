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
3. The bot selects a new session in the clone and records the owner-confirmed
   grant for its directory identity. If auto-selection fails, select the copy
   in /projects and check /autonomy. /bootstrap prepares its own virtual
   environment (trusted code only, as before).
4. `/test preflight` → confirm. It probes socketpair, asyncio.to_thread,
   local TCP bind, temporary SQLite, and the local pytest installation.
   `/test pytest` or `/test ruff` → confirm. Preflight runs before either.
5. Both executors can use agent_coder_check and agent_coder_checkpoint in
   an opted-in clone. Existing /stage and /commit still require confirmation.
   No automatic push or merge. Clone deliberately has no remote; the owner
   must configure a reviewed origin before using /push.
6. Select the original project and use /integrate <clone-name> <review-name>
   to preview and confirm import into a NEW review branch (see below).

Tests run in bwrap, with new user, network, PID, IPC and UTS namespaces,
a read-only selected workspace, /usr as read-only system runtime,
private /tmp, no host HOME, /run, systemd socket or sibling projects.
Git metadata and project work/cache directories are masked. Standalone
clones reject obvious sensitive paths and links. Checks of the primary
`agent-coder` repository use a temporary read-only snapshot of tracked
and non-ignored working files, including uncommitted changes. Recognized
sensitive paths are omitted, links are refused, and the local virtual
environment is mounted separately read-only. Checkpoint permissions are
independent of this snapshot. Never put credentials or production data in
test source files.
This is not a content scanner, nor a resource quota. Tests requiring
writes to the source directory must use temporary fixtures instead.
No host dependency install, arbitrary shell, network fallback, or sudo.
The app refuses if namespaces are unavailable. Do not relax system-wide
security settings just to make this feature work.

## Automatic tools and operator override

Confirmed /isolate grants are stored outside the project, bound to the
directory and Git metadata identities, and can be revoked with /autonomy off
while idle. Explicit deployment allowances remain independent. After
successful /test preflight, an operator may also explicitly set
`TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES` in the bot service environment to exact,
colon-separated canonical paths of reviewed test clones, e.g.

    TELEGRAM_CODEX_AUTONOMOUS_WORKSPACES=/home/botuser/bots/my-project-refactor

The environment list defaults to empty. Both grant methods are separate from network and write allowlists.
In a new write-enabled Codex session, the experimental App Server
dynamic tool `agent_coder_check` offers only preflight, pytest or ruff
under the already admitted lease. The same opt-in grants the fixed
`agent_coder_checkpoint` tool for local commits on a non-main/master branch
of a standalone clone: explicit file list, empty index at start, existing
managed Git validations, no remote access. A failed operation may leave
staged changes for manual review. Existing threads may need a new session.
Read-only and other workspaces cannot call it. If the installed App Server
does not accept dynamic tools, revoke the grant (and remove any explicit
environment allowance for the clone), then use /test.
The tools do not authorize arbitrary external commands, push or merge.
Agent Coder offers the same model-facing check and checkpoint tools. Its
existing run_checks uses bwrap in opted-in clones, including fixed mypy and
Bandit runs, and retains its existing approval and verification rules. Within
those clones legacy model-facing Git mutation tools are refused; use the
managed checkpoint or Telegram commands. Existing general Agent shell
capabilities and approval mechanisms are unchanged. A grant is not an OS
security boundary against arbitrary host code running as botuser.

Codex write sessions use .codex-work/tmp for temporary files, without
adding writable roots. The directory is private and ignored locally;
managed Git stage, commit and push reject this artifact path.

## Confirmed review integration

/integrate is available to both executors. It locks both standalone repositories,
requires a clean tracked clone on a development branch, and requires the
current source HEAD to be an ancestor of the clone HEAD. Preview binds the
selected paths, identities, branches, HEADs and index fingerprints. Confirmation
imports committed objects via a local bundle and creates only a new
review/<name> branch using compare-and-create. It never checks out, modifies the
current branch or working files, pushes, restarts, or deploys. Untracked and
uncommitted files are not transferred. A failed import may leave unreachable
Git objects; existing branches are not overwritten. Divergent histories need
manual review and integration. Sensitive path and tree checks do not prove
that committed contents are secret-free.

Run /test preflight in the actual service before relying on the automatic
tools. App Server dynamic-tool compatibility is experimental; no automatic
fallback to a less isolated test runner is provided.
