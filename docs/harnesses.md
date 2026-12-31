# How each harness's hooks behave

What agent-notify relies on in each tool, and what was seen live. The versions
are the ones observed; later releases may differ. Reports of drift are welcome
(see AGENTS.md).

## Permission waits in Claude Code and Codex

The hook notes the transcript size before detaching. After the hold it reads
up to 1 MiB on either side of that offset, in memory. An applicable turn end
or abort settles the wait. An explicitly different turn does not.

With a call ID, only a matching result settles the call. Otherwise the hook
reconstructs the calls open at the offset from the beginning of the file or
the last turn boundary. All must finish before the alert is dropped. A
missing opener, a clipped history without a boundary, or a new call that
appears before the pending calls finish leaves the wait uncertain. The hook
then sends the alert unless it sees the turn end. This can produce extra
alerts, especially for large transcripts. The tests simulate parallel
results, delayed writes and incomplete transcripts.

Once the calls open at the offset have finished, later work in the window is
no sign of a wait, except a Claude `tool_use` that carries the `message.id` of
one of those calls. Several such siblings can overlap. Each needs a matching
result before the hook drops the alert. If an unknown call makes tracking
uncertain while a sibling is pending, later siblings cannot clear the wait
on their own.

Codex rollout items carry no message grouping, and Codex 0.177.3's
`PermissionRequest` input has no call ID: its schema (`permission-request.command.input`,
in the binary) has `tool_name`, `tool_input`, `turn_id` and an optional
`agent_id`, and no other fields. The hook therefore looks for the waiting
command, `tool_input.command` of 8 characters or more, among the calls open at
the wait (from a complete history) and those opened since. It looks in their
arguments, JSON-decoded, or in a code-mode call's input. Exactly one match
becomes the call that must finish. Without one, any Codex call opened after the
open calls finish reopens the wait until it finishes too. That can cost an
extra alert when the next call outlasts the hold. A call written after the
others' outputs has not been observed for a waiting command, but would no
longer go unseen.

If `tool_input.command` is an argument list, the hook joins its strings with
spaces for both matching and the permission preview. The 8-character minimum
applies only to matching. The preview still respects clipping and redaction.
The tests simulate list input and deeply nested arguments. The hook walks
arguments iteratively; if Python cannot decode a deeply nested payload, a
wait may have only generic text.

Codex `web_search_call` and `image_generation_call` items without a `call_id`
are run by the API, never approved, and are skipped.

A hook that runs inside a Claude subagent carries `agent_id`, and its
`transcript_path` names the main session's transcript, where the main thread's
calls and turn ends say nothing about the subagent's wait. The hook then reads
`agent_transcript_path` if the payload has one, or else the subagent's own
transcript beside the main one, `<session>/subagents/agent-<agent_id>.jsonl`
(the layout Claude Code 2.1.346 writes, with the same `tool_use` and
`tool_result` lines and no `turn_duration`). Without a readable transcript it
alerts at once.

A background subagent's prompt is different. In a live trial (Claude Code
2.1.346, manual mode), its `permission_prompt` `Notification` carried no
`agent_id` and no `tool_use_id`, only "Claude needs your permission". Its
`PermissionRequest` did carry `agent_id`. The main thread's turn end then fell
inside the hold, 14.2 s after the alert, and would have settled the wait. So an
ID-less Claude wait settles only if, in addition, no subagent in this session
has a call open. A queued prompt can outlast a fixed time window.

The main session's `startup` or `resume` writes an empty `.session` marker.
Only transcripts modified strictly before that marker are excluded. Without
a reliable marker (including after two days), all transcripts in that
session's subagent directory count. More than 16 files, one over 4 MiB,
an unparsable line or a read error keeps the alert. An abandoned call or
a busy session can therefore cause extra alerts for main-thread waits.

## Background shells and monitors in Claude Code and Grok Build

The first `Stop` with background work saves the start and stays quiet.
On later stops, if **only** `shell` or `monitor` tasks remain and there is
no one-shot Grok wake pending, a turn with its own start that meets the
duration threshold reports "background work continues". The saved start
still times the final "in total" report. A wake without its own start,
an unknown task type or a mix with other work stays quiet during the pause.
So does a Claude wake that launched one of the remaining tasks (see below).

Claude's [Stop input](https://code.claude.com/docs/en/hooks#stop-input)
doesn't say whether a shell will finish. The hook doesn't guess from the
command. A long follow-up during a finite build can therefore notify too.
The tests simulate both harnesses' task lists.

## Claude Code

- Hooks: `SessionStart` (`startup|resume`), `UserPromptSubmit`, `Stop`, `StopFailure`, `Notification`
  (`permission_prompt|elicitation_dialog`) and `PreToolUse`
  (`AskUserQuestion|ask_user_question`) in the user-level settings file.
- `StopFailure` runs instead of `Stop` when an API error ends the turn. Its
  `error` is only a class (`rate_limit`, …); the detail is in `error_details` or
  `last_assistant_message`. The hook needs a Claude Code that knows the event
  (2.1.346 does).
- A `Stop` with `background_tasks` in flight is a pause, not an end (payload
  verified live, 2.1.302). `/simplify`'s reviewers are such tasks.
  The hook saves the earliest start separately across pauses and new prompts.
  The first normal `Stop` with no work left reports the total duration once.
  A `StopFailure` alerts immediately and leaves the saved start for a later wake.
- Claude runs `UserPromptSubmit` for its own wakes too (seen live, 2.1.358). The
  `prompt` starts with `<task-notification>` for a finished background shell and
  `<agent-message from="…">` for a subagent's report. During a pause such a wake
  stays quiet, however long it runs, if it launched a task that still runs: Claude
  waits again. The saved start keeps the task IDs of the last `Stop` to tell. If
  only older shells or monitors remain, the work may be done beside a server, so a
  wake that reaches the threshold reports "background work continues". Of 189 such
  wakes in one user's transcripts, 179 had launched a shell. The hook can't tell a
  server from the second of two parallel builds, so the first one's wake can report
  early. A task without an ID keeps the wake quiet.
- Work that finishes during a turn submits its notification within that turn, with
  the turn's `prompt_id`; a wake that starts a turn has a new one (seen live,
  2.1.358). The start marker holds the `prompt_id`, so the first keeps the turn's
  timer and the second drops a start left by a turn interrupted with Esc, which
  runs no `Stop`.
- `SessionStart` (matcher `startup|resume`) drops that saved start. In a live
  trial (2.1.346), `/exit` with a background task asks to stop it, or to move
  the session to the background. The second continues under a new session ID
  (`SessionStart` source `fork`) in a transient daemon. Either way the old
  session ID's run is over. `--resume` keeps the ID with source `resume`.
  `/compact` sends `compact` and the task keeps running, so it keeps the start.
  `claude attach` to a background session fires no `SessionStart`. A forked
  run's own end has no saved start and reports "Turn finished".
- A `permission_prompt` can arrive while auto mode is deciding. In isolated
  manual permission trials with Claude Code 2.1.346, the notification had no
  call ID. The transcript already showed one open `tool_use` in the serial
  trial and two in the parallel trial. The corresponding `tool_result`
  entries matched by `tool_use_id`. A `turn_duration` line ends the turn.
- `idle_prompt` is not wired: it fires a minute after every finished turn,
  which the "finished" notification already covered.

## Codex

- Hooks (`~/.codex/hooks.json`, stable in 0.162) use Claude's shape and stdin
  fields. There is no `Notification` event. Notifications use
  `UserPromptSubmit`, `Stop`, `PermissionRequest` and `PreToolUse`
  (`request_user_input`).
- **New or changed hooks don't run until you approve them in the TUI**
  ("hooks need review").
- `PermissionRequest` runs before the `auto_review` reviewer (0.163.0), so it
  fires for calls nobody is asked about. The hook pairs `*_call` with
  `*_call_output` by `call_id` and checks for `task_complete` or `turn_aborted`.
  In a Codex 0.177.3 automatic review trial, two parallel commands produced
  separate item completions within a single `custom_tool_call`. Only one
  matching output followed. An individual `item_completed` cannot settle
  that wait. The trial captured the final rollout but did not establish
  when the opener was written relative to `PermissionRequest`.
- **`/review` runs no `Stop` hook.** It runs as an internal child thread, for
  which the hook runtime returns early (0.162.1). `UserPromptSubmit` still
  fires, with the parent's `session_id` and the review's `turn_id`.
- Only the legacy top-level `notify` in `config.toml` fires after a review. It
  is an argv array; Codex appends one JSON argument with hyphenated keys
  (`thread-id`, `turn-id`, `last-assistant-message`, …) and closes stdin. A
  review's last message is JSON with `findings` and `overall_correctness`.
- `notify` fires after every turn, **after** `Stop` (seen live). So the
  notifier acts on reviews only, and a `Stop` that reported a review-shaped
  answer (`codex exec --output-schema`) leaves a marker so the following
  `notify` stays quiet. If delivery fails or is cancelled, the hook removes
  that marker and leaves the original start time for the following `notify`.
  A `notify` that already saw the marker doesn't retry.
- `notify` is fire-and-forget: a one-shot `codex review` exits about 0.4 s
  later and takes its child with it (seen live). The notifier forks into a
  session of its own first.

## Antigravity

- Hooks live in `~/.gemini/config/hooks.json`, keyed by **hook name**
  (`agent-notify`); payload keys are camelCase (`conversationId`,
  `workspacePaths`). Events: `SessionStart`, `PreToolUse`, `PostToolUse`,
  `PreInvocation`, `PostInvocation`, `Stop`. There is **no permission or
  notification event**, so only `ask_question` reaches you.
- **A `PreToolUse` hook that replies `{}` denies `ask_question`**, but lets
  other tools through (verified live, 1.3.4). The hook replies
  `{"decision": "allow"}` for that tool only, and `{}` for everything else.
- On the question hook, unreadable or conflicting tool names produce a
  fixed diagnostic on stderr and `{}` on stdout. This may deny the question.
  In an isolated agy 1.5.30 trial, `force_ask` prompted for permission on
  both a question and a file read. After one-time approval of the question,
  the typed response was queued as a message. The trial could not confirm
  that the question completed, so the hook leaves unidentified tools
  unapproved.
- `PreInvocation` runs on every model call; a turn's first call has
  `invocationNum: 0`. `Stop` carries `terminationReason` (`NO_TOOL_CALL`,
  `ERROR`, `USER_CANCELED`, …).
- `Stop` has `fullyIdle: false` while background commands or subagents run, and
  each wake starts again at `invocationNum: 0` (seen live, 1.6.4). The first such
  `Stop` saves the start and stays quiet, later ones stay quiet too, and the first
  with `true` reports the total. Nothing says what still runs, so a server left
  running keeps every later turn in that conversation quiet. An error still alerts
  and leaves the saved start. Without the field, each turn reports itself.
- A subagent runs `PreInvocation` and `Stop` hooks of its own, with its own
  `conversationId`, the main conversation's `rootConversationId`, and
  `fullyIdle: true` (seen live, 1.6.4). The hook ignores both events and leaves
  the report to the main conversation. A subagent's question still alerts.
- A run left unfinished when agy is killed is reported "in total" by the next turn
  that ends in that conversation, or pruned after 2 days.
- A question's options come before the question in the tool arguments (seen
  live), so the notifier looks for the `question` key, not the first string.

## Grok Build

- Interactive Grok sessions run the hooks in `~/.claude/settings.json` (its
  `[compat.claude] hooks`, on by default; `grok inspect` lists them as
  `user [claude]`). Grok's hook runner sets `GROK_HOOK_EVENT` in the hook's
  process (seen live, grok 2.0.13), so a `claude` run with that variable is
  reported as Grok, in its own group (`agent-grok`) and tag.
- Grok reads only `~/.claude/settings.json`, whatever `CLAUDE_CONFIG_DIR` says.
- The transcript holds `{role, message}` lines with no tool results and no
  timestamps. Grok's permission waits are therefore **sent at once**, not held:
  nothing in the transcript can show the wait was answered. Its hooks guide says
  `permission_prompt` fires only once a permission UI is waiting, so a hold would
  save little.
- From Grok's hook docs: an extra `Stop` with `reason` `channel_closed` or
  `shutdown` at session end (dropped), `backgroundTasks` and `sessionCrons` in
  `Stop`, API errors as `StopFailure`, and the question tool
  `ask_user_question`.
- A `Stop` with active `backgroundTasks` or a one-shot `sessionCrons` entry
  parks the turn's start for the wake that finishes the run, which reports it
  "in total". A recurring entry (`/loop`) parks nothing. A submit does not clear
  a parked start, because the hooks guide says auto-wakes run
  `UserPromptSubmit` too. A long auto-wake can therefore produce the same
  "background work continues" update as a typed prompt. A short prompt
  that ends with nothing left reports the whole run once.
- The Claude file's `SessionStart` hook never runs for Grok. Grok's start
  sources are `new` and `load`, which never match Claude's `startup|resume`
  (Grok hooks guide), and its background service can keep a reopened session's
  work running. A Grok run left parked when its work dies is reported "in
  total" by the next turn that ends, or pruned after 2 days.
- `StopFailure` can arrive after the next prompt started; each timer is keyed
  by session and `promptId`, so a late failure leaves the next prompt's timer
  alone.
- The installer never writes Grok's own hook files (`~/.grok/hooks`). Grok can
  turn the Claude file's hooks off per process (`GROK_CLAUDE_HOOKS_ENABLED=false`)
  but has no such switch for its own, so tools that run Grok headless can keep
  these hooks out of their turns only while they live in the Claude file.

## Cursor

Seen in Cursor CLI 2026.12.23-045d656 on Termux. "Read" marks what comes from its
code and was not seen live.

- Cursor loads `~/.cursor/hooks.json`, the project's `.cursor/hooks.json` and the
  Claude settings files. Its terminal UI runs `beforeSubmitPrompt` and `stop`
  hooks only if one of the two Cursor files has one for that event. Then it runs
  the Claude files' too, whoever wrote them. With only the Claude file,
  `SessionStart` and `PreToolUse` ran, but `UserPromptSubmit` and `Stop` did not.
  It finds the user's Claude file by the home directory, not `CLAUDE_CONFIG_DIR`,
  and runs its hooks even with Claude's `disableAllHooks` set (read).
- Every payload has `cursor_version`, so a `claude` hook that finds it stays
  quiet. `stop` has `workspace_roots` but no `cwd`, and no last message.
- A finished turn is reported without its last message. The last line of
  `transcript_path` has it when `stop` runs, but Cursor joins the answer and the
  reasoning, which its terminal UI hides by default, into one text part with nothing
  to tell them apart; a step may be reasoning alone (read). `afterAgentResponse` gets
  the answer only, but Cursor does not wait for that hook before it runs `stop`
  (read), and both arrived in the same instant.
- `generation_id` names the turn, in `beforeSubmitPrompt` and `stop` alike. A
  prompt queued during a turn has its own from the moment it is sent.
- `beforeSubmitPrompt` runs only for a submitted prompt. `!command`, `/summarize`, a
  plan build, finished background work and a follow-up from another `stop` hook each
  get a new `generation_id` and then a `stop` (read). That `stop` has no start time or
  duration and does not say what ran, so it is reported only if it failed.
- One Ctrl+C sends `stop` twice within about 0.1 s, with `status` `aborted` and
  then `error`. When the second runs, the transcript ends with
  `{"type":"turn_ended","status":"aborted",…}`, even for a first prompt cancelled
  within half a second. The first stop leaves an `.aborted` marker for its
  generation, so any later one stays quiet even if that line is missing. The two hooks
  run side by side, and Cursor waits for neither (read). So an `error` that finds
  neither marker nor `turn_ended` line waits up to a second for the marker. Only a
  cancel whose marker takes longer would be reported as a failure.
- A turn that fails by itself sends one `stop` with `status` `error`, after a
  `turn_ended` line with the error text (read). With the network cut mid-turn,
  Cursor was still reconnecting after 146 s and had sent no `stop`.
- No hook runs for the question dialog, not even `preToolUse` with matcher `*`.
  Claude's `Notification` and `PermissionRequest` are ignored, and Cursor has no
  event of its own for an approval (read).
- `cursor-agent -p` ran neither `beforeSubmitPrompt` nor `stop`, from either file.
- Cursor ignores a hooks file without a positive integer `version` or with an
  event it doesn't know; it knew 21, listed in `install-hooks.py`. `1.0` is an
  integer to it. One invalid entry has the same effect: an event that is not a list,
  a `type` other than `command` or `prompt`, a missing `command`, an empty `prompt`
  or `model`, a `timeout` that is not above 0, a `loop_limit` that is neither a
  positive integer nor `null`, a `failClosed` that is not a boolean, or a `matcher`
  that is not a string or does not compile. The installer warns about all but the
  last. Other fields are ignored, also a `command` in a prompt hook. Cursor removes
  `//…` and `/*…*/` before it parses the file, also inside strings: a URL in a
  command makes it reject the file, and `echo /*x*/` becomes `echo `. `\u002f`
  gets through (its parser and validator, run on their own).
- It logs an empty reply as a failed hook (read). From
  the fifth continuation by other hooks it skips a `stop` hook unless its
  `loop_limit` is `null` (read).
- Cursor's own notifications are terminal escape sequences for six desktop
  terminals. In any other, such as Termux, they do nothing (read).
- Grok reads `~/.cursor/hooks.json` too. Of entries in Cursor's own format it runs
  only `preToolUse` ones for its shell tool, off by default (its hooks guide), so
  it never runs these. If that changes, Grok's turns would be reported twice.

## macOS

On macOS 27.2.1 with Python 3.15.3, the bounded runner submitted a synthetic
AppleScript alert requesting Glass. In a temporary home, setup wired all
four harnesses, a second install left the files unchanged, and the generated
Claude Stop command submitted a synthetic completion. Removal cleared the
entries. With a recording stub on PATH, synthetic Codex permission and
review events both reached the notifier after detaching.

These checks cover submission. Visible banners, sender identity, sound,
Focus and denied permissions still need desktop verification. The automated
tests use stub delivery and simulated events. Live agent prompts, completions,
detached permission waits and Codex `/review` after hook approval remain
unverified on macOS.

## Termux

- `termux-notification --id` is the Android notification tag (Termux:API's
  `NotificationAPI` calls `notify(tag, 0, …)`); the same tag replaces the
  earlier notification, whatever its group.
- A tap runs `dash -c` without the hook's environment, so every path in the
  action is absolute. Termux 0.119 has no intent that selects an existing
  session. Android 17 drops the launch unless Termux may display over other
  apps, yet `am` exits 0 (verified live with the permission off and on).
- The tap starts Termux with `--user <uid / 100000>`, Android's user number
  for the hook's own uid, so a work profile's Termux opens its own app. Only
  user 0 has been tried live; a work profile or secondary user has not.
