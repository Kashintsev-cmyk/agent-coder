# Managed GitHub push

In a private owner Telegram chat choose Agent Coder or Codex, select a
write-enabled project and use `/push` (no arguments). Confirm the displayed
repository, branch, local commit SHA, remote tip and outgoing changes.
The command sends only the confirmed SHA to the same-named branch at the
literal SSH GitHub origin. It does not stage, commit, fetch, merge, update
upstream, deploy, or force-push.

Only one direct origin URL is accepted. A different or multiple push URL is
rejected. The Git config is read as inert data with includes disabled; none
of its settings are used for execution. Git hooks and replace refs are
disabled. The separate network operation permits only SSH, with fixed
OpenSSH arguments, strict host key checking and no interactive prompt,
SSH agent, forwarding or user SSH configuration. Default identity and
known_hosts files must already be available to the service. No Codex shell
network permission or extra filesystem privileges are granted.

If a remote commit is not available locally or is not an ancestor, use SSH
to reconcile history first. New branches are allowed. Confirmation is
invalidated when the local fingerprint, branch, destination, or remote tip
changes. A normal non-forced push also handles concurrent remote updates;
it is not an atomic compare-and-swap with the preview. After a timeout,
check GitHub before retrying.

Outgoing commit history is checked for known sensitive path patterns
(including files since deleted); excessive output is rejected. This is
not content scanning. Review commits for secrets before confirming.
Only committed objects are sent, not uncommitted working files. This
managed Telegram command is separate from the legacy Agent git_push tool.
