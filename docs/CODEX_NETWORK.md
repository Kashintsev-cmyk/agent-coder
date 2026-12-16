# Codex: network and project-local uv cache

Network access remains off by default. An operator can set
`TELEGRAM_CODEX_NETWORK_WORKSPACES` in the bot service environment to a
colon-separated list of exact absolute, canonical project paths. Example:

```dotenv
TELEGRAM_CODEX_NETWORK_WORKSPACES=/home/botuser/bots/ipa_helper
```

This requires a separate, deliberate service configuration change and restart.
It does not grant write permission, enable networking in Read-only, or add
writable roots. It applies only to new Codex client connections; the Telegram
and Web menus report the configured policy, not a live connectivity probe.

Enabling the network is an elevated-trust decision: it enables network access
rather than a domain/port allowlist. The workspace-write sandbox constrains
writes, not all reads. Never enable it for untrusted code or prompts, and
protect readable credentials. Keep the deployment environment under operator
control. Existing systemd limits, approvals and process locks are unchanged.

For write-enabled Codex, Agent commands with a workspace lease and an explicit
environment, and uv bootstrap, the default cache is `.cache/uv` within the
selected project. Agent commands and bootstrap retain deliberate operator
environment overrides. Codex uses copies rather than cross-cache hardlinks
and disables automatic Python downloads; use an already installed interpreter.
Existing cache-path symlinks are rejected. Do not stage the cache in Git.

No sudo or deployment changes are included.
