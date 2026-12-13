# How each harness's hooks behave

What agent-notify relies on in each tool, and what was seen live. The versions
are the ones observed; later releases may differ. Reports of drift are welcome
(see CONTRIBUTING.md).

## Claude Code

- Hooks: `UserPromptSubmit`, `Stop`, `StopFailure`, `Notification`
  (`permission_prompt|elicitation_dialog`) and `PreToolUse`
  (`AskUserQuestion|ask_user_question`) in the user-level settings file.
- `StopFailure` runs instead of `Stop` when an API error ends the turn. Its
  `error` is only a class (`rate_limit`, …); the detail is in `error_details` or
  `last_assistant_message`. The hook needs a Claude Code that knows the event
  (2.1.346 does).
- A `Stop` with `background_tasks` in flight is a pause, not an end (payload
  verified live, 2.1.302). `/simplify`'s reviewers are such tasks.
- `permission_prompt` fires before auto mode's classifier has decided, so it
  also fires for calls that needed nobody. The notifier holds it 20 seconds and
  drops it when the transcript gains a tool result or a `turn_duration` line.
  Hook runs and settings are logged too, so file growth alone means nothing.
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
  fires for calls nobody is asked about. The notifier holds it and checks the
  rollout for `*_call_output`, `item_completed` of a command or file change,
  `task_complete` or `turn_aborted`.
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
  `notify` stays quiet.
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
- `PreInvocation` runs on every model call; a turn's first call has
  `invocationNum: 0`. `Stop` carries `terminationReason` (`NO_TOOL_CALL`,
  `ERROR`, `USER_CANCELED`, …).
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
  `UserPromptSubmit` too. The cost: a short prompt typed while a run is parked
  reports the whole run once.
- `StopFailure` can arrive after the next prompt started; each timer is keyed
  by session and `promptId`, so a late failure leaves the next prompt's timer
  alone.
- The installer never writes Grok's own hook files (`~/.grok/hooks`). Grok can
  turn the Claude file's hooks off per process (`GROK_CLAUDE_HOOKS_ENABLED=false`)
  but has no such switch for its own, so tools that run Grok headless can keep
  these hooks out of their turns only while they live in the Claude file.

## Termux

- `termux-notification --id` is the Android notification tag (Termux:API's
  `NotificationAPI` calls `notify(tag, 0, …)`); the same tag replaces the
  earlier notification, whatever its group.
- A tap runs `dash -c` without the hook's environment, so every path in the
  action is absolute. Termux 0.119 has no intent that selects an existing
  session. Android 17 drops the launch unless Termux may display over other
  apps, yet `am` exits 0 (verified live with the permission off and on).
