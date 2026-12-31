# agent-notify

Notifications on macOS and Android (Termux) when Claude Code, Codex, Antigravity or Grok
Build **needs you** or **finishes a turn** that ran 30 seconds or longer. The Cursor CLI
notifies about finished turns only.
One hook script, wired into each tool's user-level hooks. Python standard
library only.

```
Claude needs you · my-project        Claude needs your permission to use Bash
Codex finished · api                 after 4m: All tests pass.
Grok stopped with an error · web     rate_limit: 529 overloaded
```

This is an unofficial tool, not affiliated with or endorsed by Anthropic,
OpenAI, Google, xAI or Anysphere. Claude Code, Codex, Antigravity, Gemini, Grok
and Cursor are trademarks of their owners.

## Privacy and the lock screen

Read this before you install. A notification can show:

- the agent's last message, when a turn finishes (not from Cursor);
- the question it asks you;
- the tool and command waiting for approval, **with its arguments**, which can
  contain paths, hostnames or secrets;
- the API error text when a turn fails;
- the project directory's name, in the title.

Text is clipped to 140 characters and otherwise sent as it is, not redacted.
Android shows notifications on the lock screen unless you tell it not to, and
may copy them to a paired watch or keep them in notification history.

- On macOS, Notification Center can retain alerts. In System Settings →
  Notifications, restrict previews and lock-screen visibility. Notification
  text also travels in command arguments, which local process viewers may show.
- To keep the text off the lock screen, turn on Android's **hide sensitive
  content** for lock-screen notifications (system-wide, or for Termux:API in its
  app notification settings).
- To keep it out of notifications altogether, set `AGENT_NOTIFY_REDACT=1` in the
  environment the agents run in. Notifications then say only what happened:
  "Needs approval", "Has a question", "Waiting for you", "See the session." or
  "after 2m", with no project name.

## Requirements

- Git and Python 3.11 or later. Check `python3 --version` on the PATH used by
  your agents, especially when starting them from a GUI.
- Any of `claude`, `codex`, `agy`, `grok`, `cursor-agent`. Each is optional; a
  tool the installer does not find is skipped. Setup detects `agy` and
  `cursor-agent` on `PATH` even before their first launch.

### macOS

Use a logged-in desktop session with the built-in `osascript` on PATH
(normally in `/usr/bin`). No extra notification app is required. Try this
from the checkout before installing hooks.

```sh
echo '{"message":"Test notification"}' | python3 -I agent-notify.py claude notice
```

If no banner appears, check the sender's notification permissions, alert
style and sound in System Settings → Notifications, then check Focus.
A successful submission can still be hidden. Headless and SSH sessions
may have no access to the desktop.

### Android

- Android with [Termux](https://termux.dev) and the **Termux:API** app. Install
  both from the same source (for example both from F-Droid): apps from
  different sources are signed differently and cannot talk to each other.
  Allow notifications for Termux:API.
- `pkg install python termux-api git`. Python 3.11 or later.
- For a tap to open Termux: Android's **Display over other apps** permission
  for Termux (Settings → Apps → Termux). Without it the tap does nothing, and
  no error says so.

## Setup on either platform

```sh
git clone https://github.com/seanleecoder/termux-agent-notify ~/termux-agent-notify
python3 -I ~/termux-agent-notify/install-hooks.py
```

Then open `codex` once and accept its hooks review: Codex runs new or changed
hooks only after you approve them.

The installer edits only user-level files, and only its own entries:

| | File | Needs you | Finished |
|---|---|---|---|
| Claude Code | `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR`) | permission prompt, `AskUserQuestion`, MCP input | `Stop`; `StopFailure` errors too; `SessionStart` (startup, resume) drops a stale run's start |
| Codex | `~/.codex/hooks.json`, `config.toml` (or `$CODEX_HOME`) | `PermissionRequest`, `request_user_input` | `Stop`; `/review` via `notify` in `config.toml` |
| Antigravity | `~/.gemini/config/hooks.json` | `ask_question` only: its hooks have no permission event | `Stop`; errors too, cancels never |
| Grok Build | runs the Claude file's hooks | permission prompt, `ask_user_question` | `Stop`; `StopFailure` errors too, cancels never |
| Cursor CLI | `~/.cursor/hooks.json` | nothing: it runs no hook for a question or an approval | `stop`, in the terminal UI only; errors too, cancels never |

- It recognises its entries by their command (`python3 … agent-notify.py
  <tool> <event>`), wherever the script lives. Re-running it after you move
  the checkout replaces the old entries in the same write that adds the new
  ones. Every other hook is left alone.
- The installer refuses invalid JSON or TOML and repeated JSON keys at any
  depth. If you pasted two lists under the same event, combine them first.
- Before changing an existing file it saves a private copy (mode 0600) in
  `$XDG_STATE_HOME/agent-notify/backups/` (default
  `~/.local/state/agent-notify/backups/`). That directory must belong to you
  and have mode 0700. If it doesn't, the installer refuses the edit and
  leaves the directory permissions alone.
- The installer checks for changes before backup and again just before
  replacing the file. If it detects another save, rerun setup or removal
  after the other writer finishes. Avoid simultaneous edits because a save
  between the last check and replacement can still be lost.
- `install-hooks.py --remove` takes the hooks out again. It checks both the
  configured and default Claude settings files even after Grok is uninstalled.
- Codex: the installer sets the top-level `notify` in `config.toml` only where
  you have none. A `notify` of your own is left alone, and then `/review` does
  not notify. The installer can update its own command even if a TOML
  formatter wraps the array across lines. If the command already matches,
  setup leaves the file and its formatting alone.
- Grok Build runs the hooks in `~/.claude/settings.json` (its
  `[compat.claude] hooks`, on by default), so the installer wires that file even
  without Claude, when it finds `~/.grok` or `grok` on PATH. When Claude's
  `CLAUDE_CONFIG_DIR` points elsewhere, both files are wired. Grok's runs are
  titled "Grok". The installer never writes Grok's own hook files. With
  `[compat.claude] hooks = false`, Grok sends no notifications.
- Cursor ignores its whole hooks file if one thing in it is wrong. The installer
  refuses a file without a valid `version`, because adding one would switch on
  hooks that never ran. It also refuses comments, which Cursor allows.
  - An event Cursor 2026.12.23 does not know is reported and kept: a newer Cursor
    may know it. If it is a typo, Cursor runs none of the file's hooks. The same
    goes for a setting that version rejects, such as `"timeout": 0`; it is named
    like `stop[0].timeout`. A `matcher` that does not compile is not detected.
  - Cursor takes `//` and `/*…*/` for comments even inside a command. The installer
    writes such a slash as `\u002f`, the same text in JSON. It refuses a file where
    Cursor already misreads a command; escape those slashes yourself after checking
    that you want the command to run.
- Cursor also runs the hooks in `~/.claude/settings.json`. The Claude entries stay
  quiet there, so a turn is reported once, as Cursor's.
- **Wiring Cursor switches on other Claude hooks.** Cursor runs Claude's
  `UserPromptSubmit` and `Stop` hooks only once its own file has hooks for the same
  moments, as these entries do. Any others you have in `~/.claude/settings.json`, or in
  a project's `.claude/settings.json` or `settings.local.json`, then run in Cursor
  too. The installer names the events it finds in the first of these files. Cursor
  ignores `CLAUDE_CONFIG_DIR` and Claude's `disableAllHooks`.

## Behaviour

- A turn that ends in under 30 seconds stays quiet; you were probably watching.
  Claude's and Grok's API errors (`StopFailure`) alert at once, however short
  the turn. An Antigravity turn that ends in an error reports it, after the
  same 30 seconds. A turn you cancelled in Antigravity stays quiet.
- A finished Cursor turn shows the project and duration, without the last message:
  Cursor stores the model's hidden reasoning in the same text as its answer.
- A failed Cursor turn alerts at once, with Cursor's error text, or after a second
  if Cursor's transcript does not say how it ended. A cancelled one stays quiet. A
  prompt you queue while Cursor works is timed from when you sent it.
- Cursor turns that did not start with a prompt of yours report only a failure:
  `!command`, `/summarize`, building a plan, finished background work and follow-ups
  from other `stop` hooks. Cursor does not say when they started. `cursor-agent -p`
  runs no hook at a turn's end, and nothing is sent while Cursor is still trying
  to reconnect. The desktop app is untested.
- Claude, Grok and Antigravity stay quiet the first time a turn ends with background
  work in flight. When the work finishes, you get the total duration
  ("after 2h00m in total"), even if you submitted more prompts meanwhile.
  In Claude and Grok, if only shells or monitors remain, later turns that reach
  the threshold also report their own duration ("after 2m (background work
  continues)"). This way a dev server can't silence every later turn. A turn that
  Claude starts itself, to pick up finished work, stays quiet if it launched more
  work that still runs. When one of two parallel builds finishes, its turn can
  still report early. Grok's turns stay quiet while a one-shot wake is pending.
- Antigravity doesn't say what is still running. A dev server you leave running
  there silences "finished" alerts in that conversation until it stops. Questions
  still alert, and so do errors after 30 seconds. Its subagents' own turns are
  not reported.
- When Claude starts or resumes a session, it drops the previous run's
  timer so the next turn reports its own duration. Rerun the installer once
  after upgrading to wire that `SessionStart` hook. A Grok run left unfinished
  that way still reports its old start once, and is pruned after 2 days.
- A **permission** wait from Claude or Codex is held for 20 seconds while
  automatic approval runs. The alert is dropped if the turn ends or the
  transcript confirms the waiting call finished. When the hook has no call
  ID, all calls open at the start of the wait must finish. Incomplete
  transcripts can mean an extra alert. Claude raises a background subagent's
  prompt without naming the subagent, so an ID-less Claude wait is also sent
  while a subagent from this session has a call open, even after a long
  wait. Codex sends no call ID, so its wait follows the call whose arguments
  hold the waiting command. Without one clear match, any later Codex call
  keeps the wait open until it finishes. Grok's waits are sent at once.
  See [docs/harnesses.md](docs/harnesses.md).
- A hook never fails the agent's turn: every error exits 0, and Antigravity
  and Cursor always get a JSON reply. If Antigravity sends a question without a
  recognizable tool name, the hook cannot safely allow it and the question
  may be denied. A stuck notifier is killed after 5 seconds with
  its process group.

| Feature | Android (Termux) | macOS |
|---|---|---|
| Delivery | Termux:API | Notification Center via AppleScript |
| Follow-up alerts | One per session, grouped by agent | Alerts can stack. Check the session before acting on an old request. |
| Questions, approval waits and errors | High priority | Requests the Glass sound. Normal completions request no sound. |
| Tap | Opens Termux in the same Android profile and switches to the agent’s pane inside tmux | No terminal activation or pane switch |

Termux cannot select a specific session on its own. Run the agent inside
tmux to return to its pane.

## Configuration

All are environment variables of the agent's process:

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_NOTIFY` | `1` | `0` silences every notification |
| `AGENT_NOTIFY_BACKEND` | `auto` | `osascript` on macOS, `termux` elsewhere. Set either name explicitly to override. |
| `AGENT_NOTIFY_MIN_SECONDS` | `30` | how long a turn must run before its end notifies |
| `AGENT_NOTIFY_SETTLE_SECONDS` | `20` | how long a permission wait is held |
| `AGENT_NOTIFY_REDACT` | unset | `1` sends what happened without its text (see Privacy) |
| `AGENT_NOTIFY_ID_PREFIX` | `agent-notify-` | Android notification tag prefix |

An empty or unknown backend or a missing executable fails delivery without
trying another backend. The hook still exits successfully.

A duration that is negative, infinite or not a number counts as its default.

Termux:API uses a notification's `--id` as an Android tag, and a notification
with the same tag replaces the earlier one. Tags here are
`<prefix><tool>-<8 hex digits>`, for example `agent-notify-claude-1a2b3c4d`. They
always contain the tool's name, so they never equal a numeric id another
script uses.

Scheduled or headless runs that should stay silent can set `AGENT_NOTIFY=0`,
or turn hooks off in the tool itself (Claude's `disableAllHooks`).

## Files

- `agent-notify.py`: the hook. Turn timers, Claude session timestamps,
  Codex delivery markers and Cursor cancel markers live in
  `$XDG_STATE_HOME/agent-notify/`; entries older than two days are pruned.
- `install-hooks.py`: the installer.
- `lib/config_edit.py`: safe edits of the harnesses' JSON and TOML files.

How each harness's hooks behave, and what was verified live, is in
[docs/harnesses.md](docs/harnesses.md).

## Tests

```sh
python3 -B -m unittest discover -s tests
```

See [AGENTS.md](AGENTS.md).

## See also

[termux-ai-usages](https://github.com/seanleecoder/termux-ai-usages) shows the
plan usage of Claude Code, Codex, Antigravity and Grok Build in one ongoing
notification, with matching status lines. The two are independent: install
either or both, in any order.

## License

MIT; see [LICENSE](LICENSE).
