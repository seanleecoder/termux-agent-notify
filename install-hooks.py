#!/usr/bin/env python3
"""Wire agent-notify.py into each installed harness's user-level hooks.

    install-hooks.py [--remove]

Claude Code: ~/.claude/settings.json   Codex: ~/.codex/hooks.json
Antigravity: ~/.gemini/config/hooks.json   Cursor: ~/.cursor/hooks.json
Codex /review: top-level `notify` in ~/.codex/config.toml, since Codex runs no
Stop hook for a review thread. Set only where there is none: edited as text so
comments survive, and refused unless re-parsing shows exactly that change.

Grok Build runs the Claude file's hooks too (`[compat.claude] hooks`, on by
default), and agent-notify.py tells its runs apart, so the Claude file is Grok's
wiring even when Claude is absent. Grok reads only ~/.claude/settings.json, so
when Claude's CLAUDE_CONFIG_DIR points elsewhere both files are wired, the second
as `grok`. It matches ask_user_question there. Grok gets no hook file of its
own: Grok has no switch that disables its own hook files per process, whereas
it can turn the Claude file's hooks off (GROK_CLAUDE_HOOKS_ENABLED=false), so
tools that run Grok headless can keep notifications out of their turns.

Cursor runs the Claude file's hooks beside its own, but its terminal UI skips them
at a turn's start and end unless ~/.cursor/hooks.json or the project's has hooks
for those events too (2026.12.23). So it gets entries of its own, and
agent-notify.py silences the Claude ones there. Anyone else's Claude hooks for
those events start running in Cursor with them, so the installer names them.

User-level on purpose: a notification is about you, not a project, and none of
these files is in a repo. An entry is ours when its command runs a script named
agent-notify.py with a known tool and event, wherever that script lives, so a
re-run replaces it (also after the checkout moved) and every hook someone else
added is left alone. A file that is not a JSON object is refused, never
overwritten; a changed one is backed up first to
$XDG_STATE_HOME/agent-notify/backups/ (~/.local/state/agent-notify/backups/).
"""
import copy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'lib'))
import config_edit  # noqa: E402  (lib/, located through HERE above)

SCRIPT = HERE / 'agent-notify.py'
SCRIPT_NAME = 'agent-notify.py'
# agent-notify.py's NAMES and EVENTS; a test keeps them equal.
TOOLS = ('claude', 'codex', 'antigravity', 'grok', 'cursor')
EVENTS = ('turn-start', 'turn-end', 'turn-complete', 'question', 'permission', 'notice', 'session-start')
ANTIGRAVITY_NAME = 'agent-notify'
# The events Cursor CLI 2026.12.23-045d656 accepts (its hook validator). One it does
# not know makes it ignore the whole file.
CURSOR_EVENTS = frozenset((
    'beforeShellExecution', 'beforeMCPExecution', 'afterShellExecution', 'afterMCPExecution', 'beforeReadFile',
    'afterFileEdit', 'beforeTabFileRead', 'afterTabFileEdit', 'stop', 'beforeSubmitPrompt', 'afterAgentResponse',
    'afterAgentThought', 'sessionStart', 'sessionEnd', 'preCompact', 'subagentStart', 'subagentStop', 'preToolUse',
    'postToolUse', 'postToolUseFailure', 'workspaceOpen'))
CODEX_NOTIFY = ['python3', '-I', str(SCRIPT), 'codex', 'turn-complete']


def backups():
    state = os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state'
    return Path(state) / 'agent-notify' / 'backups'


def ours_argv(argv):
    """True for `python3 [-I|-B…] …/agent-notify.py <tool> <event>`: what this installer
    writes, from any checkout, including older ones under another directory."""
    if not isinstance(argv, list) or len(argv) < 4 or not all(isinstance(arg, str) for arg in argv):
        return False
    *head, script, tool, event = argv
    return (bool(head) and os.path.basename(head[0]) == 'python3'
            and all(re.fullmatch(r'-[IB]+', flag) for flag in head[1:])
            and os.path.basename(script) == SCRIPT_NAME and tool in TOOLS and event in EVENTS)


def ours_command(command):
    try:
        return ours_argv(shlex.split(command)) if isinstance(command, str) else False
    except ValueError:  # Unbalanced quotes: not a command this installer wrote.
        return False


def handler(tool, event):
    return {'type': 'command', 'command': f'python3 -I {shlex.quote(str(SCRIPT))} {tool} {event}', 'timeout': 10}


def group(tool, event, matcher=None):
    entry = {'hooks': [handler(tool, event)]}
    return {'matcher': matcher, **entry} if matcher else entry


# Event -> (our event, matcher). Claude's idle_prompt is left out on purpose: it
# fires a minute after every finished turn, which "finished" already covered.
# agent-notify.py's settles() tells permission_prompt from the rest by payload.
# StopFailure runs instead of Stop when an API error ends the turn, in Claude
# (hooks reference) and in Grok alike. SessionStart drops a run's parked start
# when Claude starts or resumes a session; Grok's own start sources (new, load)
# never match Claude's names (Grok hooks guide), so Grok never runs it.
CLAUDE = {'SessionStart': ('session-start', 'startup|resume'),
          'UserPromptSubmit': ('turn-start', None),
          'Stop': ('turn-end', None),
          'StopFailure': ('turn-end', None),
          'Notification': ('notice', 'permission_prompt|elicitation_dialog'),
          'PreToolUse': ('question', 'AskUserQuestion|ask_user_question')}
CODEX = {'UserPromptSubmit': ('turn-start', None),
         'Stop': ('turn-end', None),
         'PermissionRequest': ('permission', None),
         'PreToolUse': ('question', 'request_user_input')}


def ours(entry):
    return ours_command(entry.get('command')) if isinstance(entry, dict) else False


def without_ours(entries, *, flat=False):
    """Keep foreign handlers and groups, including previously empty groups."""
    kept = []
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get('hooks'), list):
            rest = [h for h in entry['hooks'] if not ours(h)]
            if rest or not entry['hooks']:
                kept.append({**entry, 'hooks': rest})
        elif not (flat and ours(entry)):
            kept.append(entry)
    return kept


def merge_events(config, key, additions, remove, *, flat_events=()):
    """Clean owned commands even on old events, then add only current wiring."""
    hooks = config.get(key, {})
    if not isinstance(hooks, dict):
        raise ValueError(f'"{key}" is not an object')
    had_events = bool(hooks)
    for event, entries in list(hooks.items()):
        if event in additions:
            if not isinstance(entries, list):
                raise ValueError(f'"{key}.{event}" is not a list')
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f'invalid handler in "{key}.{event}"')
                if event in flat_events:
                    if 'hooks' in entry:
                        raise ValueError(f'unexpected matcher group in "{key}.{event}"')
                elif not isinstance(entry.get('hooks'), list):
                    raise ValueError(f'invalid matcher group in "{key}.{event}"')
        if not isinstance(entries, list) or not entries:
            continue
        rest = without_ours(entries, flat=event in flat_events)
        if rest:
            hooks[event] = rest
        else:
            del hooks[event]
    if not remove:
        for event, entry in additions.items():
            hooks.setdefault(event, []).append(entry)
        config[key] = hooks
    elif had_events and not hooks:
        del config[key]
    return config


def merge_grouped(config, tool, events, remove):
    additions = {name: group(tool, event, matcher) for name, (event, matcher) in events.items()}
    return merge_events(config, 'hooks', additions, remove)


def merge_antigravity(config, remove):
    # Flat lists for loop events, matcher groups for tool events.
    additions = {'PreInvocation': handler('antigravity', 'turn-start'),
                 'Stop': handler('antigravity', 'turn-end'),
                 'PreToolUse': group('antigravity', 'question', 'ask_question')}
    return merge_events(config, ANTIGRAVITY_NAME, additions, remove,
                        flat_events=('SessionStart', 'PreInvocation', 'PostInvocation', 'Stop'))


def positive_integer(value):
    """JavaScript's reading of a JSON number: 1.0 and 1e2 are integers, true is no
    number, and what a double cannot hold is infinite."""
    try:
        return type(value) in (int, float) and value > 0 and float(value).is_integer()
    except OverflowError:
        return False


def merge_cursor(config, remove):
    """Cursor ignores the whole file unless "version" is a positive integer and
    "hooks" an object, so both outlive our entries. Adding a version to a file that
    has none would switch on hooks that never ran: refuse it instead.

    Its entries are flat, on every event: other fields of an entry, "hooks" included,
    mean nothing to Cursor and stay. So does a prompt hook with a leftover "command"."""
    if not remove:
        version = config.setdefault('version', 1) if not config else config.get('version')
        if not positive_integer(version):
            raise ValueError('"version" is not a positive integer, so Cursor ignores this file')
    # Without "loop_limit": null Cursor skips a stop hook once other hooks have
    # continued the turn five times, and a failure or cancel then would go unseen.
    additions = {'beforeSubmitPrompt': handler('cursor', 'turn-start'),
                 'stop': {**handler('cursor', 'turn-end'), 'loop_limit': None}}
    hooks = config.get('hooks', {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not an object')
    for event, entries in list(hooks.items()):
        if event in additions:
            if not isinstance(entries, list):
                raise ValueError(f'"hooks.{event}" is not a list')
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError(f'invalid handler in "hooks.{event}"')
                if 'hooks' in entry and not {'command', 'prompt'} & entry.keys():
                    raise ValueError(f'unexpected matcher group in "hooks.{event}"')
        if isinstance(entries, list) and entries:
            hooks[event] = [e for e in entries if not (ours(e) and e.get('type', 'command') == 'command')]
            if not hooks[event]:
                del hooks[event]
    if not remove:
        for event, entry in additions.items():
            hooks.setdefault(event, []).append(entry)
        config['hooks'] = hooks
    return config


def cursor_problems(hooks):
    """What Cursor CLI 2026.12.23-045d656's validator rejects for certain, as "event[0].field".
    One such value makes it ignore the whole file. Whether a matcher compiles is left
    to Cursor: a JavaScript regular expression is not a Python one."""
    def filled(value):
        return isinstance(value, str) and bool(value.strip())
    checks = {'timeout': lambda v: type(v) in (int, float) and v > 0,
              'loop_limit': lambda v: v is None or positive_integer(v),
              'failClosed': lambda v: isinstance(v, bool),
              'matcher': lambda v: isinstance(v, str)}
    for event, entries in hooks.items():
        if event not in CURSOR_EVENTS:
            continue  # Reported by its name.
        if not isinstance(entries, list):
            yield event
            continue
        for index, entry in enumerate(entries):
            where = f'{event}[{index}]'
            if not isinstance(entry, dict):
                yield where
                continue
            kind = entry.get('type', 'command')
            if kind == 'prompt':
                if not filled(entry.get('prompt')):
                    yield f'{where}.prompt'
                if 'model' in entry and not filled(entry['model']):
                    yield f'{where}.model'
            elif kind != 'command':
                yield f'{where}.type'
            elif not isinstance(entry.get('command'), str):
                yield f'{where}.command'
            yield from (f'{where}.{field}' for field, valid in checks.items()
                        if field in entry and not valid(entry[field]))


def json_indent(text):
    """The file's own indentation, from its first indented member: a tab or spaces."""
    match = re.search(r'^(\t| +)(?=")', text, re.MULTILINE)
    return match.group(1) if match else 2


def json_edit(merge, encode=lambda new: new):
    """A text edit from a dict merge. No file and nothing to add stays no file. A
    rewrite keeps the file's indentation and writes its text as it is, not as
    \\u escapes, except where it cannot be UTF-8 (an escaped lone surrogate) or
    where encode() escapes more."""
    def edit(text, remove):
        original = config_edit.json_object(text)
        config = merge(copy.deepcopy(original), remove)
        if config == original:
            return text, None
        indent = json_indent(text)
        try:
            new = json.dumps(config, indent=indent, ensure_ascii=False, allow_nan=False)
            new.encode('utf-8')
        except UnicodeEncodeError:
            new = json.dumps(config, indent=indent, allow_nan=False)
        new = encode(new)
        if config_edit.json_object(new) != config:
            raise ValueError('edit would change more than our hooks; edit it by hand')
        return new + '\n', None
    return edit


def cursor_strip(text):
    """The text as Cursor parses it: it cuts out comments first, also inside strings
    (parseJSONC, 2026.12.23)."""
    return re.sub(r'/\*.*?\*/', '', re.sub(r'//[^\n\r\u2028\u2029]*', '', text), flags=re.DOTALL)


def cursor_escape(new):
    """Hide what Cursor would take for a comment: "https:\\u002f/…" is the same JSON."""
    return re.sub(r'/(?=[/*])', r'\\u002f', new)


def claude_hooks_in_cursor(home):
    """The events with someone else's hooks in the Claude file that Cursor runs only
    beside an entry in its own file, which merge_cursor() adds. Cursor reads this
    file whatever CLAUDE_CONFIG_DIR says."""
    try:
        config = config_edit.json_object(config_edit.read(home / '.claude/settings.json') or '')
    except (OSError, ValueError):
        return []  # No reason to leave Cursor unwired.
    hooks = config.get('hooks')
    found = []
    for event in ('UserPromptSubmit', 'Stop'):
        entries = hooks.get(event) if isinstance(hooks, dict) else None
        if isinstance(entries, list) and any(isinstance(e, dict) and e.get('hooks') for e in without_ours(entries)):
            found.append(event)
    return found


def cursor_edit(text, remove):
    """(new text, note). A file that Cursor rejects or misreads because a string holds
    // or /*…*/ is refused: escaping it would switch on hooks that never ran."""
    new, _ = json_edit(merge_cursor, cursor_escape)(text, remove)
    if new != text or not remove:  # A rewrite, or a claim that the file works.
        try:
            same = config_edit.json_object(cursor_strip(text)) == config_edit.json_object(text)
        except ValueError:
            same = False
        if not same:
            raise ValueError('Cursor takes a "//" or "/*…*/" in a string here for a comment; '
                             'check that hook, then write its slashes as \\u002f')
    if remove:
        return new, None
    hooks = config_edit.json_object(new)['hooks']
    faults = [f'{verb} {", ".join(names)}' for verb, names in (
        ('does not know', [repr(event) for event in hooks if event not in CURSOR_EVENTS]),
        ('rejects', list(cursor_problems(hooks)))) if names]
    if not faults:
        return new, None
    return new, ('has the notification hooks, but Cursor may ignore the whole file: Cursor 2026.12.23 '
                 + ' and '.join(faults))


def codex_notify(text, remove):
    """(new text, note): our top-level notify line set or removed. Another notify is left alone."""
    tomllib = config_edit.toml()
    expected = tomllib.loads(text)  # TOMLDecodeError is a ValueError, reported by the caller.
    current = expected.pop('notify', None)
    if not remove and current == CODEX_NOTIFY:
        return text, None  # Preserve position, comments and multiline formatting.
    if current is not None and not ours_argv(current):
        return text, 'has its own notify command; left alone, so /review will not notify'
    lines, newline = config_edit.toml_lines(text)
    top = next(config_edit.toml_table_headers(lines), len(lines))
    head = lines[:top]
    tail = lines[top:]
    if current is not None:
        starts = list(config_edit.toml_statement_lines(head, lambda line: re.match(r'[ \t]*notify[ \t]*=', line)))
        if len(starts) != 1:
            raise ValueError('edit would change more than notify; edit it by hand')
        start = starts[0]
        end = config_edit.toml_assignment_end(head, start, {'notify': current})
        del head[start:end]
    if not remove:
        if not tail and head and not head[-1].endswith('\n'):
            head[-1] += newline
        # TOML accepts Unicode scalars, but rejects JSON surrogate pairs and literal DEL.
        argv = json.dumps(CODEX_NOTIFY, ensure_ascii=False).replace('\x7f', r'\u007f')
        argv.encode('utf-8')  # Reject lone surrogates before writing.
        head.append('notify = ' + argv + newline)
        expected['notify'] = CODEX_NOTIFY
    new = ''.join(head + tail)
    if tomllib.loads(new) != expected:
        raise ValueError('edit would change more than notify; edit it by hand')
    return new, None


def targets(home, remove=False):
    default = home / '.claude'  # Grok scans only this one; CLAUDE_CONFIG_DIR is Claude's.
    claude = Path(os.environ.get('CLAUDE_CONFIG_DIR') or default)
    codex = Path(os.environ.get('CODEX_HOME') or home / '.codex')
    gemini = home / '.gemini/config'
    cursor = home / '.cursor'
    has_claude = claude.is_dir() or shutil.which('claude')
    has_grok = (home / '.grok').is_dir() or shutil.which('grok')
    has_codex = codex.is_dir() or shutil.which('codex')
    if not has_claude:
        claude = default
    edit = json_edit(lambda c, r: merge_grouped(c, 'claude', CLAUDE, r))
    settings = claude / 'settings.json'
    shared = default / 'settings.json'
    visit_shared = has_grok or (remove and shared.is_file())
    grok = [('grok', shared, True, edit)] if visit_shared and settings.resolve() != shared.resolve() else []
    return [('claude', settings, has_claude or visit_shared, edit), *grok,
            ('codex', codex / 'hooks.json', has_codex, json_edit(lambda c, r: merge_grouped(c, 'codex', CODEX, r))),
            ('codex-review', codex / 'config.toml', has_codex, codex_notify),
            ('antigravity', gemini / 'hooks.json', gemini.is_dir() or shutil.which('agy'), json_edit(merge_antigravity)),
            # Cursor finds this file by the home directory alone, whatever CURSOR_CONFIG_DIR says.
            ('cursor', cursor / 'hooks.json', cursor.is_dir() or shutil.which('cursor-agent'), cursor_edit)]


def main(argv):
    remove = argv[1:] == ['--remove']
    if argv[1:] not in ([], ['--remove']):
        print(f'usage: {argv[0]} [--remove]', file=sys.stderr)
        return 2
    if not SCRIPT.is_file():
        print(f'install-hooks: {SCRIPT} is missing', file=sys.stderr)
        return 1
    failed = False
    for name, path, present, edit in targets(Path.home(), remove):
        if not present:
            print(f'  notify: {name} skipped (not installed)')
            continue
        try:
            old = config_edit.read(path)
            new, note = edit(old or '', remove)
            changed = config_edit.write(path, old, new, backups(), f'notify-{name}')
        except (OSError, ValueError) as error:
            failure = 'NOT removed from' if remove else 'NOT wired into'
            print(f'  notify: {name} {failure} {path}: {error}; file left untouched', file=sys.stderr)
            failed = True
            continue
        if note:
            print(f'  notify: {name} {path} {note}')
        else:
            verb = 'removed from' if remove else 'wired into'
            print(f'  notify: {name} {verb} {path}' + ('' if changed else ' (unchanged)'))
        if name == 'cursor' and not remove and (events := claude_hooks_in_cursor(Path.home())):
            print(f'  notify: these entries make cursor run your other {" and ".join(events)} hooks in '
                  '~/.claude/settings.json too')
        if name == 'codex' and changed and not remove:
            print('  notify: codex runs new hooks only after you approve them: open codex and accept the review')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
