# Changelog

## Unreleased

- Claude no longer reports "background work continues" for a turn it starts itself,
  when a background task or subagent finishes, if that turn launched more work that
  still runs. The run is still reported in total when all work is done. Prompts you
  type meanwhile report as before, and so does a turn that leaves only older shells
  or monitors, such as a dev server.
- A background task that finishes during a Claude turn no longer restarts that
  turn's timer, which could lose its "finished" alert.
- Antigravity stays quiet while background commands or subagents run and reports
  the total when they are done. Its subagents' own turns are no longer reported.
  A server left running there silences later "finished" alerts in that conversation.
- The Cursor CLI notifies when a turn in its terminal UI finishes, with the project
  and duration, or fails, with the error. Cancelled turns stay quiet, and turns
  that did not start with a prompt, such as `!command`, report only a failure. It
  runs no hook for questions, approvals or headless runs. Rerun the installer to
  wire `~/.cursor/hooks.json`. Until then, a Cursor that ran the Claude file's
  `Stop` hook goes quiet instead of reporting "Claude finished".
- Wiring Cursor also makes it run any other `UserPromptSubmit` and `Stop` hooks in
  your Claude settings. The installer says so when `~/.claude/settings.json` has some.
- The hook runs the notifier itself; `lib/procgroup.py`, the copy of
  agent-check's process library, is gone. A stuck notifier is still killed with
  its process group after 5 seconds or when the hook is cancelled.

## 0.1.0

First public release.

- Notifications on Android (Termux) and macOS when Claude Code, Codex,
  Antigravity or Grok Build needs you or finishes a turn of 30 seconds or more;
  Claude and Grok API errors at once. One hook script, `agent-notify.py`, and an installer,
  `install-hooks.py`, for each tool's user-level hooks.
- macOS hooks use the built-in `osascript` for Notification Center alerts.
  Set `AGENT_NOTIFY_BACKEND` to override automatic selection. Replacement
  and tap actions are Android-only.
- CI runs the offline tests on Linux and macOS with Python 3.11 and 3.14.
- The installer recognises its entries by their command, wherever the script
  lives, and replaces them in one write per file. It leaves a matching Codex
  `notify` in place, including comments and multiline formatting.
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
- After the first pause, Claude and Grok also report long turns while only
  shells or monitors remain and no one-shot Grok wake is pending.
- When several late Claude calls from the same message overlap after the
  original calls finish, the wait clears once all their results arrive.
- The installer keeps a JSON file's indentation and writes its text without
  `\u` escapes when it rewrites it, and says `NOT removed from` when
  `--remove` refuses a file.
- An ID-less Claude permission wait checks subagent calls back to the last
  startup or resume, so a queued prompt doesn't expire after ten minutes.
- Claude's `SessionStart` (startup, resume) drops a run's parked start, so the
  first turn after a restart reports its own duration. Rerun the installer to
  wire it.
- A Codex permission wait follows the call whose arguments hold the waiting
  command; without one clear match, a later Codex call keeps the wait open.
  The preview joins command arguments instead of showing just the program.
- Deeply nested arguments no longer exhaust the hook's call stack.
- A review-shaped Codex `Stop` whose delivery fails leaves the report and
  the original turn start to the `notify` that follows.
- Durations that are negative, infinite or not a number fall back to their
  defaults.
- A tap opens Termux in the Android user the hook runs in, not always user 0.
- `lib/procgroup.py` is agent-check's, copied unchanged at v0.1.0-2-g8f019f9.
