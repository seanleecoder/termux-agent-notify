#!/usr/bin/env python3
"""Termux or macOS notification when an agent finishes a turn or needs you.

Hook entry point for Claude Code, Codex, Antigravity, Grok Build and the Cursor CLI:

    agent-notify.py <claude|codex|antigravity|grok|cursor> <event>
    agent-notify.py codex turn-complete <json>

Grok runs Claude's user hooks too (`[compat.claude] hooks`, on by default), so a
`claude` hook started by Grok is Grok's: Grok's hook runner sets GROK_HOOK_EVENT
on every hook it starts, `~/.claude/settings.json` ones included (seen live,
grok 2.0.13). Grok has no hook file of its own (see install-hooks.py).

Cursor has a hook file of its own, and runs Claude's user hooks beside it. Those
stay quiet: Cursor puts cursor_version in every payload, so a `claude` hook that
finds it leaves the turn to the `cursor` one.

    turn-start     a prompt, or Antigravity's first model call of a turn
    turn-end       the turn stopped, or an API error ended it (StopFailure)
    turn-complete  Codex's legacy `notify`, payload as an argument. Used only for
                   /review: Codex runs no Stop hook for that internal thread
                   (hook_runtime.rs, 0.162.1); every other turn has Stop.
    question       the agent asked you something (tool arguments hold the question)
    permission     a tool call waits for approval (Codex)
    notice         the harness's own message says why it waits (Claude)
    session-start  Claude started or resumed a session: a parked start is stale

The hook's JSON arrives on stdin; fields() maps each harness's names once.
install-hooks.py writes the wiring, so the event already says what happened.

A hook must never break the agent: every failure exits 0, and Antigravity, which
requires a JSON object on stdout, always gets one. So does Cursor, which logs an
empty reply as a failed hook. Set AGENT_NOTIFY=0 to silence it,
AGENT_NOTIFY_MIN_SECONDS (default 30) to change how long a turn must run before
its end is worth a notification, AGENT_NOTIFY_REDACT=1 to send what happened
without its text (no message, question, command, error or project), and
AGENT_NOTIFY_ID_PREFIX to change the prefix of the Android notification tags.
AGENT_NOTIFY_BACKEND defaults to auto (osascript on macOS, termux elsewhere).
Claude and Grok StopFailure alerts and Cursor's failed turns skip the duration
check. Runs on every Antigravity model call, so anything only a delivery needs is
imported there.

Claude, Grok and Antigravity park the first start while background work is in
flight, and the final Stop reports the run "in total". Until then Antigravity
stays quiet: it does not say what still runs. In Claude and Grok a later long
turn can still notify if only shells or monitors remain, but not a turn Claude
started itself that launched one of them. Grok also waits for a one-shot schedule.

A permission wait is held for AGENT_NOTIFY_SETTLE_SECONDS (default 20) first:
both harnesses fire it before their own approver (Claude's auto-mode classifier,
Codex's auto_review) has decided, so most waits end without you. It is sent only
if the transcript cannot confirm resolution or the end of the turn. Grok's waits
are sent at once: Grok raises permission_prompt only once a permission UI is
waiting, and its transcript has no tool results to settle on (see
docs/harnesses.md).
"""
import json
import math
import os
from pathlib import Path
import sys
import time
import zlib

NAMES = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity', 'grok': 'Grok', 'cursor': 'Cursor'}
EVENTS = ('turn-start', 'turn-end', 'turn-complete', 'question', 'permission', 'notice', 'session-start')
ENDS = ('turn-end', 'turn-complete')
# Termux:API hands --id to Android as the notification's tag (with int id 0), and
# a tag replaces the notification that had it, whatever its group. Every tag here
# names its tool, so it is never all digits and never meets the numeric ids other
# Termux scripts use. AGENT_NOTIFY_ID_PREFIX changes the prefix.
ID_PREFIX = 'agent-notify-'
NOTIFY_TIMEOUT = 5
SNIPPET = 140
SETTLE_SECONDS = 20
# How long a failed Cursor turn waits for word that it was a cancel.
CANCEL_WAIT = 1
MARKER_TTL = 2 * 86400
# Marks the start of a turn Claude began itself.
WAKE = 'wake'
# Codex response items for tools the API runs itself: no call_id, no output.
SERVER_CALLS = ('web_search_call', 'image_generation_call')
# Bound the transcript bytes examined on each side of a permission event, and at
# the end of a Cursor transcript.
TRANSCRIPT_WINDOW = 1024 * 1024
# A background subagent's permission prompt names neither the subagent nor its
# call (seen live, Claude Code 2.1.346). Bound the session's transcript scan
# by file count and size, not by how long a call may have waited.
SUBAGENT_LIMIT = 16
SUBAGENT_BYTES = 4 * 1024 * 1024
# A Codex command shorter than this is too common to tell its call apart.
NEEDLE_MIN = 8


def fields(tool, data):
    """(session, project, tool name, tool arguments), whatever the harness calls them."""
    if tool == 'antigravity':
        call = data.get('toolCall') if isinstance(data.get('toolCall'), dict) else {}
        paths = data.get('workspacePaths')
        where = paths[0] if isinstance(paths, list) and paths else ''
        session, name, args = data.get('conversationId'), call.get('name'), call.get('args')
    else:
        where = data.get('cwd')
        if tool == 'cursor':  # Its prompt and stop payloads have no cwd.
            roots = data.get('workspace_roots')
            where = roots[0] if isinstance(roots, list) and roots else ''
        # Codex's notify has no session_id: its thread stands in.
        session, name, args = data.get('session_id') or data.get('thread_id'), data.get('tool_name'), data.get('tool_input')
    return str(session or ''), os.path.basename(str(where or '').rstrip('/')), name or '', args


def harness(name):
    """The harness that ran this hook: argv names who wrote it, not who runs it."""
    return 'grok' if name == 'claude' and os.environ.get('GROK_HOOK_EVENT') else name


def run_by_cursor(name, data):
    """Cursor runs Claude's user hooks too, beside its own (seen live, 2026.12.23).
    The payload says so; the environment could be inherited from a Cursor hook."""
    return name == 'claude' and bool(data.get('cursor_version'))


def digest(tool, session):
    return zlib.crc32(f'{tool}:{session}'.encode())


def notification_id(tool, session):
    # One tag per session: "finished" replaces a stale "needs you" from the same turn.
    prefix = os.environ.get('AGENT_NOTIFY_ID_PREFIX', ID_PREFIX)
    return f'{prefix}{tool}-{digest(tool, session):08x}'


def marker(tool, key, kind='start'):
    """<key>.start holds a turn's start time; <key>.stopped says Stop reported the
    turn; <key>.aborted says you cancelled it."""
    if not key:
        return None
    state = os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state'
    return Path(state) / 'agent-notify' / f'{digest(tool, key):08x}.{kind}'


def prune(directory):
    """A turn that never ends (interrupted, killed) leaves its marker behind."""
    cutoff = time.time() - MARKER_TTL
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if entry.name.endswith(('.start', '.stopped', '.session', '.aborted')) and entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
            except FileNotFoundError:
                continue  # Another hook pruned it first.


def put(path, content=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    prune(path.parent)


def read_marker(path, *, consume=True):
    """Read and normally consume a marker; None when there is none."""
    if not path:
        return None
    try:
        content = path.read_text()
    except OSError:
        return None
    if consume:
        path.unlink(missing_ok=True)
    return content


def start_markers(tool, key, data):
    """Active turn and optional paused session, both pruned as .start files."""
    if tool in ('claude', 'antigravity') and key:
        return marker(tool, key), marker(tool, key, 'paused.start')
    if tool != 'grok' or not key:
        return marker(tool, key), None
    # A StopFailure may arrive after another submit. Grok's promptId is
    # session-local. Keep untagged and paused timers in separate files too.
    prompt = data.get('promptId')
    if prompt in (None, ''):
        active = marker(tool, key)
    else:
        active = marker(tool, json.dumps([key, prompt]), 'prompt.start')
    return active, marker(tool, key, 'paused.start')


def waits(active, paused, tasks):
    """Whether a turn Claude started itself ends to wait for more work: it launched a
    task that still runs (or one without an ID to tell). A turn that leaves only older
    tasks may have finished the work beside a server. The parked start keeps the
    listed IDs, one a line, for the next Stop."""
    ids = [text(obj(task).get('id')) for task in (tasks if isinstance(tasks, list) else [None])]
    start, _, known = (read_marker(paused, consume=False) or '').partition('\n')
    paused.write_text('\n'.join([start, *ids]))
    woke = (read_marker(active, consume=False) or '').split()[2:] == [WAKE]
    return woke and not (all(ids) and set(ids) <= set(known.split('\n')))


def woken(tool, data):
    """Whether Claude submitted this prompt itself, to hand over a finished background
    task or a subagent's report (seen live, 2.1.358)."""
    return tool == 'claude' and text(data.get('prompt')).startswith(
        ('<task-notification>', '<agent-message ', '<agent-message>'))


def mark_start(tool, path, data):
    if not path:
        return
    prompt = text(data.get('prompt_id')) if tool == 'claude' else ''
    if woken(tool, data):
        # Mid-turn, it carries the running turn's prompt_id: that start stands. Any
        # other start here is from a turn you interrupted, which runs no Stop.
        held = (read_marker(path, consume=False) or '').split()
        if prompt and held[1:2] == [prompt]:
            return
        prompt = f'{prompt or "-"} {WAKE}'
    # Antigravity has no once-per-prompt event, only once-per-model-call; the
    # turn's first call is numbered 0 (seen live, agy 1.3.4).
    if tool == 'antigravity' and data.get('invocationNum') not in (0, None) and path.exists():
        return
    put(path, f'{time.time()} {prompt}'.rstrip())


def elapsed(path, paused=None, *, keep_active=False, keep_paused=False):
    """(seconds since the run started or None when unknown, whether that start was
    parked across a pause). A parked start wins: a wake's own
    submit wrote the active one, and the run began before it."""
    active = read_marker(path, consume=not keep_active)
    held = read_marker(paused, consume=not keep_paused)
    for start, parked in ((held, True), (active, False)):
        try:
            return max(0.0, time.time() - float(start.split()[0])), parked
        except (AttributeError, IndexError, ValueError):
            continue
    return None, False


def settles(event, data):
    """A permission wait that the harness's own approver may still resolve."""
    return event == 'permission' or (event == 'notice' and data.get('notification_type') == 'permission_prompt')


def env_seconds(name, default):
    """A duration from the environment; the default for one that is malformed,
    negative or not finite (inf cannot be slept, nan compares false)."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return value if math.isfinite(value) and value >= 0 else float(default)


def obj(value):
    return value if isinstance(value, dict) else {}


def call_events(tool, entry, turn):
    """Yield (kind, call ID, message ID): turn boundaries and paired calls. A Codex
    command item can finish while another command in the same code-mode call awaits
    approval. Claude writes each tool_use of one message on its own line, all with
    that message's ID (seen live, 2.1.346); Codex items carry none."""
    tag = entry.get('type')
    payload = obj(entry.get('payload'))
    other = payload.get('turn_id') or entry.get('turn_id')
    if turn and other and turn != other:
        return
    if tool == 'codex':
        kind = text(payload.get('type'))
        if tag == 'event_msg' and kind in ('task_complete', 'turn_aborted'):
            yield 'end', '', ''
        elif tag == 'event_msg' and kind == 'task_started':
            yield 'start', '', ''
        elif tag == 'response_item' and kind in SERVER_CALLS and 'call_id' not in payload:
            return  # Run by the API, never approved, never answered by an output.
        elif tag == 'response_item' and kind.endswith('_call'):
            yield 'open', text(payload.get('call_id')), ''
        elif tag == 'response_item' and kind.endswith('_call_output'):
            yield 'close', text(payload.get('call_id')), ''
    elif tag == 'system' and entry.get('subtype') == 'turn_duration':
        yield 'end', '', ''
    elif tag in ('assistant', 'user'):
        message = obj(entry.get('message'))
        content = message.get('content')
        for part in content if isinstance(content, list) else ():
            if tag == 'assistant' and obj(part).get('type') == 'tool_use':
                yield 'open', text(part.get('id')), text(message.get('id'))
            elif tag == 'user' and obj(part).get('type') == 'tool_result':
                yield 'close', text(part.get('tool_use_id')), ''


def transcript_events(tool, block, turn):
    for line in block.splitlines():
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            yield 'unknown', '', ''
            continue
        if isinstance(entry, dict):
            yield from call_events(tool, entry, turn)
        else:
            yield 'unknown', '', ''


def pending_calls(tool, before, turn, complete):
    """Open call ID -> its message ID, or None when a call cannot be identified. A
    clipped window only becomes reliable after a turn boundary."""
    pending = {}
    for kind, key, message in transcript_events(tool, before, turn):
        if kind in ('start', 'end'):
            pending.clear()
            complete = True
        elif not key:
            complete = False
        elif kind == 'open':
            pending[key] = message
        else:
            pending.pop(key, None)
    return pending if complete else None


def command_text(value):
    """The command as a string, including all parts of an argv list."""
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        value = ' '.join(value)
    return text(value)


def codex_needle(data):
    """The waiting command from a Codex PermissionRequest's tool_input (0.177.3
    sends no call ID), or '' when it is too short to tell one call from another."""
    value = command_text(obj(data.get('tool_input')).get('command'))
    return value if len(value) >= NEEDLE_MIN else ''


def walk(value, *, embedded=False):
    """Depth-first in input order, without using a Python frame per level."""
    stack = [value]
    while stack:
        value = stack.pop()
        yield value
        if isinstance(value, dict):
            stack.extend(reversed(value.values()))
        elif isinstance(value, list):
            stack.extend(reversed(value))
        elif embedded and isinstance(value, str) and value.lstrip().startswith(('{', '[')):
            try:
                stack.append(json.loads(value))
            except ValueError:
                pass  # Ordinary text, not JSON-encoded arguments.


def strings(value):
    """Include both the raw Codex arguments and their decoded strings and argv."""
    for item in walk(value, embedded=True):
        if isinstance(item, str):
            yield item
        elif isinstance(item, list) and (argv := command_text(item)):
            yield argv


def codex_openers(block, turn):
    """(call ID, call fields) for each Codex call this turn opened in block."""
    for line in block.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        payload = obj(obj(entry).get('payload'))
        other = payload.get('turn_id') or obj(entry).get('turn_id')
        key, kind = text(payload.get('call_id')), text(payload.get('type'))
        if obj(entry).get('type') != 'response_item' or not kind.endswith('_call') or not key:
            continue
        if not (turn and other and turn != other):
            yield key, {name: value for name, value in payload.items()
                        if name not in ('type', 'call_id', 'id', 'status', 'turn_id')}


def codex_waiting_call(data, before, after, pending, turn):
    """The one call whose arguments hold the waiting command: among the calls open
    at the wait (known only from a complete history) and those opened since. A call
    that finished before the wait is not it. '' when none or several match."""
    needle = codex_needle(data)
    if not needle or pending is None:
        return ''
    matches = {key for block, open_only in ((before, True), (after, False))
               for key, fields in codex_openers(block, turn)
               if (not open_only or key in pending) and any(needle in found for found in strings(fields))}
    return matches.pop() if len(matches) == 1 else ''


def resolved(tool, path, offset, data):
    """Without a request ID, all calls open at the wait must finish, and no late
    sibling from their message may follow. Missing evidence can cost an extra
    alert, but must not silence an unanswered wait."""
    target = text(data.get('call_id' if tool == 'codex' else 'tool_use_id'))
    turn = data.get('turn_id')
    start = max(0, offset - TRANSCRIPT_WINDOW)
    try:
        with open(path, 'rb') as transcript:
            transcript.seek(offset if target else start)
            before = b'' if target else transcript.read(offset - start)
            after = transcript.read(TRANSCRIPT_WINDOW)
    except OSError:
        return False
    if start and not target:
        # The first partial line could itself look like a boundary.
        before = before.partition(b'\n')[2]
    pending = None
    if not target:
        pending = pending_calls(tool, before, turn, start == 0)
        if tool == 'codex':
            try:
                target = codex_waiting_call(data, before, after, pending, turn)
            except RecursionError:
                return False  # The decoder could not check every possible match.
    if target:
        for kind, key, _ in transcript_events(tool, after, turn):
            if kind == 'end' or (kind == 'close' and key == target):
                return True
        return False
    pending = pending or {}
    batch = {message for message in pending.values() if message}
    settled = False
    tracking_siblings = False
    for kind, key, message in transcript_events(tool, after, turn):
        if kind == 'end':
            return True
        if settled:
            # Later work is no sign of a wait, except an opener of the waiting calls'
            # own message written late: then it must finish too. Codex items carry
            # no message ID, so any later Codex call might be the waiting one.
            if kind == 'open' and (message in batch or tool == 'codex'):
                tracking_siblings = True
                settled, pending = False, {key: message} if key else {}
        elif tracking_siblings and pending and kind == 'open' and key and (message in batch or tool == 'codex'):
            # Siblings can overlap. Never restart tracking once evidence was lost.
            pending[key] = message
        elif kind in ('open', 'unknown', 'start'):
            # An opener may have been flushed late. We cannot identify the wait.
            pending.clear()
        elif kind == 'close' and key in pending:
            del pending[key]
            settled = not pending
    return settled


def wait_transcript(tool, data):
    """The transcript that records the waiting call, or None to alert at once. A
    hook in a Claude subagent names the main session's transcript, whose calls and
    turn ends say nothing about the subagent's wait. Its own sits beside it, in
    <session>/subagents/agent-<agent_id>.jsonl (seen live, Claude Code 2.1.346)."""
    path, agent = data.get('transcript_path'), text(data.get('agent_id'))
    if not agent:
        return path
    if text(data.get('agent_transcript_path')):
        return data['agent_transcript_path']
    safe = agent.isascii() and all(c.isalnum() or c in '_-' for c in agent)
    if tool != 'claude' or not safe or not isinstance(path, str) or not path.endswith('.jsonl'):
        return None
    own = f'agent-{agent}.jsonl'
    return path if Path(path).name == own else str(Path(path).with_suffix('') / 'subagents' / own)


def resolved_while_held(tool, data):
    """Detaches, waits, then says whether the wait was resolved without you; the
    harness goes on to its approver at once. Measured before detaching, so a quick
    approval is not missed. A transcript that cannot be read is no reason to wait."""
    path = wait_transcript(tool, data)
    try:
        offset = os.path.getsize(path)
    except (OSError, TypeError):
        return False
    detach()
    time.sleep(max(0.0, env_seconds('AGENT_NOTIFY_SETTLE_SECONDS', SETTLE_SECONDS)))
    return resolved(tool, path, offset, data) and subagents_idle(tool, data)


def session_boundary(session):
    """Compare filesystem timestamps on both sides. Without a reliable boundary
    all subagent transcripts are candidates, however long the wait."""
    path = marker('claude', session, 'session')
    if not path:
        return None
    try:
        started = path.stat().st_mtime
    except OSError:
        return None
    return started if 0 <= time.time() - started < MARKER_TTL else None


def subagents_idle(tool, data):
    """Whether no subagent of this session may be the one waiting.
    Claude raises a background subagent's permission prompt in the main session
    without agent_id (seen live, 2.1.346), so the main thread's progress cannot
    settle an ID-less wait while a subagent has a call open. Uncertainty sends it."""
    path = data.get('transcript_path')
    if tool != 'claude' or text(data.get('agent_id')) or text(data.get('tool_use_id')):
        return True
    if not isinstance(path, str) or not path.endswith('.jsonl'):
        return True
    cutoff = session_boundary(data.get('session_id'))
    candidates = []
    try:
        with os.scandir(Path(path).with_suffix('') / 'subagents') as entries:
            for entry in entries:
                if not (entry.name.startswith('agent-') and entry.name.endswith('.jsonl')):
                    continue
                try:
                    if cutoff is not None and entry.stat().st_mtime < cutoff:
                        continue
                except FileNotFoundError:
                    continue
                if len(candidates) == SUBAGENT_LIMIT:
                    return False
                candidates.append(entry.path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    for name in candidates:
        try:
            with open(name, 'rb') as transcript:
                block = transcript.read(SUBAGENT_BYTES + 1)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        # Read whole: a subagent transcript has no turn boundary to start from.
        if len(block) > SUBAGENT_BYTES or pending_calls(tool, block, None, True) != {}:
            return False
    return True


def text(value):
    return value.strip() if isinstance(value, str) else ''


def question(value):
    return text(value.get('question')) if isinstance(value, dict) else ''


def find(value, pick):
    """Depth-first, the first non-empty pick(node) in a tool's arguments. Antigravity
    lists a question's options before it (seen live), so pick decides, not order."""
    for item in walk(value):
        found = pick(item)
        if found:
            return found
    return ''


def last_entry(path):
    """The entry on the last line of a JSONL transcript; {} if the file is unreadable,
    the line is not a JSON object or it is longer than TRANSCRIPT_WINDOW."""
    try:
        with open(text(path), 'rb') as transcript:
            start = max(0, transcript.seek(0, os.SEEK_END) - TRANSCRIPT_WINDOW)
            transcript.seek(start)
            block = transcript.read(TRANSCRIPT_WINDOW)
        if start:
            block = block.partition(b'\n')[2]  # The first line is clipped.
        return obj(json.loads(block.rstrip().rpartition(b'\n')[2]))
    except (OSError, ValueError, RecursionError):
        return {}


def appears(path):
    """Whether another hook writes this marker within CANCEL_WAIT."""
    deadline = time.monotonic() + CANCEL_WAIT
    while not path.exists():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def cursor_outcome(data, aborted):
    """Cursor's stop payload in the terms message() knows, and whether the turn
    failed. One Ctrl+C sends two stops, "aborted" and then "error" (seen live,
    2026.12.23), so the first leaves word in the generation's `aborted` marker. It
    stays until pruned: any later stop of that generation is the same cancel.
    Without it (the "error" came first, or no generation) the transcript's last
    line tells a cancel from a failure. Only the last line: an earlier turn's
    cancel must not hide this one's failure. Without that line either, the first
    stop's hook may just be slower than this one: give it a moment. Cursor does
    not wait for the hook of a failed turn."""
    status = data.get('status')
    if status == 'aborted' and aborted:
        put(aborted)
    cancelled = status == 'aborted' or bool(aborted and aborted.exists())
    end = {}
    if status == 'error' and not cancelled:
        end = last_entry(data.get('transcript_path'))
        if end.get('type') == 'turn_ended':
            cancelled = end.get('status') == 'aborted'
        else:
            end = {}
            cancelled = bool(aborted) and appears(aborted)
    if cancelled:
        return {**data, 'terminationReason': 'USER_CANCELED'}, False
    return {**data, 'error': text(end.get('error'))}, status == 'error'


def clip(content):
    content = ' '.join(str(content).split())
    return content if len(content) <= SNIPPET else content[:SNIPPET - 1] + '…'


def duration(seconds):
    minutes = int(seconds // 60)
    if minutes == 0:
        return f'{int(seconds)}s'
    if minutes < 60:
        return f'{minutes}m'
    return f'{minutes // 60}h{minutes % 60:02d}m'


def review_of(data):
    """The review result in a Codex turn's last message, or None for any other answer."""
    try:
        review = json.loads(data.get('last_assistant_message') or '', strict=False)
    except (TypeError, ValueError, RecursionError):
        return None
    ok = isinstance(review, dict) and isinstance(review.get('findings'), list) and 'overall_correctness' in review
    return review if ok else None


def review_summary(review):
    findings = review['findings']
    if not findings:
        return f"No findings: {review['overall_correctness']}"
    first = text(findings[0].get('title')) if isinstance(findings[0], dict) else ''
    return f"{len(findings)} finding{'s' if len(findings) > 1 else ''}: {first}"


def redacted():
    return os.environ.get('AGENT_NOTIFY_REDACT') == '1'


def generic_detail(event, data):
    """What a wait is, without the harness's text, for AGENT_NOTIFY_REDACT=1."""
    if event == 'question':
        return 'Has a question'
    return 'Needs approval' if settles(event, data) else 'Waiting for you'


def detail(event, data, name, args):
    if event == 'notice':
        return data.get('message') or 'Waiting for you'
    if event == 'question':
        return find(args, question) or 'Has a question'
    if not name:
        return 'Needs approval'
    asked = command_text(obj(args).get('command')) or find(args, text)
    return f'Approve {name}: {asked}' if asked else f'Approve {name}'


def message(tool, event, data, project, name, args, seconds, review=None, *,
            stop_failure=False, total=False, continuing=False):
    """(title, content, high priority) for this hook call, or None for no notification."""
    redact = redacted()
    where = f' · {project}' if project and not redact else ''
    if event not in ENDS:
        what = generic_detail(event, data) if redact else detail(event, data, name, args)
        return f'{NAMES[tool]} needs you{where}', clip(what), True
    reason = data.get('terminationReason') or ''
    if reason == 'USER_CANCELED':  # The user is already looking.
        return None
    threshold = env_seconds('AGENT_NOTIFY_MIN_SECONDS', 30)
    # An unknown start is no reason to stay quiet: the turn may have been long.
    if not stop_failure and seconds is not None and seconds < threshold:
        return None
    if stop_failure or reason == 'ERROR' or data.get('error'):
        error = data.get('error')
        if stop_failure:
            # Claude's and Grok's error is only a class (rate_limit, …); the detail
            # rides error_details, or the error text in last_assistant_message.
            # Cursor's is the whole text.
            more = text(data.get('error_details')) or text(data.get('last_assistant_message'))
            error = ': '.join(part for part in (text(error), more) if part)
        return f'{NAMES[tool]} stopped with an error{where}', clip((None if redact else error) or 'See the session.'), True
    # A start parked across a pause times the whole run, waits included.
    took = f'after {duration(seconds)}{" in total" if total else ""}' if seconds is not None else 'Turn finished'
    if continuing:
        took += ' (background work continues)'
    if redact or tool == 'cursor':
        # Cursor's stop has no last message, and its transcript joins the reasoning,
        # which its terminal UI hides, with the answer in one text.
        last = None
    else:
        last = review_summary(review) if review else data.get('last_assistant_message')
    what = 'review finished' if review else 'finished'
    return f'{NAMES[tool]} {what}{where}', clip(f'{took}: {last}' if last else took), False


def tap_action(which):
    """termux-notification's --action, or nothing. A tap runs `dash -c` without
    our environment, so every path is absolute. Termux has no way in to an
    existing session, so it opens on the last one shown; an agent inside tmux
    gets its own pane switched to first. Android ignores the start unless Termux
    may display over other apps, and `am` exits 0 either way."""
    from shlex import join
    am = which('am')
    if not am:
        return []
    # Android numbers users by uid range: a work profile's Termux is not user 0.
    user = str(os.getuid() // 100000)
    commands = [join([am, 'start', '--user', user, '-n', 'com.termux/com.termux.app.TermuxActivity'])]
    socket, pane = os.environ.get('TMUX', '').split(',')[0], os.environ.get('TMUX_PANE')
    if socket and pane and (tmux := which('tmux')):
        commands.insert(0, join([tmux, '-S', socket, 'switch-client', '-t', pane]))
    return ['--action', '{ ' + '; '.join(commands) + '; } >/dev/null 2>&1']


def send_termux(tool, session, title, content, urgent):
    from shutil import which
    termux = which('termux-notification')
    if not termux:
        return False
    return bounded([termux, '--id', str(notification_id(tool, session)), '--group', f'agent-{tool}',
                    '--title', title, '--content', content, '--priority', 'high' if urgent else 'default',
                    *tap_action(which)])


def send_macos(title, content, urgent):
    from shutil import which
    osascript = which('osascript')
    if not osascript or '\x00' in title or '\x00' in content:
        return False
    # Keep hook data out of AppleScript source, including text starting with -e.
    sound = ' sound name "Glass"' if urgent else ''
    script = ('on run argv\n'
              f'display notification (item 2 of argv) with title (item 1 of argv){sound}\n'
              'end run')
    return bounded([osascript, '-e', script, '--', title, content])


def send(tool, session, title, content, urgent):
    backend = os.environ.get('AGENT_NOTIFY_BACKEND', 'auto')
    if backend == 'auto':
        backend = 'osascript' if sys.platform == 'darwin' else 'termux'
    if backend == 'osascript':
        return send_macos(title, content, urgent)
    if backend == 'termux':
        return send_termux(tool, session, title, content, urgent)
    return False


class Cancelled(Exception):
    pass


def bounded(command):
    """True when command exits 0 in time. It runs in its own process group, which is
    killed however this ends: a cancelled or timed-out hook leaves no client behind."""
    # Most hook events only inspect markers. Load process support on delivery.
    import signal
    import subprocess
    previous = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    process, waiting, cancelled = None, False, None

    def cancel(signum, frame):
        """Raise only during the wait: earlier or later, that would skip the kill below."""
        nonlocal waiting, cancelled
        cancelled = cancelled or signal.Signals(signum).name
        if waiting:
            waiting = False
            raise Cancelled(cancelled)

    try:
        for signum, handler in previous.items():
            if handler != signal.SIG_IGN:  # Under nohup, a hangup stays ignored.
                signal.signal(signum, cancel)
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        waiting = True
        if cancelled:  # While the client started.
            raise Cancelled(cancelled)
        return process.wait(timeout=NOTIFY_TIMEOUT) == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        waiting = False
        if process:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # Nothing left; macOS refuses a group of zombies only.
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass  # It cannot die right now. The agent must not wait for it.
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def antigravity_reply(event, data):
    """Antigravity reads PreToolUse stdout as a decision, and an empty one DENIES
    ask_question (seen live, agy 1.3.4) while letting other tools through. Allow
    only that tool: a question has no permission to grant, anything else does."""
    if event != 'question':
        return {}
    name = obj(data.get('toolCall')).get('name')
    aliases = (data.get('tool_name'), data.get('toolName'), obj(data.get('tool')).get('name'))
    if not text(name) or any(alias and alias != name for alias in aliases):
        print('agent-notify: cannot identify Antigravity question tool', file=sys.stderr)
        return {}
    return {'decision': 'allow'} if name == 'ask_question' else {}


def only_shells_or_monitors(tasks):
    """These tasks can run indefinitely. Unknown tasks still pause the run."""
    return (isinstance(tasks, list) and bool(tasks)
            and all(obj(task).get('type') in ('shell', 'monitor') for task in tasks))


def main(argv, data):
    if len(argv) not in (3, 4) or argv[1] not in NAMES or argv[2] not in EVENTS:
        print(f'usage: {argv[0]} <{"|".join(NAMES)}> <{"|".join(EVENTS)}> [json]', file=sys.stderr)
        return
    if run_by_cursor(argv[1], data):
        return  # The `cursor` hook reports this turn.
    tool, event = harness(argv[1]), argv[2]
    session, project, name, args = fields(tool, data)
    # Codex names its turns: its review thread shares the parent's session, not its turn.
    # Cursor's generation is one turn: a prompt queued during it starts another.
    turn = data.get('generation_id' if tool == 'cursor' else 'turn_id')
    key = session if tool == 'grok' else str(turn or '') or session
    stop_failure = (event == 'turn-end' and tool in ('claude', 'grok')
                    and data.get('hook_event_name') == 'StopFailure')
    if tool == 'antigravity' and event in ('turn-start', 'turn-end') \
            and text(data.get('rootConversationId')) not in ('', session):
        return  # A subagent's own loop (seen live, agy 1.6.4): the root conversation reports.
    active, paused = start_markers(tool, key, data)
    if event == 'session-start':
        # A Claude startup or resume is a new process: the last one's background
        # work was stopped, or moved on under a forked session ID (seen live,
        # 2.1.346), so nothing will finish the parked run. Compaction keeps that
        # work running; a subagent's start is not the session's. Grok reopens a
        # session its background service may still be running, so it keeps its park.
        if tool == 'claude' and key and data.get('source') in ('startup', 'resume') and not text(data.get('agent_id')):
            for path in (active, paused):
                path.unlink(missing_ok=True)
            if session:
                put(marker(tool, session, 'session'))  # Only its mtime matters.
        return
    if event == 'turn-start':
        # Grok's auto-wakes run UserPromptSubmit too (hooks guide), and nothing in it
        # tells them from a typed prompt: a parked start stays until a Stop reports it.
        mark_start(tool, active, data)
        return
    enabled = os.environ.get('AGENT_NOTIFY', '1') != '0'
    if tool == 'cursor' and event == 'turn-end' and (enabled or data.get('status') == 'aborted'):
        # Silenced, only a cancel leaves word: nothing else needs the transcript or a
        # wait. Never keyed by the session: that would silence its next failure too.
        data, stop_failure = cursor_outcome(data, marker(tool, str(turn or ''), 'aborted'))
    # Antigravity says only that something still runs, not what (seen live, agy 1.6.4).
    busy = tool == 'antigravity' and data.get('fullyIdle') is False
    failed = stop_failure or (busy and (data.get('terminationReason') == 'ERROR' or bool(data.get('error'))))
    if event == 'turn-end' and busy and failed and paused and not paused.exists():
        try:
            active.replace(paused)  # The end of the run is still to come.
        except FileNotFoundError:
            pass
    crons = []  # Grok's recurring schedules still listed at this turn's end.
    continuing = False
    if event == 'turn-end' and not failed:
        if tool == 'grok' and data.get('reason') not in (None, '', 'end_turn'):
            return  # Extra Stop at session close (channel_closed, shutdown).
        listed = data.get('sessionCrons') if tool == 'grok' else None
        crons = listed if isinstance(listed, list) else []
        # A one-shot schedule will wake the session to finish the run; a recurring
        # one (/loop) may never clear, so it pauses nothing. An entry that does not
        # say it recurs counts as one-shot.
        one_shot = any(obj(cron).get('recurring') is not True for cron in crons)
        groups = [data[k] for k in ('background_tasks', 'backgroundTasks') if data.get(k)]
        if groups or one_shot or busy:
            if not paused:
                return
            if not paused.exists():
                try:
                    active.replace(paused)
                    if tool == 'claude':
                        waits(active, paused, groups[0])
                except FileNotFoundError:
                    pass  # A wake may have no start of its own.
                return
            waiting = tool == 'claude' and waits(active, paused, groups[0])
            if one_shot or busy or waiting or not all(only_shells_or_monitors(group) for group in groups):
                active.unlink(missing_ok=True)
                return
            # A watcher must not silence every later prompt. Time this turn
            # separately, leaving the parked start for the final total.
            continuing = True
    review = review_of(data) if tool == 'codex' and event in ENDS else None
    stopped = None  # This Stop's word to the notify that follows it.
    if event == 'turn-complete':
        # Codex's notify follows Stop for every turn: only a review, which gets no
        # Stop, is ours -- unless Stop already reported a review-shaped answer.
        if not review or read_marker(marker(tool, key, 'stopped')) is not None:
            return
    elif review:
        # A normal turn whose answer looks like a review (`codex exec --output-schema`):
        # leave word for the notify that follows, so the turn is reported once.
        # Written before delivery, so a notify that starts meanwhile stays quiet.
        stopped = marker(tool, key, 'stopped')
        if stopped:
            put(stopped)
    # StopFailure doesn't list pending work. Like a mid-run update, it must
    # leave any parked start for the wake that finally finishes the run. So must an
    # Antigravity error while work still runs, though it is timed from that start.
    seconds, total = None, False
    if event in ENDS:
        seconds, total = elapsed(active, None if stop_failure or continuing else paused,
                                 keep_active=stopped is not None, keep_paused=busy)
        if seconds is None and (crons or continuing or (tool == 'cursor' and not stop_failure)):
            # A /loop tick or background wake may have no start of its own. Nor do
            # the turns Cursor starts without a prompt (`!command`, /summarize, a plan
            # build, a stop hook's follow-up), and nothing says how long they ran.
            return
    note = None
    if enabled:
        if tool != 'grok' and settles(event, data) and resolved_while_held(tool, data):
            return
        note = message(tool, event, data, project, name, args, seconds,
                       review if event == 'turn-complete' else None,
                       stop_failure=stop_failure, total=total, continuing=continuing)
    handled = False
    try:
        handled = note is None or send(tool, session, *note)
    finally:
        if stopped:
            # Delivered or intentionally quiet: suppress the following notify.
            # Failed or cancelled: let notify retry with the original start.
            (active if handled else stopped).unlink(missing_ok=True)
    if not handled:
        print('agent-notify: no notification was delivered', file=sys.stderr)


def detach():
    """Codex starts notify and forgets it; a one-shot `codex review` exits about
    0.4 s later and its child dies with it (seen live: never got to send). Carry
    on in a child of a session of our own, which outlives it. A permission wait
    does the same, so the harness goes on to its approver at once. AGENT_NOTIFY_DETACH=0
    keeps it in the foreground, for tests that must wait for the outcome."""
    if os.environ.get('AGENT_NOTIFY_DETACH', '1') == '0':
        return
    if os.fork():
        os._exit(0)
    os.setsid()
    quiet = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(quiet, fd)


def read_input(argv):
    """Hooks pipe their JSON to stdin; Codex's notify passes it as the last argument,
    spelling its keys with hyphens (turn-id). Those are renamed to the hooks' spelling."""
    try:
        data = json.loads(argv[3] if len(argv) == 4 else sys.stdin.read() or '{}', strict=False)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key.replace('-', '_'): value for key, value in data.items()} if len(argv) == 4 else data


if __name__ == '__main__':
    payload = {}
    try:
        if sys.argv[1:3] == ['codex', 'turn-complete']:
            if 'overall_correctness' not in ''.join(sys.argv[3:]):
                sys.exit(0)  # Not a review, as on almost every turn: not even a fork.
            detach()
        payload = read_input(sys.argv)
        main(sys.argv, payload)
    except Exception as error:  # A notifier bug must not fail the agent's turn.
        print(f'agent-notify: {type(error).__name__}: {error}', file=sys.stderr)
    if len(sys.argv) > 1 and sys.argv[1] == 'antigravity':
        event = sys.argv[2] if len(sys.argv) > 2 else ''
        print(json.dumps(antigravity_reply(event, payload)))
    elif len(sys.argv) > 1 and (sys.argv[1] == 'cursor' or run_by_cursor(sys.argv[1], payload)):
        print('{}')  # Asks for nothing: the prompt goes on, a stop stays a stop.
    sys.exit(0)
