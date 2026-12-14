# Changelog

## 0.1.0

First public release.

- Termux notifications when Claude Code, Codex, Antigravity or Grok Build needs
  you or finishes a turn of 30 seconds or more; Claude and Grok API errors at
  once. One hook script, `agent-notify.py`, and an installer,
  `install-hooks.py`, for each tool's user-level hooks.
- The installer recognises its entries by their command, wherever the script
  lives, and replaces them in one write per file.
- The installer refuses duplicate JSON keys and checks for concurrent edits
  before backup and replacement. It saves private copies (0600) in
  `$XDG_STATE_HOME/agent-notify/backups/`, which must belong to you and have
  mode 0700.
- `AGENT_NOTIFY_REDACT=1` sends what happened without its text.
- Notification tags are `<prefix><tool>-<8 hex digits>` (`AGENT_NOTIFY_ID_PREFIX`,
  default `agent-notify-`), never all digits. A notification shown under an
  earlier 4-digit tag is not replaced by the next one after upgrading.
- A Claude subagent's permission wait is settled only by the subagent's own
  transcript, never by the main thread's calls or turn end.
- Claude keeps the original start across new prompts during background work
  and reports the total duration when the work finishes.
- When several late Claude calls from the same message overlap after the
  original calls finish, the wait clears once all their results arrive.
- The installer keeps a JSON file's indentation and writes its text without
  `\u` escapes when it rewrites it, and says `NOT removed from` when
  `--remove` refuses a file.
- `lib/procgroup.py` is agent-check's, copied unchanged at v0.1.0-2-g8f019f9.
