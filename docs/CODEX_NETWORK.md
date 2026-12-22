# Codex: network and project-local uv cache

New Codex sessions with write access to the selected project have network
access by default. Read-only sessions have no network access. The operator can
restrict networking by setting `TELEGRAM_CODEX_NETWORK_WORKSPACES` in the
service environment to a colon-separated list of exact canonical project paths.
An explicitly empty value disables networking.

```dotenv
TELEGRAM_CODEX_NETWORK_WORKSPACES=/home/botuser/bots/ipa_helper
```

The setting applies to new client connections after service configuration is
reloaded. The Telegram and Web menus report the configured policy. The
workspace-write policy still bounds file writes to the selected project.

For write-enabled Codex, Agent commands with a workspace lease and an explicit
environment, and uv bootstrap, the default cache is `.cache/uv` within the
selected project. Agent commands and bootstrap retain deliberate operator
environment overrides. Codex uses copies rather than cross-cache hardlinks
and disables automatic Python downloads; use an already installed interpreter.
Existing cache-path symlinks are rejected. Do not stage the cache in Git.

No sudo or deployment changes are included.
