# Codex model settings (Telegram)

Settings are stored in the existing owner-scoped Codex SQLite database.
Schema v5 is an additive migration: existing sessions, threads and write
permissions are retained. If rolling back to software with schema v4,
restore a consistent pre-upgrade database backup while services are stopped.

* Settings → Model · profile: default for sessions inheriting the profile.
* Settings → Model · session: independent override or inherit the profile.
* Reasoning is advertised by model/list. The provider's model value (not
  its catalog id) is sent to the thread and turn. Selecting a live model
  initializes its advertised default effort if present.
* CLI / thread (Auto) omits explicit overrides; a resumed thread may keep
  previously persisted CLI/thread settings. It is not a forced reset.
* Reasoning · next task: explicitly choose a one-time effort for the current
  model; a persistent effort must already be configured so the next turn
  restores it. A newly admitted task consumes the override atomically,
  including if that task later fails or is cancelled. Duplicate request IDs
  do not consume another override. Session setting changes clear it; a
  profile change to an incompatible model/default requires clearing it.
* Catalog requests use the authenticated profile, without creating a thread
  or generating output. Results are cached for 120 seconds, with refresh.
  If unavailable, TELEGRAM_CODEX_MODELS is a manual fallback; no unsupported
  reasoning is invented. Model availability can change; errors never cause
  silent substitution of a different model.
* Task snapshots record requested settings and the model/effort reported when
  the thread is loaded. The latter is configuration telemetry, not proof
  of the actual inference model or per-turn effort after service-side routing.
* A saved legacy per-profile model is the fallback until profile defaults
  are explicitly saved in SQLite. Profile/session changes are blocked while
  tasks are active. All clients share the manager's admitted task snapshot.
* No changes to sandbox, approval, autonomous tools, services or Web UI.
  Legacy Web status labels may still show the old profile model; execution
  uses the shared manager and its persisted settings.
