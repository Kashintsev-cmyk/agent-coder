# Autonomous development in the selected project

Select the project with write access and give the task to Agent Coder or Codex.
In a standalone Git project, both executors can run the fixed checks and commit
selected files on the current local branch while holding the task's workspace
lease. An initially empty Git index is required to preserve staged user changes.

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

## Automatic tools

Codex declares these tools when starting a new write thread. Availability in a
resumed thread depends on the App Server retaining its tool declarations.
Agent Coder offers the same model-facing tools. Its broader `run_checks` tool
also supports fixed mypy and Bandit checks. The local checkpoint stages the
explicit file list and commits on the current branch. A failed operation may
leave staged changes for review.

Agent Coder can read other projects under `AGENT_CODER_BOTS_DIR` with
`@project/path`. Codex reads the same projects by their filesystem paths.
Edits, checks and local commits belong to the selected workspace. Use
`/push` in Telegram or the Git panel in Web to review the branch and
destination and confirm publication. Both executors use the same project
operation for push.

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
