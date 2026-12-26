# Security policy

Please report security problems privately through GitHub's
[private vulnerability reporting](https://github.com/seanleecoder/termux-agent-notify/security/advisories/new)
rather than in a public issue. Include the version (the newest heading in
CHANGELOG.md, or the commit), what you ran and what happened.

## Trust model

agent-notify runs as your local user, started by your coding agents' hooks,
and trusts that user's files and PATH. It does not defend against another
process running as the same user.

- The hook reads the JSON payload its harness passes and the session transcript
  the payload names: for a permission wait, and when a Cursor turn finishes or
  fails. On Android it runs
  `termux-notification`, and the tap action runs `am` and, inside tmux, `tmux`.
- On macOS the hook passes the title and body as separate arguments to
  `osascript` on PATH. The AppleScript source is fixed. Local process viewers
  may expose those arguments and Notification Center may retain previews.
  Set `AGENT_NOTIFY_REDACT=1` to omit session details from alerts.
- Notification text can contain prompt, command and error text from your
  sessions; see "Privacy and the lock screen" in the [README](README.md).
- Its state directory (`$XDG_STATE_HOME/agent-notify`, by default
  `~/.local/state/agent-notify`) holds one start time per running turn and
  small marker files, and in `backups/` private copies (mode 0600) of settings files. The installer
  checks that the backup directory belongs to you and has mode 0700 before
  creating a copy. A backup can remain if the installer detects a concurrent
  change and cancels the edit.
- The installer edits only the user-level hook files listed in the README, and
  only entries whose command runs `agent-notify.py`. It never writes Grok's own
  hook files.
