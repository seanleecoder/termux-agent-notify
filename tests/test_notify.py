"""Agent notifications: the hook script and the installer that wires it.

Every "stays quiet" case has a sibling that must notify, so a notifier that never
sends anything cannot pass.
"""
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest import mock
import zlib

ROOT = Path(__file__).resolve().parents[1]
NOTIFY = ROOT / 'agent-notify.py'
INSTALL = ROOT / 'install-hooks.py'
RECORDER = "import json, os, sys\nwith open(os.environ['NOTIFY_LOG'], 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"


def review_json(findings=(), correctness='patch is correct'):
    """A Codex review's last message, as 0.162.1 sent it (captured live)."""
    return json.dumps({'findings': list(findings), 'overall_correctness': correctness,
                       'overall_explanation': 'x', 'overall_confidence_score': 0.8}, indent=2)


def notify_argv(payload):
    """Codex's legacy notify: the JSON payload is the last argument."""
    return [sys.executable, '-I', str(NOTIFY), 'codex', 'turn-complete', json.dumps(payload)]


def alive(pid):
    """A zombie counts as gone: it has stopped, only nobody has reaped it yet."""
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


class Home(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        self.log = self.home / 'notifications.jsonl'
        # Only the stub bin: a real termux-notification or claude must never be reached.
        self.env = {'HOME': str(self.home), 'PATH': str(self.bin), 'NOTIFY_LOG': str(self.log),
                    'AGENT_NOTIFY_BACKEND': 'termux'}

    def stub(self, name, code=RECORDER):
        path = self.bin / name
        path.write_text(f'#!{sys.executable}\n' + code)
        path.chmod(0o755)

    def sent(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


class HookHome(Home):
    def setUp(self):
        super().setUp()
        self.stub('termux-notification')

    def hook(self, tool, event, payload, **env):
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run([sys.executable, '-I', str(NOTIFY), tool, event], input=stdin,
                              env={**self.env, **env}, capture_output=True, text=True, timeout=20)

    def codex_notify(self, payload, **env):
        """Codex's legacy notify: JSON as the last argument, stdin closed."""
        return subprocess.run(notify_argv(payload), stdin=subprocess.DEVNULL, env={**self.env, 'AGENT_NOTIFY_DETACH': '0', **env},
                              capture_output=True, text=True, timeout=20)

    def option(self, argv, name):
        return argv[argv.index(name) + 1]


class Notifier(HookHome):
    def age_marker(self, seconds):
        markers = list((self.home / '.local/state/agent-notify').glob('*.start'))
        self.assertEqual(len(markers), 1)
        markers[0].write_text(str(time.time() - seconds))

    def test_auto_backend_and_literal_arguments(self):
        self.stub('osascript')
        send = runpy.run_path(str(NOTIFY))['send']
        title, body = '-e', '啟動 "\\$(id)"\nend run'
        with mock.patch.dict(os.environ, {'PATH': str(self.bin)}, clear=True), \
                mock.patch.dict(send.__globals__, bounded=mock.Mock(return_value=True)):
            bounded = send.__globals__['bounded']
            with mock.patch.object(sys, 'platform', 'darwin'):
                self.assertTrue(send('claude', 's', title, body, True))
                [command] = bounded.call_args.args
                self.assertEqual(command[:2], [str(self.bin / 'osascript'), '-e'])
                self.assertEqual(command[3:], ['--', title, body])
                self.assertNotIn(body, command[2])
                self.assertIn('display notification (item 2 of argv) with title (item 1 of argv)', command[2])
            with mock.patch.object(sys, 'platform', 'linux'):
                os.environ['AGENT_NOTIFY_BACKEND'] = 'auto'
                self.assertTrue(send('claude', 's', title, body, False))
                self.assertEqual(bounded.call_args.args[0][0], str(self.bin / 'termux-notification'))

    def test_mac_alerts_redaction_and_quiet_turn(self):
        self.env['AGENT_NOTIFY_BACKEND'] = 'osascript'
        self.stub('osascript')
        data = {'session_id': 's', 'cwd': '/p/private', 'message': '-e "世界"\n$(id)'}
        self.hook('claude', 'notice', data, AGENT_NOTIFY='0')
        self.hook('claude', 'turn-start', data)
        self.hook('claude', 'turn-end', data)
        self.assertEqual(self.sent(), [])
        self.hook('claude', 'notice', data)
        self.hook('claude', 'notice', data, GROK_HOOK_EVENT='notification', AGENT_NOTIFY_REDACT='1')
        reply = self.hook('antigravity', 'question', {'conversationId': 'c', 'toolCall': {'name': 'ask_question'}})
        self.assertEqual(json.loads(reply.stdout), {'decision': 'allow'})
        self.hook('claude', 'turn-end', data)
        claude, grok, agy, done = self.sent()
        self.assertEqual(claude[-2:], ['Claude needs you · private', '-e "世界" $(id)'])
        self.assertEqual(grok[-2:], ['Grok needs you', 'Waiting for you'])
        self.assertEqual(agy[-2:], ['Antigravity needs you', 'Has a question'])
        self.assertIn('sound name "Glass"', claude[1])
        self.assertNotIn('sound name', done[1])
        self.assertEqual(done[-2:], ['Claude finished · private', 'Turn finished'])

    def test_mac_failures_are_private_and_never_fall_back(self):
        for backend, message in [('osascript', 'missing'), ('', 'empty'), ('unknown', 'invalid'),
                                 ('osascript', 'secret\x00text')]:
            if message != 'missing':
                self.stub('osascript')
            result = self.hook('claude', 'notice', {'message': message}, AGENT_NOTIFY_BACKEND=backend)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stderr.strip(), 'agent-notify: no notification was delivered')
        self.assertEqual(self.sent(), [])

    def test_permission_prompt_notifies_with_high_priority(self):
        result = self.hook('claude', 'notice', {'session_id': 's1', 'cwd': '/src/my-project',
                                                   'hook_event_name': 'Notification',
                                                   'message': 'Claude needs your permission to use Bash'})
        self.assertEqual(result.returncode, 0)
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Claude needs you · my-project')
        self.assertEqual(self.option(argv, '--content'), 'Claude needs your permission to use Bash')
        self.assertEqual(self.option(argv, '--priority'), 'high')
        self.assertEqual(self.option(argv, '--group'), 'agent-claude')

    def settle(self, cases, seconds=1.0):
        """Holds one permission wait per (tool, event, payload, appended lines), its
        transcript gaining those lines while held; what each sent once all are over."""
        for n, (tool, event, payload, before, appended) in enumerate(cases):
            transcript = self.home / f'{n}.jsonl'
            # A result from before the wait: it must not count.
            transcript.write_text(''.join(json.dumps(line) + '\n' for line in before))
            # Returns once the transcript is measured: the wait goes on detached.
            self.hook(tool, event, {**payload, 'session_id': str(n), 'cwd': f'/w/case{n}', 'transcript_path': str(transcript)},
                      AGENT_NOTIFY_SETTLE_SECONDS=str(seconds))
            # Now, while this case is held: starting the next ones takes time. Ends
            # mid-line, as a line still being written.
            with transcript.open('a') as f:
                f.write(''.join(json.dumps(line) + '\n' for line in appended) + '{"type": "us')
        time.sleep(seconds + 2)  # The last case started last: its hold ends after all others.
        return [[argv for argv in self.sent() if self.option(argv, '--title').endswith(f' · case{n}')]
                for n in range(len(cases))]

    def test_permission_resolved_while_held_is_quiet_unresolved_notifies(self):
        claude = ('claude', 'notice', {'notification_type': 'permission_prompt',
                                       'message': 'Claude needs your permission to use Bash'})
        codex = ('codex', 'permission', {'tool_name': 'Bash', 'tool_input': {'command': 'ls'}})
        # Logged while a prompt waits: none of it means the prompt was answered.
        noise = [{'type': 'attachment', 'attachment': {'type': 'hook_success'}}, {'type': 'permission-mode'},
                 {'type': 'event_msg', 'payload': {'type': 'token_count'}},
                 {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item': {'type': 'Reasoning'}}},
                 {'type': 'user', 'message': {'content': 'a queued prompt'}}]
        def call(tool, key, closed=False):
            if tool == 'claude':
                part = ({'type': 'tool_result', 'tool_use_id': key, 'is_error': True} if closed
                        else {'type': 'tool_use', 'id': key})
                return {'type': 'user' if closed else 'assistant', 'message': {'content': [part]}}
            return {'type': 'response_item', 'payload': {
                'type': 'custom_tool_call_output' if closed else 'custom_tool_call', 'call_id': key}}

        cases, expected = [], []
        for tool, event, payload in (claude, codex):
            a, b = call(tool, 'A'), call(tool, 'B')
            done_a, done_b = call(tool, 'A', True), call(tool, 'B', True)
            end = ({'type': 'system', 'subtype': 'turn_duration'} if tool == 'claude' else
                   {'type': 'event_msg', 'payload': {'type': 'turn_aborted'}})
            field = 'tool_use_id' if tool == 'claude' else 'call_id'
            clipped = {'type': 'attachment', 'padding': '.' * (1024 * 1024)}
            for label, before, after, extra, count in [
                ('noise', [b, done_b, a], [], {}, 1),
                # Codex items have no message ID: the later call may be the waiting one.
                ('serial', [b, end, a], [done_a, b], {}, 1 if tool == 'codex' else 0),
                ('parallel', [a, b], [done_b], {}, 1),
                ('both resolved', [a, b], [done_b, done_a], {}, 0),
                ('other id', [], [done_b], {field: 'A'}, 1),
                ('matching id', [a, b], [done_a], {field: 'A'}, 0),
                ('missing opener', [], [done_b], {}, 1),
                ('late opener', [b], [a, done_b], {}, 1),
                ('clipped prefix', [a, clipped, b], [done_b], {}, 1),
                ('complete after boundary', [clipped, end, a], [done_a], {}, 0),
                ('stale end', [a], [dict(end, turn_id='old')], {'turn_id': 'current'}, 1),
                ('turn ended', [], [end], {}, 0),
            ]:
                cases.append((tool, event, {**payload, **extra}, before, noise + after))
                expected.append((tool, label, count))
        cases.append((*codex[:2], {**codex[2], 'turn_id': 'current', 'call_id': 'A'}, [a], [
            {'type': 'event_msg', 'payload': {'type': 'item_completed',
                                              'item': {'type': 'CommandExecution', 'id': 'A'}}},
            {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'old'}}]))
        expected.append(('codex', 'unrelated item and turn', 1))
        for (tool, label, count), argvs in zip(expected, self.settle(cases), strict=True):
            with self.subTest(tool=tool, label=label):
                self.assertEqual(len(argvs), count)
                if count:
                    self.assertEqual(self.option(argvs[0], '--priority'), 'high')

    def test_subagent_wait_settles_only_on_its_own_transcript(self):
        """A subagent's prompt names the main transcript; the main thread's results
        and turn end there must not settle it, only the subagent's own result."""
        def line(role, part):
            return json.dumps({'type': role, 'message': {'id': 'm1', 'content': [part]}}) + '\n'
        use = lambda key: line('assistant', {'type': 'tool_use', 'id': key})
        done = lambda key: line('user', {'type': 'tool_result', 'tool_use_id': key})
        end = json.dumps({'type': 'system', 'subtype': 'turn_duration'}) + '\n'
        cases = [('main thread moves on', True, False, 1), ('subagent call resolved', True, True, 0),
                 ('no subagent transcript', False, False, 1)]
        seconds = 1.0
        for n, (label, exists, resolved, _) in enumerate(cases):
            main = self.home / f'sub{n}.jsonl'
            main.write_text(use('L'))
            own = self.home / f'sub{n}' / 'subagents' / 'agent-a1.jsonl'
            if exists:
                own.parent.mkdir(parents=True)
                own.write_text(use('X'))
            self.hook('claude', 'notice', {'notification_type': 'permission_prompt', 'message': 'Approve Bash',
                                           'session_id': f's{n}', 'cwd': f'/w/sub{n}', 'agent_id': 'a1',
                                           'transcript_path': str(main)},
                      AGENT_NOTIFY_SETTLE_SECONDS=str(seconds))
            with main.open('a') as f:
                f.write(done('L') + end)
            if resolved:
                with own.open('a') as f:
                    f.write(done('X'))
        time.sleep(seconds + 2)
        for n, (label, _, _, count) in enumerate(cases):
            with self.subTest(label):
                self.assertEqual(len([a for a in self.sent() if self.option(a, '--title').endswith(f' · sub{n}')]), count)

    def test_late_sibling_opener_keeps_the_wait_open(self):
        """Once the calls open at the wait finish, later work is no sign of a wait,
        but a late-written opener from their own message is."""
        payload = {'notification_type': 'permission_prompt', 'message': 'Claude needs your permission to use Bash'}
        def use(key, message):
            return {'type': 'assistant', 'message': {'id': message, 'content': [{'type': 'tool_use', 'id': key}]}}
        def done(key):
            return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': key}]}}
        siblings = [done('A'), use('B', 'm1'), use('C', 'm1')]
        cases = [('late sibling', [use('A', 'm1')], [done('A'), use('B', 'm1')], 1),
                 ('next message', [use('A', 'm1')], [done('A'), use('B', 'm2')], 0),
                 ('both siblings resolved', [use('A', 'm1')], siblings + [done('C'), done('B')], 0),
                 ('one sibling still waiting', [use('A', 'm1')], siblings + [done('C')], 1),
                 ('unknown opener invalidates tracking', [use('A', 'm1')],
                  [done('A'), use('B', 'm1'), use('X', 'm2'), use('C', 'm1'), done('C'), done('B')], 1),
                 ('before initial settlement', [use('A', 'm1')], [use('B', 'm1'), done('A'), done('B')], 1),
                 ('late sibling resolved', [use('A', 'm1')], [done('A'), use('B', 'm1'), done('B')], 0)]
        sent = self.settle([('claude', 'notice', payload, before, after) for _, before, after, _ in cases])
        for (label, _, _, count), argvs in zip(cases, sent, strict=True):
            with self.subTest(label):
                self.assertEqual(len(argvs), count)

    def test_background_subagent_wait_is_not_settled_by_the_main_thread(self):
        """Claude raises a background subagent's permission prompt without agent_id
        (seen live, 2.1.346): the main thread finishing must not drop it while a
        subagent from this session has a call open, or cannot be checked."""
        def line(role, part):
            return json.dumps({'type': role, 'message': {'id': 'm1', 'content': [part]}}) + '\n'
        use = lambda key: line('assistant', {'type': 'tool_use', 'id': key})
        done = lambda key: line('user', {'type': 'tool_result', 'tool_use_id': key})
        end = json.dumps({'type': 'system', 'subtype': 'turn_duration'}) + '\n'
        big = json.dumps({'type': 'attachment', 'padding': '.' * (4 * 1024 * 1024)}) + '\n'
        locked = 1 if os.geteuid() != 0 else 0  # Root reads a mode-0 directory.
        cases = [('subagent call open', use('X'), '', None, 1),
                 ('subagent call answered', use('X'), done('X'), None, 0),
                 ('late-flushed opener', use('Y') + done('Y'), use('Z'), None, 1),
                 ('queued wait without session marker', use('X'), '', 'old', 1),
                 ('old call answered', use('X') + done('X'), '', 'old', 0),
                 ('abandoned before resume', use('X'), '', 'resume', 0),
                 ('compact keeps queued wait', use('X'), '', 'compact', 1),
                 ('too many transcripts', use('X') + done('X'), '', 'limit', 1),
                 ('no subagents', None, '', None, 0),
                 ('history too large to read', big + use('Y') + done('Y'), '', None, 1),
                 ('subagents unreadable', use('Y') + done('Y'), '', 'locked', locked)]
        seconds = 1.0
        for n, (label, initial, appended, mode, _) in enumerate(cases):
            main = self.home / f'bg{n}.jsonl'
            main.write_text(use('L'))
            own = self.home / f'bg{n}' / 'subagents' / 'agent-a1.jsonl'
            if initial is not None:
                own.parent.mkdir(parents=True)
                own.write_text(initial)
                if mode in ('old', 'compact'):
                    os.utime(own, (time.time() - 3600,) * 2)
                if mode == 'resume':
                    os.utime(own, (time.time() - 60,) * 2)
                if mode == 'compact':
                    self.hook('claude', 'session-start', {'session_id': f'b{n}', 'source': 'startup'})
                    boundary = self.home / '.local/state/agent-notify' / f'{zlib.crc32(f"claude:b{n}".encode()):08x}.session'
                    os.utime(boundary, (time.time() - 7200,) * 2)
                if mode in ('resume', 'compact'):
                    self.hook('claude', 'session-start', {'session_id': f'b{n}', 'source': mode})
                if mode == 'limit':
                    for i in range(16):
                        (own.parent / f'agent-extra{i}.jsonl').write_text(initial)
            self.hook('claude', 'notice', {'notification_type': 'permission_prompt', 'message': 'Claude needs your permission',
                                           'session_id': f'b{n}', 'cwd': f'/w/bg{n}', 'transcript_path': str(main)},
                      AGENT_NOTIFY_SETTLE_SECONDS=str(seconds))
            with main.open('a') as f:  # The main thread finishes during the hold.
                f.write(done('L') + end)
            if appended:
                with own.open('a') as f:
                    f.write(appended)
            if mode == 'locked':
                own.parent.chmod(0)
                self.addCleanup(own.parent.chmod, 0o700)
        time.sleep(seconds + 2)
        for n, (label, _, _, _, count) in enumerate(cases):
            with self.subTest(label):
                self.assertEqual(len([a for a in self.sent() if self.option(a, '--title').endswith(f' · bg{n}')]), count)

    def test_codex_wait_is_matched_by_its_command(self):
        """Codex sends no call ID with a permission request (0.177.3): the call whose
        arguments hold the waiting command must finish, wherever its opener lands."""
        command = 'pytest -q tests/test_build.py'
        payload = {'tool_name': 'Bash', 'tool_input': {'command': command}}
        def call(key, cmd='', kind='function_call', closed=False):
            if closed:
                return {'type': 'response_item', 'payload': {'type': f'{kind}_output', 'call_id': key}}
            fields = ({'arguments': json.dumps({'cmd': cmd})} if kind == 'function_call'
                      else {'input': f'await exec({json.dumps(cmd)})'})
            return {'type': 'response_item', 'payload': {'type': kind, 'call_id': key, **fields}}
        a, b, c = call('A', 'make build-all'), call('B', command), call('C', 'git status --short')
        done = lambda key: call(key, closed=True)
        cases = [('waiting call opened late', [a], [done('A'), b], 1),
                 ('late waiting call finished', [a], [done('A'), b, done('B')], 0),
                 ('matched call finished, unrelated call running', [a, b], [done('B'), c], 0),
                 ('same command finished before the wait', [b, done('B'), a], [done('A'), c, done('C')], 0),
                 ('code-mode call holds the command', [a], [done('A'), call('D', command, 'custom_tool_call')], 1)]
        sent = self.settle([('codex', 'permission', payload, before, after) for _, before, after, _ in cases])
        for (label, _, _, count), argvs in zip(cases, sent, strict=True):
            with self.subTest(label):
                self.assertEqual(len(argvs), count)

    def test_codex_server_side_calls_do_not_hide_the_open_calls(self):
        """A web search or image generation has no call_id and no output: it must not
        make every later wait in the turn look unidentifiable."""
        payload = {'tool_name': 'Bash', 'tool_input': {'command': 'ls'}}
        item = lambda kind, **fields: {'type': 'response_item', 'payload': {'type': kind, **fields}}
        before = [item('web_search_call', id='ws', status='completed'),
                  item('image_generation_call', id='ig', status='completed'), item('custom_tool_call', call_id='A')]
        cases = [('call resolved', [item('custom_tool_call_output', call_id='A')], 0), ('call still waiting', [], 1)]
        sent = self.settle([('codex', 'permission', payload, before, after) for _, after, _ in cases])
        for (label, _, count), argvs in zip(cases, sent, strict=True):
            with self.subTest(label):
                self.assertEqual(len(argvs), count)

    def test_grok_permission_is_not_held(self):
        # Grok's transcript ({role, message} lines, grok 2.0.13) has no tool results, and
        # the pending call's own tool_use line may land after the hook starts: an
        # assistant line proves nothing, so Grok's wait is sent at once, not held.
        transcript = self.home / 'grok.jsonl'
        transcript.write_text(json.dumps({'role': 'assistant', 'message': {'content': [{'type': 'tool_use'}]}}) + '\n')
        payload = {'session_id': 'g', 'cwd': '/w/grok', 'notification_type': 'permission_prompt', 'level': 'info',
                   'message': 'Permission required', 'transcript_path': str(transcript)}
        # Not detached, so a hold would sleep its 30 s here and miss the timeout.
        subprocess.run([sys.executable, '-I', str(NOTIFY), 'claude', 'notice'], input=json.dumps(payload),
                       env={**self.env, 'GROK_HOOK_EVENT': 'notification', 'AGENT_NOTIFY_DETACH': '0',
                            'AGENT_NOTIFY_SETTLE_SECONDS': '30'},
                       capture_output=True, text=True, timeout=5, check=True)
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Grok needs you · grok')
        self.assertEqual(self.option(argv, '--group'), 'agent-grok')

    def test_only_permission_waits_are_held(self):
        transcript = self.home / 't.jsonl'
        transcript.write_text('')
        env = {'AGENT_NOTIFY_SETTLE_SECONDS': '30', 'AGENT_NOTIFY_DETACH': '0'}
        # MCP input is no approver's to give, and an unreadable transcript is no reason to wait.
        self.hook('claude', 'notice', {'session_id': 's', 'notification_type': 'elicitation_dialog',
                                       'transcript_path': str(transcript)}, **env)
        self.hook('claude', 'notice', {'session_id': 's', 'notification_type': 'permission_prompt',
                                       'transcript_path': str(self.home / 'missing.jsonl')}, **env)
        self.assertEqual(len(self.sent()), 2)
        with self.assertRaises(subprocess.TimeoutExpired, msg='a permission wait with a transcript was not held'):
            subprocess.run([sys.executable, '-I', str(NOTIFY), 'codex', 'permission'], timeout=1,
                           input=json.dumps({'session_id': 's', 'transcript_path': str(transcript)}),
                           env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(len(self.sent()), 2)

    def test_tap_opens_termux_and_the_agents_tmux_pane(self):
        self.hook('claude', 'notice', {'session_id': 's1'})
        self.assertNotIn('--action', self.sent()[0])  # Probe: no am, no action.
        self.stub('am')
        self.stub('tmux')
        self.hook('claude', 'notice', {'session_id': 's1'})
        self.hook('claude', 'notice', {'session_id': 's1'}, TMUX='/run/tmux/default,123,0', TMUX_PANE='%7')
        plain, in_tmux = (self.option(argv, '--action') for argv in self.sent()[1:])
        self.log.unlink()
        # As Termux:API runs a tap: dash -c, with none of the hook's PATH.
        shell = shutil.which('dash') or shutil.which('sh')
        for action in (plain, in_tmux):
            subprocess.run([shell, '-c', action], env={'NOTIFY_LOG': str(self.log),
                    'AGENT_NOTIFY_BACKEND': 'termux'}, check=True, timeout=20)
        opened = ['start', '--user', str(os.getuid() // 100000), '-n', 'com.termux/com.termux.app.TermuxActivity']
        self.assertEqual(self.sent(), [opened, ['-S', '/run/tmux/default', 'switch-client', '-t', '%7'], opened])

    def test_tap_opens_termux_in_the_hooks_own_android_user(self):
        tap_action = runpy.run_path(str(NOTIFY), run_name='probe')['tap_action']
        for uid, user in ((10234, '0'), (1010234, '10')):  # Owner, then a work profile.
            with self.subTest(uid=uid), mock.patch('os.getuid', return_value=uid), \
                    mock.patch.dict(os.environ, {'TMUX': '', 'TMUX_PANE': ''}):
                action = tap_action(lambda name: f'/bin/{name}')[1]
                self.assertIn(f'/bin/am start --user {user} -n com.termux/', action)

    def test_codex_permission_and_question_details(self):
        self.hook('codex', 'permission', {'session_id': 's', 'cwd': '/w/head', 'hook_event_name': 'PermissionRequest',
                                         'tool_name': 'Bash', 'tool_input': {'command': 'git push'}})
        self.hook('codex', 'question', {'session_id': 's', 'cwd': '/w/head', 'hook_event_name': 'PreToolUse',
                                         'tool_name': 'request_user_input',
                                         'tool_input': {'questions': [{'question': 'Which branch?'}]}})
        first, second = self.sent()
        self.assertEqual(self.option(first, '--content'), 'Approve Bash: git push')
        self.assertEqual(self.option(second, '--content'), 'Which branch?')
        for command, redact, expected in [(['git', 'push', 'origin'], '0', 'Approve Bash: git push origin'),
                                          (['ls', '-l'], '0', 'Approve Bash: ls -l'),
                                          (['git', 'push', 'origin'], '1', 'Needs approval')]:
            with self.subTest(command=command, redact=redact):
                self.hook('codex', 'permission', {'tool_name': 'Bash',
                                                  'tool_input': {'cwd': '/work', 'command': command}},
                          AGENT_NOTIFY_REDACT=redact)
                self.assertEqual(self.option(self.sent()[-1], '--content'), expected)

    def test_deep_tool_arguments_do_not_drop_a_wait(self):
        # Avoid relying on the fixture encoder's recursion limit. Some Python
        # versions refuse the input at decode time; they must still alert.
        depth = sys.getrecursionlimit() + 100
        deep = '[' * depth + '"other"' + ']' * depth
        self.hook('codex', 'permission', '{"tool_name":"Bash","tool_input":' + deep + '}')
        self.assertEqual(len(self.sent()), 1)
        self.assertIn(self.option(self.sent()[0], '--content'), ('Approve Bash: other', 'Needs approval'))
        transcript = self.home / 'deep.jsonl'
        transcript.write_text(json.dumps({'type': 'response_item', 'payload': {
            'type': 'function_call', 'call_id': 'A', 'arguments': deep}}) + '\n')
        self.hook('codex', 'permission', {'tool_name': 'Bash', 'tool_input': {'command': 'make test'},
                                          'transcript_path': str(transcript)},
                  AGENT_NOTIFY_DETACH='0', AGENT_NOTIFY_SETTLE_SECONDS='0')
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.option(self.sent()[-1], '--content'), 'Approve Bash: make test')

    def test_short_turn_is_quiet_but_the_same_turn_notifies_with_threshold_zero(self):
        start = {'session_id': 's1', 'cwd': '/p'}
        self.hook('claude', 'turn-start', start)
        self.hook('claude', 'turn-end', start)
        self.assertEqual(self.sent(), [])
        self.hook('claude', 'turn-start', start)
        self.hook('claude', 'turn-end', start, AGENT_NOTIFY_MIN_SECONDS='0')
        self.assertEqual(len(self.sent()), 1)

    def test_unusable_durations_fall_back_to_the_defaults(self):
        env_seconds = runpy.run_path(str(NOTIFY), run_name='probe')['env_seconds']
        for value, expected in [('inf', 20.0), ('-inf', 20.0), ('nan', 20.0), ('-5', 20.0), ('soon', 20.0),
                                ('0', 0.0), ('12.5', 12.5)]:
            with self.subTest(value), mock.patch.dict(os.environ, {'AGENT_NOTIFY_SETTLE_SECONDS': value}):
                self.assertEqual(env_seconds('AGENT_NOTIFY_SETTLE_SECONDS', 20), expected)
        start = {'session_id': 's1', 'cwd': '/p'}
        self.hook('claude', 'turn-start', start)
        self.hook('claude', 'turn-end', start, AGENT_NOTIFY_MIN_SECONDS='nan')  # Not "every turn".
        self.assertEqual(self.sent(), [])
        self.hook('claude', 'turn-start', start)
        self.hook('claude', 'turn-end', start, AGENT_NOTIFY_MIN_SECONDS='0')  # Probe: a usable 0 notifies.
        self.assertEqual(len(self.sent()), 1)

    def test_long_turn_reports_duration_and_last_message(self):
        payload = {'session_id': 's1', 'cwd': '/p', 'last_assistant_message': 'All   tests\npass.'}
        self.hook('codex', 'turn-start', payload)
        self.age_marker(150)
        self.hook('codex', 'turn-end', payload)
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Codex finished · p')
        self.assertEqual(self.option(argv, '--content'), 'after 2m: All tests pass.')
        self.assertEqual(self.option(argv, '--priority'), 'default')

    def test_unknown_start_still_notifies(self):
        self.hook('claude', 'turn-end', {'session_id': 'never-started', 'cwd': '/p'})
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--content'), 'Turn finished')

    def test_turn_waiting_on_background_work_is_quiet_until_the_session_is_done(self):
        # /simplify as Claude 2.1.302 ran it: the prompt's turn ends with four reviewers
        # in flight, each hand-back wakes a turn with no prompt, the last one finishes.
        start = {'session_id': 's1', 'cwd': '/p'}
        waiting = {**start, 'background_tasks': [{'id': 'a1', 'type': 'subagent', 'status': 'running',
                                                  'description': 'Altitude review'}]}
        self.hook('claude', 'turn-start', start)
        self.age_marker(90)  # Allow time for the three hook processes to start.
        self.hook('claude', 'turn-end', waiting)
        self.hook('claude', 'turn-end', waiting)
        self.assertEqual(self.sent(), [])
        self.hook('claude', 'turn-end', {**start, 'background_tasks': [], 'last_assistant_message': 'Applied.'})
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--content'), 'after 1m in total: Applied.')

    def test_long_followups_while_shell_or_monitor_runs(self):
        main = runpy.run_path(str(NOTIFY))['main']
        for tool, field in (('claude', 'background_tasks'), ('grok', 'backgroundTasks')):
            with self.subTest(tool=tool), mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.dict(main.__globals__, send=mock.Mock(return_value=True)), \
                    mock.patch('time.time') as clock:
                sent = main.__globals__['send']
                def fire(at, event, prompt, **payload):
                    clock.return_value = at
                    main(['hook', tool, event], {'session_id': 's', 'promptId': prompt, **payload})

                shell = [{'type': 'shell'}]
                fire(0, 'turn-start', 'launch')
                fire(50, 'turn-end', 'launch', **{field: shell})
                fire(60, 'turn-end', 'wake', **{field: shell})
                fire(70, 'turn-start', 'short')
                fire(99, 'turn-end', 'short', **{field: shell})
                fire(100, 'turn-start', 'mixed')
                fire(150, 'turn-end', 'mixed', **{field: shell + [{'type': 'subagent'}]})
                sent.assert_not_called()
                for at, kind in ((200, 'shell'), (300, 'monitor')):
                    fire(at, 'turn-start', kind)
                    fire(at + 30, 'turn-end', kind, **{field: [{'type': kind}]})
                    fire(at + 31, 'turn-end', kind, **{field: [{'type': kind}]})
                if tool == 'grok':
                    fire(400, 'turn-start', 'cron')
                    fire(450, 'turn-end', 'cron', backgroundTasks=shell, sessionCrons=[{'recurring': False}])
                fire(600, 'turn-end', 'done', **{field: []})
                self.assertEqual([call.args[3] for call in sent.call_args_list],
                                 ['after 30s (background work continues)'] * 2 + ['after 10m in total'])
                self.assertFalse(list((self.home / '.local/state/agent-notify').glob('*.start')))

    def timeline(self, tool, *steps):
        """Each turn-end's notification text, or None when quiet, on a mocked clock.
        A step is (time, event, payload). No start may outlive the last one."""
        key = 'conversationId' if tool == 'antigravity' else 'session_id'
        main, texts = runpy.run_path(str(NOTIFY))['main'], []
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch('time.time') as clock, \
                mock.patch.dict(main.__globals__, send=mock.Mock(return_value=True)):
            send = main.__globals__['send']
            for at, event, payload in steps:
                clock.return_value = at
                send.reset_mock()
                main(['hook', tool, event], {key: 's', **payload})
                if event == 'turn-end':
                    texts.append(send.call_args.args[3] if send.called else None)
        self.assertEqual(list((self.home / '.local/state/agent-notify').glob('*.start')), [])
        return texts

    def test_claude_wake_during_background_work_is_quiet(self):
        # UserPromptSubmit as Claude 2.1.358 runs it for a finished task and a subagent's report.
        # Each turn launches the next shell. Without an ID nothing can tell: quiet too.
        def run(prompt, tool='claude', field='background_tasks', ids=({'id': 'b1'}, {'id': 'b2'})):
            first, second = ({field: [{'type': 'shell', 'status': 'running', **task}]} for task in ids)
            return self.timeline(
                tool, (0, 'turn-start', {'prompt_id': 'a', 'prompt': 'Build it'}), (40, 'turn-end', {'prompt_id': 'a', **first}),
                (100, 'turn-start', {'prompt_id': 'b', 'prompt': prompt}), (145, 'turn-end', {'prompt_id': 'b', **second}),
                (200, 'turn-start', {'prompt_id': 'c', 'prompt': prompt}), (205, 'turn-end', {'prompt_id': 'c'}))
        update = 'after 45s (background work continues)'
        for prompt in ('<task-notification>\n<task-id>b1</task-id>', '<agent-message from="a1">\n[Subagent hand-back]'):
            with self.subTest(prompt=prompt):
                self.assertEqual(run(prompt), [None, None, 'after 3m in total'])
                self.assertEqual(run(prompt, ids=({}, {})), [None, None, 'after 3m in total'])
        # A typed prompt still reports, and so does Grok, whose wakes look like one.
        self.assertEqual(run('And the docs?'), [None, update, 'after 3m in total'])
        self.assertEqual(run('<task-notification>', 'grok', 'backgroundTasks'), [None, update, 'after 3m in total'])

    def test_claude_wake_that_leaves_only_older_shells_reports(self):
        # A server keeps the run parked: the turn that finishes the work beside it must be heard.
        server, agent, second = ({'id': i, 'type': t} for i, t in (('s', 'shell'), ('a', 'subagent'), ('z', 'subagent')))
        def wake(at, seconds, *tasks):
            turn = {'prompt_id': str(at)}
            return ((at, 'turn-start', {**turn, 'prompt': '<agent-message from="a">'}),
                    (at + seconds, 'turn-end', {**turn, 'background_tasks': list(tasks)}))
        def run(*wakes):
            return self.timeline('claude', (0, 'turn-start', {'prompt_id': 'p', 'prompt': 'Go'}),
                                 (40, 'turn-end', {'prompt_id': 'p', 'background_tasks': [server, agent]}), *wakes, *wake(950, 10))
        update, total = 'after 5m (background work continues)', 'after 16m in total'
        self.assertEqual(run(*wake(600, 300, server)), [None, update, total])
        self.assertEqual(run(*wake(600, 10, server)), [None, None, total])
        self.assertEqual(run(*wake(100, 45, server, second), *wake(600, 300, server)), [None, None, update, total])

    def test_claude_notification_within_a_turn_keeps_its_timer(self):
        # A task that finishes mid-turn submits with the turn's own prompt_id (seen live, 2.1.358).
        wake = '<task-notification>\n'
        self.assertEqual(self.timeline(
            'claude', (0, 'turn-start', {'prompt_id': 'a', 'prompt': 'Go'}), (290, 'turn-start', {'prompt_id': 'a', 'prompt': wake}),
            (300, 'turn-end', {'prompt_id': 'a'})), ['after 5m'])
        # With nothing parked, a wake is a turn of its own: a short one stays quiet.
        self.assertEqual(self.timeline(
            'claude', (400, 'turn-start', {'prompt_id': 'b', 'prompt': wake}), (405, 'turn-end', {'prompt_id': 'b'})), [None])

    def test_claude_wake_drops_the_start_of_an_interrupted_turn(self):
        # Esc runs no Stop: turn b's start must not time the wake that follows it.
        shell = {'background_tasks': [{'type': 'shell'}]}
        def run(prompt_id):
            return self.timeline(
                'claude', (0, 'turn-start', {'prompt_id': 'a', 'prompt': 'Go'}), (40, 'turn-end', shell),
                (100, 'turn-start', {'prompt_id': 'b', 'prompt': 'More'}),
                (900, 'turn-start', {'prompt_id': prompt_id, 'prompt': '<task-notification>'}), (905, 'turn-end', shell),
                (1000, 'turn-start', {'prompt_id': 'd', 'prompt': '<task-notification>'}), (1003, 'turn-end', {}))
        self.assertEqual(run('c'), [None, None, 'after 16m in total'])
        self.assertEqual(run('b'), [None, 'after 13m (background work continues)', 'after 16m in total'])  # Not interrupted.

    def test_antigravity_waits_until_fully_idle(self):
        # Stop as agy 1.6.4 sends it while background commands run, and once they are done.
        start = {'invocationNum': 0}
        busy, idle = ({'fullyIdle': value, 'terminationReason': 'NO_TOOL_CALL', 'error': ''} for value in (False, True))
        def run(*middle):
            return self.timeline('antigravity', (0, 'turn-start', start), (49, 'turn-end', busy), *middle,
                                 (200, 'turn-start', start), (203, 'turn-end', idle))
        total = 'after 3m in total'
        self.assertEqual(run(), [None, total])
        self.assertEqual(run((100, 'turn-start', start), (140, 'turn-end', busy)), [None, None, total])
        # An error alerts, timed from the run's start, and leaves that start for the end.
        failed = {**busy, 'terminationReason': 'ERROR', 'error': 'quota'}
        self.assertEqual(run((100, 'turn-start', start), (103, 'turn-end', failed)), [None, 'quota', total])
        # So does one that ends the first turn, reported or too short to be.
        for at, stop, text in ((49, failed, 'quota'), (10, failed, None), (49, {**failed, 'terminationReason': 'USER_CANCELED'}, None)):
            self.assertEqual(self.timeline('antigravity', (0, 'turn-start', start), (at, 'turn-end', stop),
                                           (200, 'turn-start', start), (203, 'turn-end', idle)), [text, total])
        cancelled = {**busy, 'terminationReason': 'USER_CANCELED'}
        self.assertEqual(run((100, 'turn-start', start), (140, 'turn-end', cancelled)), [None, None, total])
        # A cancel with nothing left ends the run. An agy that sends no fullyIdle reports each turn.
        self.assertEqual(self.timeline('antigravity', (0, 'turn-start', start), (49, 'turn-end', busy),
                                       (100, 'turn-end', {**cancelled, 'fullyIdle': True})), [None, None])
        self.assertEqual(self.timeline('antigravity', (0, 'turn-start', start), (49, 'turn-end', {})), ['after 49s'])

    def test_antigravity_subagent_loop_is_not_the_run(self):
        # A subagent has a conversation of its own under the root's (seen live, agy 1.6.4).
        def loop(conversation):
            ids = {'conversationId': conversation, 'rootConversationId': 'root'}
            return ((0, 'turn-start', {**ids, 'invocationNum': 0}), (149, 'turn-end', {**ids, 'fullyIdle': True}))
        self.assertEqual(self.timeline('antigravity', *loop('child')), [None])
        self.assertEqual(self.timeline('antigravity', *loop('root')), ['after 2m'])
        reply = self.hook('antigravity', 'question', {'conversationId': 'child', 'rootConversationId': 'root', 'toolCall': {
            'name': 'ask_question', 'args': {'question': 'Which one?'}}})
        self.assertEqual(json.loads(reply.stdout), {'decision': 'allow'})
        self.assertEqual([self.option(argv, '--content') for argv in self.sent()], ['Which one?'])

    def test_claude_prompt_during_background_work_keeps_original_start(self):
        start = {'session_id': 'c1'}
        waiting = {**start, 'background_tasks': [{'id': 'a1'}]}
        self.hook('claude', 'turn-start', start)
        self.age_marker(90)
        self.hook('claude', 'turn-end', waiting)
        self.hook('claude', 'turn-start', start)
        self.hook('claude', 'turn-end', waiting)
        self.assertEqual(self.sent(), [])
        self.hook('claude', 'turn-end', {**start, 'background_tasks': []})
        self.assertEqual([self.option(n, '--content') for n in self.sent()], ['after 1m in total'])
        self.assertEqual(list((self.home / '.local/state/agent-notify').glob('*.start')), [])

    def grok(self, event, payload, **env):
        """Claude's hook command as Grok runs it: its runner sets GROK_HOOK_EVENT."""
        return self.hook('claude', event, payload, GROK_HOOK_EVENT='stop', **env)

    def test_claude_session_start_or_resume_drops_a_parked_run(self):
        """A new Claude process cannot finish the last one's background work (seen
        live, 2.1.346): the first short turn after it is not that run's total."""
        state = self.home / '.local/state/agent-notify'
        def age(tool, session, seconds):
            (state / f'{zlib.crc32(f"{tool}:{session}".encode()):08x}.start').write_text(str(time.time() - seconds))
        def run(session, source, extra, env):
            tool = 'grok' if env else 'claude'
            start = {'session_id': session, 'cwd': f'/w/{session}'}
            self.hook('claude', 'turn-start', start, **env)
            age(tool, session, 20 * 3600)
            self.hook('claude', 'turn-end', {**start, 'background_tasks': [{'id': 'b1', 'status': 'running'}]}, **env)
            self.hook('claude', 'session-start', {**start, 'source': source, **extra}, **env)
            self.hook('claude', 'turn-start', start, **env)
            self.hook('claude', 'turn-end', start, **env)  # A short turn.
            self.hook('claude', 'turn-start', start, **env)
            age(tool, session, 40)
            self.hook('claude', 'turn-end', start, **env)
            return [self.option(a, '--content') for a in self.sent() if self.option(a, '--title').endswith(f' · {session}')]
        parked = ['after 20h00m in total', 'after 40s']
        for label, source, extra, env, expected in [
                ('resume', 'resume', {}, {}, ['after 40s']),
                ('startup', 'startup', {}, {}, ['after 40s']),
                ('compact keeps the run', 'compact', {}, {}, parked),
                ('subagent start', 'resume', {'agent_id': 'a1'}, {}, parked),
                ('grok keeps its park', 'resume', {}, {'GROK_HOOK_EVENT': 'session_start'}, parked)]:
            with self.subTest(label):
                self.assertEqual(run(label.split()[0], source, extra, env), expected)

    def test_claude_hooks_run_by_grok_are_named_grok(self):
        payload = {'session_id': 'g1', 'cwd': '/p', 'hook_event_name': 'Stop', 'reason': 'end_turn',
                   'last_assistant_message': 'Done.'}
        self.grok('turn-start', payload)
        self.age_marker(40)  # Start and end share Grok's marker.
        self.grok('turn-end', payload)
        self.grok('notice', {'session_id': 'g1', 'cwd': '/p', 'message': 'Permission required'})
        self.hook('claude', 'notice', {'session_id': 'g1', 'cwd': '/p', 'message': 'Claude needs you'})
        finished, needs, claude = self.sent()
        self.assertEqual(self.option(finished, '--title'), 'Grok finished · p')
        self.assertEqual(self.option(finished, '--content'), 'after 40s: Done.')
        self.assertEqual(self.option(needs, '--title'), 'Grok needs you · p')
        self.assertEqual([self.option(a, '--group') for a in (finished, needs)], ['agent-grok'] * 2)
        # Without Grok's variable a Claude hook is Claude's, in its own id space.
        self.assertEqual(self.option(claude, '--title'), 'Claude needs you · p')
        self.assertEqual(self.option(claude, '--group'), 'agent-claude')
        self.assertNotEqual(self.option(claude, '--id'), self.option(needs, '--id'))

    def test_grok_session_end_stop_is_quiet_a_finished_turn_notifies(self):
        payload = {'session_id': 'g1', 'cwd': '/p', 'hook_event_name': 'Stop'}
        for reason in ('channel_closed', 'shutdown'):
            self.grok('turn-end', {**payload, 'reason': reason}, AGENT_NOTIFY_MIN_SECONDS='0')
        self.assertEqual(self.sent(), [])
        self.grok('turn-end', {**payload, 'reason': 'end_turn'}, AGENT_NOTIFY_MIN_SECONDS='0')
        self.assertEqual(len(self.sent()), 1)

    def test_grok_turn_waiting_on_background_work_keeps_its_start(self):
        start = {'session_id': 'g1', 'cwd': '/p', 'hook_event_name': 'Stop', 'reason': 'end_turn'}
        self.grok('turn-start', start)
        self.age_marker(40)
        self.grok('turn-end', {**start, 'backgroundTasks': [{'id': 'b1', 'type': 'shell', 'status': 'running'}]})
        self.assertEqual(self.sent(), [])
        self.grok('turn-end', {**start, 'backgroundTasks': [], 'last_assistant_message': 'Slept.'})
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--content'), 'after 40s in total: Slept.')

    def test_late_grok_failure_leaves_the_next_prompt_timer_alone(self):
        state = self.home / '.local/state/agent-notify'
        a = {'session_id': 'g', 'promptId': 'a'}
        b = {'session_id': 'g', 'promptId': 'b'}
        failure = {'hook_event_name': 'StopFailure', 'error': 'rate_limit'}
        for delayed, long_b in ((a, False), ({'session_id': 'g'}, True)):
            with self.subTest(delayed=delayed):
                self.log.unlink(missing_ok=True)
                if delayed == a:
                    self.grok('turn-start', a)
                    self.age_marker(90)
                self.grok('turn-start', b)
                self.grok('turn-end', {**delayed, **failure})
                self.assertEqual(len(list(state.glob('*.start'))), 1)
                if long_b:
                    self.age_marker(90)
                self.grok('turn-end', {**b, 'hook_event_name': 'Stop', 'reason': 'end_turn'})
                expected = ['rate_limit', 'after 1m'] if long_b else ['rate_limit']
                self.assertEqual([self.option(n, '--content') for n in self.sent()], expected)
                self.assertEqual(list(state.glob('*.start')), [])

    def test_grok_parked_start_survives_wake_submits(self):
        # Grok's hooks guide: auto-wakes (task and subagent completions, scheduler
        # fires) run UserPromptSubmit; a live background wake ran none. Either way the
        # wake that ends the run reports it from the parked start.
        session = {'session_id': 'g'}
        stop = {**session, 'hook_event_name': 'Stop', 'reason': 'end_turn', 'backgroundTasks': []}
        pending = {**stop, 'sessionCrons': [{'id': 'remind', 'recurring': False}]}
        for submitted in (False, True):
            with self.subTest(submitted=submitted):
                self.log.unlink(missing_ok=True)
                self.grok('turn-start', {**session, 'promptId': 'a'})
                self.age_marker(90)
                self.grok('turn-end', {**pending, 'promptId': 'a'})
                if submitted:
                    self.grok('turn-start', {**session, 'promptId': 'w1'})
                self.grok('turn-end', {**pending, 'promptId': 'w1'})
                self.grok('turn-end', {**stop, 'reason': 'shutdown'})
                self.assertEqual(self.sent(), [])
                if submitted:
                    self.grok('turn-start', {**session, 'promptId': 'w2'})
                self.grok('turn-end', {**stop, 'promptId': 'w2', 'sessionCrons': []})
                self.assertEqual([self.option(n, '--content') for n in self.sent()], ['after 1m in total'])
                self.assertEqual(list((self.home / '.local/state/agent-notify').glob('*.start')), [])

    def test_grok_recurring_schedule_pauses_nothing(self):
        session = {'session_id': 'g'}
        stop = {**session, 'hook_event_name': 'Stop', 'reason': 'end_turn', 'backgroundTasks': []}
        loop = {**stop, 'sessionCrons': [{'id': 'loop', 'recurring': True}]}
        # A long submitted turn under a /loop is reported, not parked.
        self.grok('turn-start', {**session, 'promptId': 'a'})
        self.age_marker(90)
        self.grok('turn-end', {**loop, 'promptId': 'a'})
        # A tick with no submit has no start, and one with a submit was short: both quiet.
        self.grok('turn-end', {**loop, 'promptId': 'tick'})
        self.grok('turn-start', {**session, 'promptId': 'tick2'})
        self.grok('turn-end', {**loop, 'promptId': 'tick2'})
        # Background work parks the start even under a /loop, and its wake reports it.
        self.grok('turn-start', {**session, 'promptId': 'b'})
        self.age_marker(90)
        self.grok('turn-end', {**loop, 'promptId': 'b', 'backgroundTasks': [{'id': 'b1', 'status': 'running'}]})
        self.grok('turn-end', {**loop, 'promptId': 'wake'})
        self.assertEqual([self.option(n, '--content') for n in self.sent()], ['after 1m', 'after 1m in total'])
        self.assertEqual(list((self.home / '.local/state/agent-notify').glob('*.start')), [])

    def test_api_error_names_class_and_detail(self):
        # StopFailure as the Claude hooks reference shows it; Grok sends the same keys.
        self.hook('claude', 'turn-end', {'session_id': 'c1', 'cwd': '/p', 'hook_event_name': 'StopFailure',
                                         'error': 'rate_limit', 'error_details': '429 Too Many Requests',
                                         'last_assistant_message': 'API Error: Rate limit reached'})
        self.grok('turn-end', {'session_id': 'g1', 'cwd': '/p', 'hook_event_name': 'StopFailure',
                               'error': 'rate_limit', 'error_details': '529 overloaded'})
        self.grok('turn-end', {'session_id': 'g2', 'cwd': '/p', 'hook_event_name': 'StopFailure',
                               'error': 'unknown', 'last_assistant_message': 'Connection reset'})
        claude, first, second = self.sent()
        self.assertEqual(self.option(claude, '--title'), 'Claude stopped with an error · p')
        self.assertEqual(self.option(claude, '--content'), 'rate_limit: 429 Too Many Requests')
        self.assertEqual(self.option(first, '--title'), 'Grok stopped with an error · p')
        self.assertEqual(self.option(first, '--content'), 'rate_limit: 529 overloaded')
        self.assertEqual(self.option(first, '--priority'), 'high')
        self.assertEqual(self.option(second, '--content'), 'unknown: Connection reset')

        for tool in ('claude', 'grok'):
            with self.subTest(tool=tool):
                self.log.unlink(missing_ok=True)
                env = {'GROK_HOOK_EVENT': 'stop_failure'} if tool == 'grok' else {}
                prompt = {'session_id': tool, 'promptId': 'fast'}
                failure = {**prompt, 'hook_event_name': 'StopFailure', 'error': 'rate_limit'}
                for end, muted in (({'hook_event_name': 'Stop'}, False), (failure, True), (failure, False)):
                    self.hook('claude', 'turn-start', prompt, **env)
                    self.hook('claude', 'turn-end', {**prompt, **end}, AGENT_NOTIFY='0' if muted else '1', **env)
                    self.assertEqual(list((self.home / '.local/state/agent-notify').glob('*.start')), [])
                    if muted or end['hook_event_name'] == 'Stop':
                        self.assertEqual(self.sent(), [])
                self.assertEqual(len(self.sent()), 1)
                [alert] = self.sent()
                self.assertEqual(self.option(alert, '--title'), f'{tool.title()} stopped with an error')
                self.assertEqual(self.option(alert, '--priority'), 'high')
        self.log.unlink(missing_ok=True)
        self.grok('turn-end', {'session_id': 'g', 'hook_event_name': 'StopFailure', 'reason': 'failure',
                               'sessionCrons': [{'id': 'loop'}], 'backgroundTasks': [{'id': 'b'}],
                               'error_details': 'Connection lost'})
        self.assertEqual([self.option(n, '--content') for n in self.sent()], ['Connection lost'])

    def test_silenced_sends_nothing_but_consumes_the_marker(self):
        payload = {'session_id': 's1', 'cwd': '/p'}
        self.hook('claude', 'turn-start', payload)
        self.hook('claude', 'turn-end', payload, AGENT_NOTIFY='0', AGENT_NOTIFY_MIN_SECONDS='0')
        self.assertEqual(self.sent(), [])
        self.assertEqual(list((self.home / '.local/state/agent-notify').glob('*.start')), [])
        self.hook('claude', 'notice', payload)  # Probe: the same setup without the switch sends.
        self.assertEqual(len(self.sent()), 1)

    def review_payload(self, findings, correctness, turn='t-review'):
        # The shape Codex 0.162.1 sent for a /review turn (captured live).
        return {'type': 'agent-turn-complete', 'thread-id': 'review-thread', 'turn-id': turn, 'cwd': '/src/repo',
                'input-messages': ['Review the current code changes'],
                'last-assistant-message': review_json(findings, correctness)}

    def test_codex_review_notifies_though_stop_never_fires(self):
        # The review's UserPromptSubmit carries the parent's session, the review's turn.
        self.hook('codex', 'turn-start', {'session_id': 'parent', 'turn_id': 't-review', 'cwd': '/src/repo'})
        self.age_marker(90)
        result = self.codex_notify(self.review_payload(
            [{'title': '[P2] Restore addition in add', 'body': 'b', 'priority': 2}], 'patch is incorrect'))
        self.assertEqual(result.returncode, 0)
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Codex review finished · repo')
        self.assertEqual(self.option(argv, '--content'), 'after 1m: 1 finding: [P2] Restore addition in add')

    def test_codex_review_without_findings_still_notifies(self):
        self.codex_notify(self.review_payload([], 'patch is correct'))
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--content'), 'Turn finished: No findings: patch is correct')

    def test_review_notification_survives_codex_exiting(self):
        """Like a one-shot `codex review`, which exits right after starting notify: the
        process Codex started must return at once and the delivery carry on without it."""
        sessions, go = self.home / 'sid', self.home / 'go'
        # Records the session of the notifier that runs it (it must not be the
        # caller's), then holds the delivery until the test says go.
        self.stub('termux-notification', f'import os, time\nopen({str(sessions)!r}, "w").write('
                  f'str(os.getsid(os.getppid())))\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)\n'
                  + RECORDER)
        notify = subprocess.Popen(notify_argv(self.review_payload([], 'patch is correct')),
                                  stdin=subprocess.DEVNULL, env=self.env, start_new_session=True)
        try:
            notify.wait(timeout=10)  # Returns while the delivery is still held: nobody waits for it.
        except subprocess.TimeoutExpired:
            go.touch()
            raise AssertionError('notify kept its caller waiting for the delivery') from None
        self.assertEqual(self.sent(), [])
        try:
            os.killpg(notify.pid, signal.SIGKILL)  # What remains in the caller's group dies with it.
        except ProcessLookupError:
            pass
        go.touch()
        for _ in range(100):
            if self.sent():
                break
            time.sleep(0.1)
        self.assertEqual(len(self.sent()), 1, 'the notifier died with its caller')
        self.assertNotEqual(int(sessions.read_text()), notify.pid, 'the notifier stayed in its caller\'s session')

    def test_each_review_gets_its_own_notification(self):
        """notify has no session_id; the review thread's id stands in, so reviews don't collapse."""
        for thread in ('review-a', 'review-b'):
            self.codex_notify({**self.review_payload([], 'patch is correct'), 'thread-id': thread})
        first, second = self.sent()
        self.assertNotEqual(self.option(first, '--id'), self.option(second, '--id'))

    def test_codex_short_review_is_quiet_like_any_turn(self):
        self.hook('codex', 'turn-start', {'session_id': 'parent', 'turn_id': 't-review'})
        self.codex_notify(self.review_payload([], 'patch is correct'))
        self.assertEqual(self.sent(), [])

    def test_codex_normal_turn_notifies_once_via_stop(self):
        """notify fires after every Codex turn; only Stop may report a normal one."""
        turn = {'session_id': 's', 'turn_id': 't1', 'cwd': '/p'}
        self.hook('codex', 'turn-start', turn)
        self.age_marker(90)
        self.codex_notify({'type': 'agent-turn-complete', 'thread-id': 's', 'turn-id': 't1',
                           'last-assistant-message': 'Done: all tests pass.'})
        self.assertEqual(self.sent(), [])
        self.hook('codex', 'turn-end', {**turn, 'last_assistant_message': 'Done.'})  # Marker still there.
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--content'), 'after 1m: Done.')
        self.assertEqual(list((self.home / '.local/state/agent-notify').iterdir()), [],
                         'a prose answer needs no Stop record')

    def test_review_shaped_normal_turn_is_reported_once_by_stop(self):
        """e.g. `codex exec --output-schema`: Stop runs, then notify with review-shaped JSON."""
        review = review_json()
        for age, expected in ((120, 1), (None, 0)):  # A long turn, then a short one.
            self.log.unlink(missing_ok=True)
            turn = {'session_id': 's', 'turn_id': f't-{age}', 'cwd': '/p'}
            self.hook('codex', 'turn-start', turn)
            if age:
                self.age_marker(age)
            self.hook('codex', 'turn-end', {**turn, 'last_assistant_message': review})
            self.codex_notify({'thread-id': 's', 'turn-id': turn['turn_id'], 'cwd': '/p',
                               'last-assistant-message': review})
            self.assertEqual(len(self.sent()), expected, f'turn of {age}s')
        self.assertEqual(list((self.home / '.local/state/agent-notify').iterdir()), [], 'markers left behind')

    def test_failed_review_delivery_leaves_the_report_to_the_notify(self):
        self.check_review_retry('termux-notification')

    def test_mac_review_retry(self):
        self.env['AGENT_NOTIFY_BACKEND'] = 'osascript'
        self.check_review_retry('osascript')

    def check_review_retry(self, executable):
        """A review-shaped Codex Stop that cannot deliver must not silence the notify
        that follows; one that delivers still keeps it quiet."""
        self.stub(executable, "import os, sys\nif os.environ.get('NOTIFY_FAIL'):\n    sys.exit(1)\n" + RECORDER)
        review = review_json()
        for label, fail, enabled, by_stop, by_notify in (('delivery failed', '1', '1', 0, 1),
                                                         ('delivered', '', '1', 1, 0),
                                                         ('muted', '', '0', 0, 0)):
            with self.subTest(label):
                self.log.unlink(missing_ok=True)
                turn = {'session_id': 's', 'turn_id': f't-{len(label)}', 'cwd': '/p'}
                self.hook('codex', 'turn-start', turn)
                self.age_marker(150)
                self.hook('codex', 'turn-end', {**turn, 'last_assistant_message': review},
                          NOTIFY_FAIL=fail, AGENT_NOTIFY=enabled)
                self.assertEqual(len(self.sent()), by_stop)
                self.codex_notify({'thread-id': 's', 'turn-id': turn['turn_id'], 'cwd': '/p', 'last-assistant-message': review})
                self.assertEqual(len(self.sent()), by_stop + by_notify)
                if by_notify:
                    argv = self.sent()[0]
                    body = argv[-1] if executable == 'osascript' else self.option(argv, '--content')
                    self.assertEqual(body, 'after 2m: No findings: patch is correct')
                self.assertEqual(list((self.home / '.local/state/agent-notify').iterdir()), [])

    def test_only_codex_leaves_a_stop_record(self):
        """The Stop record exists for Codex's notify; another harness has nothing to consume it."""
        self.hook('claude', 'turn-end', {'session_id': 's', 'turn_id': 't', 'last_assistant_message': review_json()})
        self.assertFalse((self.home / '.local/state/agent-notify').exists())
        self.hook('codex', 'turn-end', {'session_id': 's', 'turn_id': 't', 'last_assistant_message': review_json()})
        self.assertTrue((self.home / '.local/state/agent-notify').exists())  # Probe: Codex does.

    def test_old_markers_are_pruned(self):
        # A start whose turn never ended, and a Stop record whose notify never came
        # (a notify of the user's own leaves Codex's Stop records unconsumed).
        self.hook('claude', 'turn-start', {'session_id': 'abandoned'})
        self.hook('claude', 'session-start', {'session_id': 'other', 'source': 'startup'})
        self.hook('codex', 'turn-end', {'session_id': 's', 'turn_id': 'no-notify', 'last_assistant_message': review_json()})
        self.hook('cursor', 'turn-end', {'generation_id': 'cancelled', 'status': 'aborted'})
        state = self.home / '.local/state/agent-notify'
        old = list(state.iterdir())
        self.assertEqual(sorted(p.suffix for p in old), ['.aborted', '.session', '.start', '.stopped'])
        for path in old:
            os.utime(path, (time.time() - 3 * 86400,) * 2)
        self.hook('claude', 'turn-start', {'session_id': 'new'})
        self.assertFalse(any(p.exists() for p in old))
        self.assertEqual(len(list(state.glob('*.start'))), 1)

    def test_prune_tolerates_markers_another_hook_removed(self):
        """Two hooks may prune at once: a marker gone before stat or before unlink
        is no error, and the rest are still pruned."""
        prune = runpy.run_path(str(NOTIFY), run_name='prune_probe')['prune']
        state = self.home / 'state'
        state.mkdir()
        gone_at_stat, gone_at_unlink, stale = (state / f'{name}.start' for name in ('a', 'b', 'c'))
        for path in (gone_at_stat, gone_at_unlink, stale):
            path.write_text('')
            os.utime(path, (time.time() - 3 * 86400,) * 2)
        scandir, unlink = os.scandir, os.unlink
        class Listing:
            """Lists the directory, then loses a marker to another hook."""
            def __iter__(self):
                with scandir(state) as entries:
                    listed = list(entries)
                gone_at_stat.unlink()
                return iter(listed)
            def __enter__(self):
                return iter(self)
            def __exit__(self, *exc):
                pass
        def racing_unlink(path):
            if Path(path) == gone_at_unlink:
                unlink(path)
            unlink(path)
        with mock.patch('os.scandir', lambda directory: Listing()), mock.patch('os.unlink', racing_unlink):
            prune(state)
        self.assertEqual(list(state.iterdir()), [])

    def test_payload_without_a_session_shares_no_marker(self):
        """A missing session id must not become one shared session (the string 'None')."""
        self.hook('antigravity', 'turn-start', {'invocationNum': 0})
        self.assertFalse((self.home / '.local/state/agent-notify').exists())
        self.hook('antigravity', 'turn-start', {'conversationId': 'c', 'invocationNum': 0})  # Probe.
        self.assertTrue((self.home / '.local/state/agent-notify').exists())

    def hang(self):
        """A wrapper that starts its own client and hangs, like a stuck termux-api.
        Returns a function giving both pids once they exist. Survivors of a failing
        test are killed at cleanup."""
        pids = self.home / 'pids'
        executable = 'osascript' if self.env['AGENT_NOTIFY_BACKEND'] == 'osascript' else 'termux-notification'
        self.stub(executable, 'import os, subprocess, sys, time\n'
                  'client = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
                  f'open({str(pids)!r}, "w").write(f"{{os.getpid()}} {{client.pid}}")\ntime.sleep(60)\n')

        def read():
            for _ in range(100):
                if pids.exists() and len(pids.read_text().split()) == 2:
                    return [int(pid) for pid in pids.read_text().split()]
                time.sleep(0.1)
            self.fail('the stub never started')

        def kill_survivors():
            for pid in read() if pids.exists() else ():
                if alive(pid):
                    os.kill(pid, signal.SIGKILL)
        self.addCleanup(kill_survivors)
        return read

    def test_alive_detects_a_running_process(self):
        """Positive probe: a liveness check that always says "gone" would pass every leak test."""
        sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.assertTrue(alive(sleeper.pid))
        sleeper.kill()
        for _ in range(50):  # Unreaped, so a zombie until wait(): stopped counts as gone.
            if not alive(sleeper.pid):
                break
            time.sleep(0.1)
        self.assertFalse(alive(sleeper.pid))
        sleeper.wait()
        self.assertFalse(alive(sleeper.pid))

    def test_mac_timeout(self):
        self.env['AGENT_NOTIFY_BACKEND'] = 'osascript'
        self.check_timeout()

    def test_hung_notifier_leaves_no_process_behind(self):
        self.check_timeout()

    def check_timeout(self):
        pids = self.hang()
        started = time.monotonic()
        result = self.hook('claude', 'notice', {'session_id': 's'})
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn('no notification was delivered', result.stderr)
        self.assertEqual([pid for pid in pids() if alive(pid)], [], 'the client outlived the hook')

    def test_mac_cancellation(self):
        self.env['AGENT_NOTIFY_BACKEND'] = 'osascript'
        self.check_cancellation()

    def test_cancelled_hook_takes_its_clients_with_it(self):
        self.check_cancellation()

    def check_cancellation(self):
        """A harness cancels a hook by signalling the hook's group, which no longer
        includes the notifier's own group."""
        pids = self.hang()
        hook = subprocess.Popen([sys.executable, '-I', str(NOTIFY), 'claude', 'notice'],
                                stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, start_new_session=True)
        hook.stdin.write(b'{"session_id": "s"}')
        hook.stdin.close()
        running = pids()
        os.killpg(hook.pid, signal.SIGTERM)
        hook.wait(timeout=10)
        self.assertIn(b'Cancelled: SIGTERM', hook.stderr.read())
        hook.stderr.close()
        self.assertEqual([pid for pid in running if alive(pid)], [], 'cancelling the hook orphaned its clients')

    def test_one_id_per_session(self):
        self.hook('claude', 'notice', {'session_id': 'a'})
        self.hook('claude', 'turn-end', {'session_id': 'a'})
        self.hook('claude', 'notice', {'session_id': 'b'})
        ids = [self.option(argv, '--id') for argv in self.sent()]
        self.assertEqual(ids[0], ids[1], 'finished must replace the same turn\'s "needs you"')
        self.assertNotEqual(ids[0], ids[2])

    def test_long_text_is_clipped(self):
        self.hook('claude', 'notice', {'session_id': 's', 'hook_event_name': 'Notification', 'message': 'x' * 500})
        [argv] = self.sent()
        self.assertEqual(len(self.option(argv, '--content')), 140)

    def test_antigravity_question_is_allowed_and_notifies(self):
        # The args exactly as agy 1.3.4 sent them: options come before the question.
        args = {'questions': [{'is_multi_select': False, 'options': ['Tea', 'Coffee'], 'question': 'Tea or coffee?'}],
                'toolAction': 'Asking beverage preference', 'toolSummary': 'Beverage preference question'}
        result = self.hook('antigravity', 'question', {
            'conversationId': 'c1', 'workspacePaths': ['/src/my-project'],
            'toolCall': {'name': 'ask_question', 'args': args}})
        # An empty reply would deny the question (seen live, agy 1.3.4).
        self.assertEqual(json.loads(result.stdout), {'decision': 'allow'})
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Antigravity needs you · my-project')
        self.assertEqual(self.option(argv, '--content'), 'Tea or coffee?')

    def test_antigravity_never_allows_any_other_tool(self):
        result = self.hook('antigravity', 'question', {'conversationId': 'c1',
                                                         'toolCall': {'name': 'run_command', 'args': {}}})
        self.assertEqual(json.loads(result.stdout), {})
        for event in ('turn-start', 'turn-end'):
            self.assertEqual(json.loads(self.hook('antigravity', event, {'conversationId': 'c1'}).stdout), {})

    def test_antigravity_garbage_input_still_gets_json(self):
        result = self.hook('antigravity', 'turn-end', 'not json')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {})
        for data in ('not json', '', {}, {'toolName': 'ask_question'}, {'toolCall': {'name': None}},
                     {'toolCall': {'name': 'ask_question'}, 'tool_name': 'run_command'}):
            with self.subTest(data=data):
                result = self.hook('antigravity', 'question', data, AGENT_NOTIFY='0')
                self.assertEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout), {})
                self.assertEqual(result.stderr, 'agent-notify: cannot identify Antigravity question tool\n')
        question = {'toolCall': {'name': 'ask_question'}}
        for event, reply in [('turn-end', {}), ('question', {'decision': 'allow'})]:
            result = self.hook('antigravity', event, question, AGENT_NOTIFY='0')
            self.assertEqual(json.loads(result.stdout), reply)

    def test_antigravity_cancel_is_quiet_error_is_loud(self):
        self.hook('antigravity', 'turn-end', {'conversationId': 'c', 'terminationReason': 'USER_CANCELED'})
        self.assertEqual(self.sent(), [])
        self.hook('antigravity', 'turn-end', {'conversationId': 'c', 'terminationReason': 'ERROR', 'error': 'quota'})
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Antigravity stopped with an error')
        self.assertEqual(self.option(argv, '--content'), 'quota')

    def test_antigravity_turn_starts_at_invocation_zero_only(self):
        call = {'conversationId': 'c'}
        self.hook('antigravity', 'turn-start', {**call, 'invocationNum': 0})
        self.age_marker(600)
        self.hook('antigravity', 'turn-start', {**call, 'invocationNum': 3})  # Mid-turn: keeps the start.
        self.hook('antigravity', 'turn-end', call)
        self.assertEqual(len(self.sent()), 1)
        self.hook('antigravity', 'turn-start', {**call, 'invocationNum': 0})
        self.age_marker(600)
        self.hook('antigravity', 'turn-start', {**call, 'invocationNum': 0})  # A new turn: restarts.
        self.hook('antigravity', 'turn-end', call)
        self.assertEqual(len(self.sent()), 1)

    def test_failures_never_fail_the_hook(self):
        (self.bin / 'termux-notification').unlink()
        result = self.hook('claude', 'notice', {'session_id': 's'})
        self.assertEqual(result.returncode, 0)
        self.assertIn('no notification was delivered', result.stderr)
        self.stub('termux-notification', 'import sys\nsys.exit(3)\n')
        result = self.hook('claude', 'notice', {'session_id': 's'})
        self.assertEqual(result.returncode, 0)
        self.assertIn('no notification was delivered', result.stderr)

    def test_tags_name_their_tool_and_are_never_all_digits(self):
        """Termux:API uses --id as the Android tag: a tag that is all digits could
        replace another script's numeric notification. Every tag names its tool."""
        for prefix in (None, 'mine-', '931', ''):
            with self.subTest(prefix=prefix):
                self.log.unlink(missing_ok=True)
                env = {} if prefix is None else {'AGENT_NOTIFY_ID_PREFIX': prefix}
                for tool in ('claude', 'codex', 'antigravity', 'cursor'):
                    self.hook(tool, 'notice', {'session_id': 's', 'conversationId': 's'}, **env)
                self.hook('claude', 'notice', {'session_id': 's'}, GROK_HOOK_EVENT='notification', **env)
                ids = [self.option(argv, '--id') for argv in self.sent()]
                expected = 'agent-notify-' if prefix is None else prefix
                self.assertEqual(len(ids), 5)
                for tag, tool in zip(ids, ('claude', 'codex', 'antigravity', 'cursor', 'grok')):
                    self.assertRegex(tag, rf'\A{re.escape(expected)}{tool}-[0-9a-f]{{8}}\Z')
                    self.assertFalse(tag.isdigit())
                self.assertEqual(len(set(ids)), 5)

    def test_sessions_alike_in_16_bits_get_their_own_tags(self):
        """Concurrent sessions of one tool must not replace each other's notifications."""
        crc = lambda session: zlib.crc32(f'claude:{session}'.encode())
        self.assertEqual(crc('s48') & 0xFFFF, crc('s302') & 0xFFFF)  # Probe: they collide in 16 bits.
        for session in ('s48', 's302'):
            self.hook('claude', 'notice', {'session_id': session})
        first, second = (self.option(argv, '--id') for argv in self.sent())
        self.assertNotEqual(first, second)

    def test_redact_sends_what_happened_without_its_text(self):
        payload = {'session_id': 's', 'cwd': '/src/secret-client'}
        waits = [('codex', 'question', {**payload, 'tool_name': 'request_user_input',
                                         'tool_input': {'questions': [{'question': 'Push to prod?'}]}}),
                 ('codex', 'permission', {**payload, 'tool_name': 'Bash', 'tool_input': {'command': 'curl -H token'}}),
                 ('claude', 'notice', {**payload, 'notification_type': 'elicitation_dialog', 'message': 'MCP asks x'}),
                 ('claude', 'turn-end', {**payload, 'hook_event_name': 'StopFailure', 'error': 'rate_limit',
                                         'error_details': 'account 42 over quota'}),
                 ('claude', 'turn-end', {**payload, 'last_assistant_message': 'The password is hunter2'})]
        for redact in ('0', '1'):
            self.log.unlink(missing_ok=True)
            for tool, event, data in waits:
                self.hook(tool, event, data, AGENT_NOTIFY_REDACT=redact, AGENT_NOTIFY_MIN_SECONDS='0',
                          AGENT_NOTIFY_SETTLE_SECONDS='0', AGENT_NOTIFY_DETACH='0')
            sent = [(self.option(a, '--title'), self.option(a, '--content')) for a in self.sent()]
            texts = ' '.join(title + ' ' + content for title, content in sent)
            secrets = ('Push to prod', 'curl', 'MCP asks', 'account 42', 'hunter2', 'secret-client')
            if redact == '0':  # Probe: without the switch every secret is shown.
                self.assertTrue(all(secret in texts for secret in secrets), texts)
                continue
            self.assertFalse([secret for secret in secrets if secret in texts], texts)
            self.assertEqual([content for _, content in sent],
                             ['Has a question', 'Needs approval', 'Waiting for you', 'See the session.', 'Turn finished'])
            self.assertEqual(sent[3][0], 'Claude stopped with an error')

    def test_redacted_codex_review_keeps_its_title_and_drops_its_findings(self):
        self.codex_notify(self.review_payload([{'title': '[P1] Leaks the key'}], 'patch is incorrect'),
                          AGENT_NOTIFY_REDACT='1')
        [argv] = self.sent()
        self.assertEqual(self.option(argv, '--title'), 'Codex review finished')
        self.assertEqual(self.option(argv, '--content'), 'Turn finished')


class Cursor(HookHome):
    """Payloads and transcript lines as Cursor CLI 2026.12.23-045d656 sent them (captured live)."""
    ABORTED = {'type': 'turn_ended', 'status': 'aborted', 'error': 'User aborted/interrupted manually.'}

    def payload(self, generation='g1', transcript=None, **more):
        return {'conversation_id': 'c1', 'session_id': 'c1', 'generation_id': generation, 'model': 'm',
                'cursor_version': '2026.12.23-045d656', 'workspace_roots': ['/src/my-project'],
                'transcript_path': transcript, **more}

    def stop(self, status='completed', generation='g1', transcript=None, **env):
        result = self.hook('cursor', 'turn-end', self.payload(
            generation, transcript, hook_event_name='stop', status=status, loop_count=0), **env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '{}\n', ''))

    def start(self, seconds, generation='g1'):
        """A prompt submitted that many seconds ago, timed under its own generation only."""
        before = set(self.markers().glob('*.start'))
        result = self.hook('cursor', 'turn-start', self.payload(generation, prompt='p', attachments=[]))
        self.assertEqual((result.returncode, result.stdout), (0, '{}\n'))
        marker = self.markers() / f'{zlib.crc32(f"cursor:{generation}".encode()):08x}.start'
        self.assertEqual(set(self.markers().glob('*.start')) - before, {marker})
        marker.write_text(str(time.time() - seconds))
        return marker

    def markers(self):
        return self.home / '.local/state/agent-notify'

    def line(self, role, *parts):
        return {'role': role, 'message': {'content': [
            {'type': 'text', 'text': part} if isinstance(part, str) else part for part in parts]}}

    def transcript(self, *entries):
        path = self.home / 'transcript.jsonl'
        path.write_text(''.join((entry if isinstance(entry, str) else json.dumps(entry)) + '\n' for entry in entries))
        return str(path)

    def shown(self):
        return [(self.option(a, '--title'), self.option(a, '--content'), self.option(a, '--priority')) for a in self.sent()]

    def test_finished_turn_reports_only_project_and_duration(self):
        """Cursor writes the answer and its hidden reasoning as one text, or reasoning alone."""
        tool = {'type': 'tool_use', 'name': 'Shell', 'input': {}}
        mixed = self.line('assistant', 'All tests pass.\n\nThe user wants tests. Hidden.')
        for generation, *entries in [('mixed', mixed), ('reasoning', self.line('assistant', 'Hidden plan.', tool)),
                                     ('ended', mixed, {'type': 'turn_ended', 'status': 'success'})]:
            with self.subTest(generation):
                self.log.unlink(missing_ok=True)
                marker = self.start(240, generation)
                self.stop('completed', generation, self.transcript(self.line('user', 'q'), *entries))
                self.assertEqual(self.shown(), [('Cursor finished · my-project', 'after 4m', 'default')])
                self.assertEqual(self.option(self.sent()[0], '--group'), 'agent-cursor')
                self.assertFalse(marker.exists())
        self.start(5)
        self.stop()  # Short: quiet.
        self.assertEqual(len(self.sent()), 1)

    def test_silenced_stop_neither_reads_nor_waits(self):
        """AGENT_NOTIFY=0 still ends the timer and records a cancel for a later stop."""
        hook = runpy.run_path(str(NOTIFY), run_name='silence_probe')

        def stop(status, notify):
            marker = self.start(240)
            calls = {name: mock.Mock(return_value=value)
                     for name, value in (('last_entry', {}), ('appears', False), ('send', True))}
            with mock.patch.dict(os.environ, {**self.env, 'AGENT_NOTIFY': notify}, clear=True), \
                    mock.patch.dict(hook['main'].__globals__, calls):
                hook['main'](['x', 'cursor', 'turn-end'], self.payload(transcript='/t', status=status))
            self.assertFalse(marker.exists())
            return [name for name, call in calls.items() if call.called]
        self.assertEqual(stop('error', '1'), ['last_entry', 'appears', 'send'])  # Probe: these are the calls.
        self.assertEqual(stop('error', '0'), [])
        self.assertEqual(stop('completed', '0'), [])
        self.assertEqual(list(self.markers().glob('*.aborted')), [])
        self.assertEqual(stop('aborted', '0'), [])
        self.assertEqual(len(list(self.markers().glob('*.aborted'))), 1)
        self.stop('error')  # Switched on in between: known as a cancel.
        self.stop('error', 'g2', AGENT_NOTIFY='0')
        self.assertEqual(self.sent(), [])

    def test_queued_prompt_keeps_both_timers(self):
        self.start(250, 'g1')
        queued = self.start(130, 'g2')  # Sent while g1 runs.
        since = queued.read_text()
        self.stop(generation='g1')
        self.assertEqual([content for _, content, _ in self.shown()], ['after 4m'])
        self.assertEqual(queued.read_text(), since)
        self.stop(generation='g2')
        self.assertEqual([content for _, content, _ in self.shown()], ['after 4m', 'after 2m'])
        first, second = (self.option(argv, '--id') for argv in self.sent())
        self.assertEqual(first, second)  # One conversation, one notification.

    def test_cancel_sends_two_stops_and_stays_quiet(self):
        prompt = self.line('user', 'q')
        for generation, statuses, entries in [
                ('usual', ('aborted', 'error'), [prompt, self.ABORTED]),
                ('reversed', ('error', 'aborted'), [prompt, self.ABORTED]),  # Only the transcript tells.
                ('unfinished', ('aborted', 'error', 'error'), [prompt]),
                ('clipped', ('aborted', 'error'), [prompt, '{"type":"turn_en']),
                ('no transcript', ('aborted', 'error', 'aborted', 'error'), None)]:
            with self.subTest(generation):
                path = self.transcript(*entries) if entries else None
                marker = self.start(600, generation)
                for status in statuses:
                    self.stop(status, generation, path)
                    self.assertFalse(marker.exists())
                    self.assertEqual(self.sent(), [])
        self.stop('error', 'next')  # Same session, no transcript: a failure of its own.
        self.assertEqual([title for title, _, _ in self.shown()], ['Cursor stopped with an error · my-project'])

    def test_cancel_without_a_generation_does_not_silence_the_session(self):
        self.stop('aborted', None)
        self.stop('error', None, self.transcript(self.ABORTED))
        self.assertEqual(self.sent(), [])
        self.stop('error', None)
        self.assertEqual([content for _, content, _ in self.shown()], ['See the session.'])

    def test_any_later_stop_of_a_cancelled_turn_stays_quiet(self):
        self.stop('aborted')
        self.start(240)  # As if the first stop had not removed it yet.
        self.stop('completed')
        self.assertEqual(self.sent(), [])

    def test_failure_waits_for_a_slower_cancel(self):
        """The two stops run side by side, and the transcript may not tell."""
        hook = runpy.run_path(str(NOTIFY), run_name='cancel_probe')
        marker, clock = self.home / 'g1.aborted', [0.0]

        def outcome(sleep, generation=marker, *entries):
            marker.unlink(missing_ok=True)
            data = {'status': 'error', 'transcript_path': self.transcript(self.line('user', 'q'), *entries)}
            with mock.patch('time.sleep', side_effect=sleep) as slept, mock.patch('time.monotonic', lambda: clock[0]):
                result, failed = hook['cursor_outcome'](data, generation)
            return result.get('terminationReason'), failed, slept.called

        def tick(seconds):
            clock[0] += seconds
        self.assertEqual(outcome(lambda _: marker.touch()), ('USER_CANCELED', False, True))
        self.assertEqual(outcome(tick), (None, True, True))
        self.assertAlmostEqual(clock[0], hook['CANCEL_WAIT'], delta=0.1)
        # Nothing to wait for: the transcript tells, or no marker can come.
        self.assertEqual(outcome(tick, marker, {'type': 'turn_ended', 'status': 'error'}), (None, True, False))
        self.assertEqual(outcome(tick, marker, self.ABORTED), ('USER_CANCELED', False, False))
        self.assertEqual(outcome(tick, None), (None, True, False))

    def test_turn_without_a_prompt_reports_only_a_failure(self):
        """`!command`, /summarize or another stop hook's follow-up: a new generation, never started."""
        reply = self.transcript(self.line('assistant', 'Done.'))
        self.stop(transcript=reply)
        self.stop(transcript=reply, AGENT_NOTIFY_MIN_SECONDS='0')
        self.hook('cursor', 'turn-end', self.payload('g2', reply, status='completed', loop_count=1))
        self.assertEqual(self.sent(), [])
        self.stop('error', transcript=self.transcript({'type': 'turn_ended', 'status': 'error', 'error': 'Overloaded'}))
        self.assertEqual(self.shown(), [('Cursor stopped with an error · my-project', 'Overloaded', 'high')])

    def test_failed_turn_alerts_at_once(self):
        failed = {'type': 'turn_ended', 'status': 'error', 'error': 'Rate limit reached'}
        no_text = 'See the session.'
        self.start(2)
        # Without a generation there is no cancel marker to wait for.
        cases = [('its text', 'g1', self.line('user', 'q'), failed, 'Rate limit reached'),
                 # An earlier cancel or failure is not this turn's.
                 ('after a cancel', None, self.ABORTED, self.line('user', 'q'), no_text),
                 ('after a failure', None, failed, self.line('assistant', 'Working.'), no_text),
                 ('clipped line', None, self.ABORTED, '{"type":"turn_en', no_text)]
        for label, generation, *entries, content in cases:
            with self.subTest(label):
                self.log.unlink(missing_ok=True)
                self.stop('error', generation, self.transcript(*entries))
                self.assertEqual(self.shown(), [('Cursor stopped with an error · my-project', content, 'high')])
        for transcript in (None, str(self.home / 'missing.jsonl'), 0, str(self.home)):
            with self.subTest(transcript=transcript):
                self.log.unlink(missing_ok=True)
                self.stop('error', None, transcript)
                self.assertEqual([content for _, content, _ in self.shown()], [no_text])

    def test_only_the_end_of_a_long_transcript_is_read(self):
        window = runpy.run_path(str(NOTIFY), run_name='window_probe')['TRANSCRIPT_WINDOW']
        failed = {'type': 'turn_ended', 'status': 'error', 'error': 'Overloaded'}
        for label, entries, content in [('early lines', [{'pad': 'x' * window}, failed], 'Overloaded'),
                                        ('one long line', [{**failed, 'pad': 'x' * window}], 'See the session.')]:
            with self.subTest(label):
                self.log.unlink(missing_ok=True)
                self.stop('error', None, self.transcript(*entries))
                self.assertEqual([content for _, content, _ in self.shown()], [content])

    def test_claude_hooks_run_by_cursor_leave_the_turn_to_its_own(self):
        """Cursor runs ~/.claude/settings.json's hooks beside the ones in its own file."""
        state = self.markers()
        state.mkdir(parents=True)
        for event in ('session-start', 'turn-start', 'turn-end', 'question', 'notice'):
            for env in ({}, {'GROK_HOOK_EVENT': 'x'}):
                result = self.hook('claude', event, self.payload(status='completed', source='startup'), **env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '{}\n', ''))
        self.assertEqual((self.sent(), list(state.iterdir())), ([], []))
        # A Claude started from a Cursor hook inherits the variable, not the payload.
        result = self.hook('claude', 'turn-end', {'session_id': 's', 'cwd': '/p'}, CURSOR_VERSION='2026.12.23')
        self.assertEqual(result.stdout, '')
        self.assertEqual([title for title, _, _ in self.shown()], ['Claude finished · p'])

    def test_reply_is_an_object_whatever_happens(self):
        for event in ('turn-start', 'turn-end'):
            for data in ('not json', '', '[]', self.payload(status='completed', workspace_roots=3)):
                with self.subTest(event=event, data=data):
                    result = self.hook('cursor', event, data, AGENT_NOTIFY='0')
                    self.assertEqual((result.returncode, result.stdout), (0, '{}\n'))
        self.assertEqual(self.sent(), [])

    def test_redaction_and_mac_delivery(self):
        reply = self.transcript(self.line('assistant', 'hunter2'))
        self.start(60)
        self.stop(transcript=reply, AGENT_NOTIFY_REDACT='1')
        failed = self.transcript({'type': 'turn_ended', 'status': 'error', 'error': 'account 42'})
        self.stop('error', transcript=failed, AGENT_NOTIFY_REDACT='1')
        self.assertEqual([shown[:2] for shown in self.shown()],
                         [('Cursor finished', 'after 1m'), ('Cursor stopped with an error', 'See the session.')])
        self.log.unlink()
        self.stub('osascript')
        self.stop('error', transcript=failed, AGENT_NOTIFY_BACKEND='osascript')
        self.start(60)
        self.stop(transcript=self.transcript(self.line('assistant', 'Done.')), AGENT_NOTIFY_BACKEND='osascript')
        error, done = self.sent()
        self.assertEqual(error[-2:], ['Cursor stopped with an error · my-project', 'account 42'])
        self.assertEqual(done[-2:], ['Cursor finished · my-project', 'after 1m'])
        self.assertIn('sound name "Glass"', error[1])
        self.assertNotIn('sound name', done[1])


class Delivery(unittest.TestCase):
    """The delivery path loaded in-process: what runs only when something is sent."""

    def run_hook(self, event, home, stdin='{"session_id": "s"}', path=NOTIFY, cwd=None, backend='termux', tool='claude'):
        """Runs the hook as __main__ in a fresh interpreter; prints whether subprocess was loaded."""
        code = ('import io, runpy, sys\n'
                'sys.argv = [sys.argv[1], ' + repr(tool) + ', sys.argv[2]]\n'
                'sys.stdin = io.StringIO(' + repr(stdin) + ')\n'
                'try:\n    runpy.run_path(sys.argv[0], run_name="__main__")\n'
                'except SystemExit:\n    pass\n'
                'print("subprocess" in sys.modules, file=sys.stderr)\n')
        bin_dir = Path(home) / 'bin'
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / ('osascript' if backend == 'osascript' else 'termux-notification')
        stub.write_text(f'#!{sys.executable}\n')
        stub.chmod(0o755)
        result = subprocess.run([sys.executable, '-B', '-I', '-c', code, str(path), event],
                                env={'HOME': str(home), 'PATH': str(bin_dir),
                                     'AGENT_NOTIFY_BACKEND': backend}, cwd=cwd,
                                capture_output=True, text=True, timeout=20)
        return result.stderr.strip().splitlines()[-1]

    def test_process_support_is_loaded_only_to_deliver(self):
        """turn-start runs on every Antigravity model call: it must stay cheap."""
        with tempfile.TemporaryDirectory() as home:
            for backend in ('termux', 'osascript'):
                self.assertEqual(self.run_hook('turn-start', home, backend=backend), 'False')
                self.assertEqual(self.run_hook('notice', home, backend=backend), 'True')
            self.assertEqual(self.run_hook('turn-start', home, tool='cursor'), 'False')
            self.assertEqual(self.run_hook('turn-end', home, tool='cursor'), 'False')  # Short.
            for payload in ({'fullyIdle': False}, {'fullyIdle': True, 'rootConversationId': 'root'}):  # Quiet stops.
                stdin = json.dumps({'conversationId': 'c', **payload})
                self.assertEqual(self.run_hook('turn-end', home, stdin, tool='antigravity'), 'False')

    def test_isolated_startup_from_symlink_and_another_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / 'agent-notify.py'
            entry.symlink_to(NOTIFY)
            self.assertEqual(self.run_hook('notice', directory, path=entry, cwd=directory), 'True')
            code = ('import runpy, sys; m = runpy.run_path(sys.argv[1], run_name="import_probe"); '
                    'assert m["bounded"]([sys.executable, "-c", "pass"]); '
                    'assert not m["bounded"]([sys.executable, "-c", "raise SystemExit(3)"])')
            subprocess.run([sys.executable, '-B', '-I', '-c', code, str(entry)], cwd=directory,
                           capture_output=True, text=True, timeout=20, check=True)

    def test_ignored_hangup_stays_ignored_and_handlers_come_back(self):
        bounded = runpy.run_path(str(NOTIFY), run_name='delivery_probe')['bounded']
        hangup = [sys.executable, '-c', 'import os, signal; os.kill(os.getppid(), signal.SIGHUP)']
        self.addCleanup(signal.signal, signal.SIGHUP, signal.getsignal(signal.SIGHUP))
        for handler in (signal.SIG_IGN, signal.SIG_DFL):
            signal.signal(signal.SIGHUP, handler)
            if handler == signal.SIG_IGN:
                self.assertTrue(bounded(hangup))
            else:  # Probe: the same signal cancels a hook that does not ignore it.
                with self.assertRaisesRegex(Exception, 'SIGHUP'):
                    bounded(hangup)
            self.assertEqual(signal.getsignal(signal.SIGHUP), handler)

    def test_a_signal_outside_the_wait_leaves_no_client(self):
        """Before Popen has returned, and again while the first signal is cleaned up."""
        start, kill = subprocess.Popen, os.killpg
        clients = []

        def signalled_start(*args, **kwargs):
            clients.append(start(*args, **kwargs))
            os.kill(os.getpid(), signal.SIGTERM)
            return clients[-1]

        def signalled_kill(pgid, signum):
            os.kill(os.getpid(), signal.SIGHUP)
            kill(pgid, signum)

        bounded = runpy.run_path(str(NOTIFY), run_name='delivery_probe')['bounded']
        before = [signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)]
        with mock.patch.object(subprocess, 'Popen', signalled_start), \
                mock.patch.object(os, 'killpg', signalled_kill), self.assertRaisesRegex(Exception, 'SIGTERM'):
            bounded([sys.executable, '-c', 'import time; time.sleep(30)'])
        client, = clients
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        self.assertEqual(client.poll(), -signal.SIGKILL)
        self.assertEqual([signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)], before)

    def test_a_client_that_does_not_die_does_not_hold_the_hook(self):
        bounded = runpy.run_path(str(NOTIFY), run_name='delivery_probe')['bounded']
        start = subprocess.Popen
        clients = []
        with mock.patch.dict(bounded.__globals__, NOTIFY_TIMEOUT=0.1), \
                mock.patch.object(subprocess, 'Popen', lambda *a, **k: clients.append(start(*a, **k)) or clients[-1]), \
                mock.patch.object(os, 'killpg', side_effect=PermissionError):
            self.assertFalse(bounded([sys.executable, '-c', 'import time; time.sleep(30)']))
        client, = clients
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        self.assertIsNone(client.poll())  # Probe: it was still running when the hook gave up.

    def test_client_left_by_a_finished_notifier_is_killed(self):
        bounded = runpy.run_path(str(NOTIFY), run_name='delivery_probe')['bounded']
        with tempfile.TemporaryDirectory() as directory:
            pid = Path(directory) / 'pid'
            code = ('import subprocess, sys; from pathlib import Path; '
                    'p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]); '
                    'Path(sys.argv[1]).write_text(str(p.pid))')
            self.assertTrue(bounded([sys.executable, '-c', code, str(pid)]))
            for _ in range(50):  # SIGKILL is not instant.
                if not alive(int(pid.read_text())):
                    break
                time.sleep(0.02)
            self.assertFalse(alive(int(pid.read_text())))


class Installer(Home):
    def setUp(self):
        super().setUp()
        for d in ('.claude', '.codex', '.gemini/config', '.grok', '.cursor'):
            (self.home / d).mkdir(parents=True)
        self.claude = self.home / '.claude/settings.json'
        self.codex = self.home / '.codex/hooks.json'
        self.antigravity = self.home / '.gemini/config/hooks.json'
        self.codex_config = self.home / '.codex/config.toml'
        self.cursor = self.home / '.cursor/hooks.json'
        # A private copy of the checkout, so the commands it writes name a path of
        # this test's own. Backups go to the test HOME's state directory.
        repo = self.home / 'repo'
        repo.mkdir()
        for name in ('agent-notify.py', 'install-hooks.py'):
            shutil.copy2(ROOT / name, repo / name)
        shutil.copytree(ROOT / 'lib', repo / 'lib', ignore=shutil.ignore_patterns('__pycache__'))
        self.installer = repo / 'install-hooks.py'
        self.script = repo / 'agent-notify.py'
        self.backups = self.home / '.local/state/agent-notify/backups'

    def backed_up(self, pattern='notify-*'):
        return list(self.backups.glob(pattern)) if self.backups.exists() else []

    def install(self, *args):
        return subprocess.run([sys.executable, '-I', str(self.installer), *args], env=self.env,
                              capture_output=True, text=True, timeout=20)

    def commands(self, config, event):
        return [h['command'] for g in config['hooks'][event] for h in g['hooks']]

    def test_fresh_install_wires_every_harness(self):
        self.assertEqual(self.install().returncode, 0)
        claude = json.loads(self.claude.read_text())
        self.assertEqual(sorted(claude['hooks']), ['Notification', 'PreToolUse', 'SessionStart', 'Stop', 'StopFailure',
                                                   'UserPromptSubmit'])
        self.assertEqual(claude['hooks']['SessionStart'][0]['matcher'], 'startup|resume')
        self.assertTrue(self.commands(claude, 'SessionStart')[0].endswith(' claude session-start'))
        self.assertTrue(self.commands(claude, 'StopFailure')[0].endswith(' claude turn-end'))
        self.assertEqual(claude['hooks']['Notification'][0]['matcher'], 'permission_prompt|elicitation_dialog')
        codex = json.loads(self.codex.read_text())
        self.assertEqual(sorted(codex['hooks']), ['PermissionRequest', 'PreToolUse', 'Stop', 'UserPromptSubmit'])
        self.assertEqual(codex['hooks']['PreToolUse'][0]['matcher'], 'request_user_input')
        ag = json.loads(self.antigravity.read_text())['agent-notify']
        self.assertEqual(sorted(ag), ['PreInvocation', 'PreToolUse', 'Stop'])
        self.assertEqual(ag['PreToolUse'][0]['matcher'], 'ask_question')
        self.assertTrue(ag['Stop'][0]['command'].endswith('antigravity turn-end'))
        self.assertEqual(self.claude.stat().st_mode & 0o777, 0o600)
        # Grok runs the Claude file, so its question tool is matched there.
        self.assertEqual(claude['hooks']['PreToolUse'][0]['matcher'], 'AskUserQuestion|ask_user_question')
        # No Grok hook file: consensus refuses a Grok turn while one is enabled.
        self.assertEqual(list((self.home / '.grok').iterdir()), [])

    def test_rewrite_keeps_indentation_and_text(self):
        """A changed settings file keeps its indentation, and its text is not turned
        into \\u escapes, unless it cannot be UTF-8 (an escaped lone surrogate)."""
        for label, value, written in [('unicode', 'Grüße 😀', '"Grüße 😀"'),
                                      ('lone surrogate', '\ud800', r'"\ud800"')]:
            with self.subTest(label):
                self.claude.write_text('{\n    "greeting": ' + json.dumps(value) + '\n}\n', encoding='utf-8')
                self.assertEqual(self.install().returncode, 0)
                text = self.claude.read_text(encoding='utf-8')
                self.assertIn('\n    "greeting": ' + written + ',\n', text)
                self.assertIn('\n    "hooks": {\n        "SessionStart": [\n', text)
                self.assertEqual(json.loads(text)['greeting'], value)

    def test_standalone_grok_install_without_claude(self):
        for detected in ('neither', 'directory', 'executable', 'custom-claude-dir'):
            with self.subTest(detected=detected):
                home = self.home / detected
                home.mkdir()
                self.env['HOME'] = str(home)
                grok = home / '.grok'
                settings = home / '.claude/settings.json'
                # Claude's own setting: Grok alone still reads ~/.claude.
                custom = home / 'custom-claude'
                if detected == 'custom-claude-dir':
                    self.env['CLAUDE_CONFIG_DIR'] = str(custom)
                if detected in ('directory', 'custom-claude-dir'):
                    grok.mkdir()
                elif detected == 'executable':
                    self.stub('grok')
                self.install('--remove').check_returncode()
                self.assertFalse(settings.parent.exists())
                self.install().check_returncode()
                if detected == 'neither':
                    self.assertFalse(settings.parent.exists())
                    continue
                self.assertTrue(settings.is_file())
                config = json.loads(settings.read_text())
                self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
                self.assertTrue(self.commands(config, 'StopFailure')[0].endswith(' claude turn-end'))
                self.assertIn('ask_user_question', config['hooks']['PreToolUse'][0]['matcher'])
                self.install().check_returncode()
                self.assertEqual(json.loads(settings.read_text()), config)
                self.install('--remove').check_returncode()
                self.assertEqual(json.loads(settings.read_text()), {})
                self.assertEqual(grok.exists(), detected in ('directory', 'custom-claude-dir'))
                self.assertEqual(list(grok.glob('*')), [])
                self.assertFalse(custom.exists())
                self.env.pop('CLAUDE_CONFIG_DIR', None)

    def test_both_claude_and_grok_with_custom_claude_dir_wires_and_removes_both(self):
        # Claude follows CLAUDE_CONFIG_DIR; Grok scans only ~/.claude/settings.json.
        self.assertNotIn('notify: grok', self.install().stdout)  # One file in the default layout.
        self.install('--remove').check_returncode()
        self.claude.unlink()
        custom = self.home / 'custom-claude'
        custom.mkdir()
        self.env['CLAUDE_CONFIG_DIR'] = str(custom)
        result = self.install()
        result.check_returncode()
        self.assertIn(f'notify: grok wired into {self.claude}', result.stdout)
        wired = {}
        for settings in (custom / 'settings.json', self.claude):
            wired[settings] = json.loads(settings.read_text())
            self.assertTrue(self.commands(wired[settings], 'StopFailure')[0].endswith(' claude turn-end'))
        self.install().check_returncode()
        self.assertEqual({path: json.loads(path.read_text()) for path in wired}, wired)
        self.install('--remove').check_returncode()
        self.assertEqual([json.loads(path.read_text()) for path in wired], [{}, {}])

    def test_removal_after_grok_disappears(self):
        custom = self.home / 'custom'
        self.env['CLAUDE_CONFIG_DIR'] = str(custom)
        for standalone in (True, False):
            with self.subTest(standalone=standalone):
                if not standalone:
                    custom.mkdir()
                grok = self.home / '.grok'
                grok.mkdir(exist_ok=True)
                self.install().check_returncode()
                self.assertIn('agent-notify.py', self.claude.read_text())
                grok.rmdir()
                self.install('--remove').check_returncode()
                self.assertEqual(json.loads(self.claude.read_text()), {})
                if not standalone:
                    self.assertEqual(json.loads((custom / 'settings.json').read_text()), {})
        self.claude.write_text('{"model":"opus"}')
        before = self.backed_up()
        self.install('--remove').check_returncode()
        self.assertEqual(self.claude.read_text(), '{"model":"opus"}')
        self.assertEqual(self.backed_up(), before)

    def test_first_install_with_only_agy_on_path(self):
        self.antigravity.parent.rmdir()
        self.stub('agy')
        self.install('--remove').check_returncode()
        self.assertFalse(self.antigravity.parent.exists())
        self.install().check_returncode()
        self.assertIn('agent-notify', json.loads(self.antigravity.read_text()))
        self.assertEqual(self.antigravity.stat().st_mode & 0o777, 0o600)
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.antigravity.read_text()), {})

    def test_generated_command_actually_notifies(self):
        """Verify the generator, not just its output: run what it wrote."""
        self.stub('termux-notification')
        self.install()
        claude = json.loads(self.claude.read_text())
        [command] = self.commands(claude, 'Notification')
        env = {**self.env, 'PATH': f'{self.bin}:{Path(sys.executable).parent}'}
        subprocess.run([shutil.which('sh'), '-c', command], input=json.dumps({'session_id': 's', 'message': 'probe'}),
                       env=env, text=True, timeout=20, check=True)
        self.assertEqual(len(self.sent()), 1)

    def test_generated_command_run_by_grok_is_named_grok(self):
        """The Claude file's command, started by Grok's hook runner."""
        self.stub('termux-notification')
        self.install()
        [command] = self.commands(json.loads(self.claude.read_text()), 'Notification')
        env = {**self.env, 'PATH': f'{self.bin}:{Path(sys.executable).parent}', 'GROK_HOOK_EVENT': 'notification'}
        subprocess.run([shutil.which('sh'), '-c', command], input=json.dumps({'session_id': 's', 'message': 'probe'}),
                       env=env, text=True, timeout=20, check=True)
        [argv] = self.sent()
        self.assertEqual(argv[argv.index('--title') + 1], 'Grok needs you')

    def test_cursor_gets_a_file_it_accepts(self):
        """Cursor ignores the whole file without a version, or with a group in it."""
        self.install().check_returncode()
        command = f'python3 -I {self.script} cursor'
        ours = {'beforeSubmitPrompt': {'type': 'command', 'command': f'{command} turn-start', 'timeout': 10},
                'stop': {'type': 'command', 'command': f'{command} turn-end', 'timeout': 10, 'loop_limit': None}}
        self.assertEqual(json.loads(self.cursor.read_text()),
                         {'version': 1, 'hooks': {event: [entry] for event, entry in ours.items()}})
        self.assertEqual(self.cursor.stat().st_mode & 0o777, 0o600)
        self.assertIn('cursor wired into', self.install().stdout)
        self.assertEqual(self.backed_up('notify-cursor-*'), [])
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.cursor.read_text()), {'version': 1, 'hooks': {}})
        # Foreign entries stay, and a moved checkout's are replaced, on any event.
        old = {'command': 'python3 -I /old/agent-notify.py cursor turn-end'}
        foreign = {'command': 'say-done', 'loop_limit': 2}
        prompt = {'type': 'prompt', 'prompt': 'Safe?'}
        self.cursor.write_text(json.dumps({'version': 2, 'extra': True, 'hooks': {
            'stop': [old, foreign], 'preToolUse': [prompt], 'sessionEnd': [old]}}))
        self.install().check_returncode()
        self.assertEqual(json.loads(self.cursor.read_text()), {'version': 2, 'extra': True, 'hooks': {
            'stop': [foreign, ours['stop']], 'preToolUse': [prompt], 'beforeSubmitPrompt': [ours['beforeSubmitPrompt']]}})
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.cursor.read_text()), {
            'version': 2, 'extra': True, 'hooks': {'stop': [foreign], 'preToolUse': [prompt]}})

    def test_cursor_file_it_would_ignore_is_refused_and_untouched(self):
        entry = {'command': 'say-done'}
        for original in ('// mine\n{"version": 1, "hooks": {}}', json.dumps({'hooks': {'stop': [entry]}}),
                         *(json.dumps({'version': version, 'hooks': {}}) for version in (0, True, '1', 1.5, None)),
                         json.dumps({'version': 1, 'hooks': {'stop': [{'hooks': [entry]}]}}),
                         *('{"version": %s, "hooks": {}}' % version for version in ('-1', '1e500', '1e-1', '1' + '0' * 400)),
                         json.dumps({'version': 1, 'hooks': []}), '{"version": 1, "version": 1}'):
            with self.subTest(original=original):
                self.cursor.write_text(original)
                result = self.install()
                self.assertEqual(result.returncode, 1)
                self.assertIn('cursor NOT wired into', result.stderr)
                self.assertEqual(self.cursor.read_text(), original)
                self.assertEqual(self.backed_up('notify-cursor-*'), [])
        # Taking ours out switches nothing on, so it needs no version.
        self.cursor.write_text(json.dumps({'hooks': {'stop': [
            entry, {'command': 'python3 -I /old/agent-notify.py cursor turn-end'}]}}))
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.cursor.read_text()), {'hooks': {'stop': [entry]}})

    def test_cursor_versions_that_javascript_calls_integers_are_kept(self):
        for version in ('1.0', '2.0', '1e0', '1E2'):
            with self.subTest(version):
                self.cursor.write_text('{"version": %s, "hooks": {"stop": [{"command": "x", "loop_limit": 2.0}]}}' % version)
                self.assertIn('cursor wired into', self.install().stdout)
                installed = self.cursor.read_text()
                self.assertIn(f'"version": {float(version)},', installed)
                self.assertIn('(unchanged)', next(line for line in self.install().stdout.splitlines() if ' cursor ' in line))
                self.install('--remove').check_returncode()
                self.assertIn(f'"version": {float(version)},', self.cursor.read_text())

    def test_only_active_cursor_commands_are_ours(self):
        """Cursor ignores the "command" of a prompt hook and the "hooks" of any entry."""
        stale = {'command': 'python3 -I /old/agent-notify.py cursor turn-end'}
        kept = [{'type': 'prompt', 'prompt': 'Safe?', 'model': 'm', 'timeout': 5, **stale},
                {'command': 'say-done', 'hooks': [stale]}, {'type': 'prompt', 'prompt': 'Done?', 'hooks': []}]
        events = ('stop', 'beforeSubmitPrompt', 'preToolUse')
        self.cursor.write_text(json.dumps({'version': 1, 'hooks': {
            event: [stale, *kept, {'type': 'command', **stale}] for event in events}}))
        for _ in range(2):
            self.assertIn('cursor wired into', self.install().stdout)
            hooks = json.loads(self.cursor.read_text())['hooks']
            self.assertEqual([hooks[event][:3] for event in events], [kept] * 3)
            self.assertEqual([len(hooks[event]) for event in events], [4, 4, 3])
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.cursor.read_text())['hooks'], dict.fromkeys(events, kept))

    # Checked against the validator of Cursor CLI 2026.12.23-045d656, run on its own.
    CURSOR_REJECTS = [
        ('timeout', {'timeout': 0}), ('timeout', {'timeout': '5'}), ('timeout', {'timeout': None}),
        ('timeout', {'timeout': True}), ('loop_limit', {'loop_limit': 0}), ('loop_limit', {'loop_limit': 1.5}),
        ('loop_limit', {'loop_limit': True}), ('failClosed', {'failClosed': None}), ('matcher', {'matcher': None}),
        ('type', {'type': 'http'}), ('type', {'type': None}), ('command', {'command': 3}),
        ('prompt', {'type': 'prompt'}), ('prompt', {'type': 'prompt', 'prompt': ' '}),
        ('model', {'type': 'prompt', 'prompt': 'p', 'model': ''})]
    CURSOR_ACCEPTS = [
        {'timeout': 0.5}, {'loop_limit': None}, {'loop_limit': 2.0}, {'failClosed': False}, {'matcher': ''},
        {'matcher': 'Shell'}, {'command': ''}, {'model': 3, 'prompt': 4, 'unheard_of': []},
        {'type': 'prompt', 'prompt': 'p', 'command': 7}]

    def test_settings_cursor_rejects_are_reported_and_kept(self):
        def told(*args):
            result = self.install(*args)
            result.check_returncode()
            [line] = [line for line in result.stdout.splitlines() if ' cursor ' in line]
            return line
        good = [{'command': 'x', **fields} for fields in self.CURSOR_ACCEPTS]
        self.cursor.write_text(json.dumps({'version': 1, 'hooks': {'preToolUse': good, 'sessionEnd': []}}))
        self.assertIn('cursor wired into', told())
        bad = [{'command': 'x', **fields} for _, fields in self.CURSOR_REJECTS] + ['x']
        foreign = {'preToolUse': bad, 'sessionEnd': None, 'stop': [{'command': 'x', 'timeout': 0}], 'stopp': None}
        self.cursor.write_text(json.dumps({'version': 1, 'hooks': foreign}))
        fields = [f'preToolUse[{i}].{field}' for i, (field, _) in enumerate(self.CURSOR_REJECTS)]
        named = ', '.join([*fields, f'preToolUse[{len(fields)}]', 'sessionEnd', 'stop[0].timeout'])
        for _ in range(2):  # The rerun changes nothing and still says so.
            line = told()
            self.assertTrue(line.endswith(f"Cursor 2026.12.23 does not know 'stopp' and rejects {named}"), line)
            self.assertNotIn('wired into', line)
            hooks = json.loads(self.cursor.read_text())['hooks']
            self.assertEqual({**hooks, 'stop': hooks['stop'][:1]}, {**foreign, 'beforeSubmitPrompt': mock.ANY})
        self.assertIn('cursor removed from', told('--remove'))
        self.assertEqual(json.loads(self.cursor.read_text())['hooks'], foreign)

    COMMENT_LIKE = ('curl https://example.invalid/a', 'echo /*literal*/', 'ls //*///* /src/repo', 'say \\//x "/*"')

    def read_by_cursor(self):
        """What Cursor 2026.12.23 parses: it strips comments first, also inside strings."""
        text = re.sub(r'//.*', '', self.cursor.read_text())
        return json.loads(re.sub(r'/\*[\s\S]*?\*/', '', text))

    def test_cursor_does_not_take_a_rewritten_command_for_a_comment(self):
        foreign = [{'command': command} for command in self.COMMENT_LIKE]
        config = {'version': 1, 'hooks': {'stop': foreign, 'preToolUse': foreign}}
        self.cursor.write_text(json.dumps(config).replace('/', r'\u002f'))
        self.assertEqual(self.read_by_cursor(), config)  # Probe: it works before we touch it.
        self.install().check_returncode()
        installed = self.cursor.read_text()
        self.assertEqual(self.read_by_cursor(), json.loads(installed))
        self.assertEqual(json.loads(installed)['hooks']['preToolUse'], foreign)
        self.assertEqual(json.loads(installed)['hooks']['stop'][:-1], foreign)
        self.assertIn(str(self.script), installed)  # An ordinary path stays readable.
        self.assertIn('(unchanged)', next(line for line in self.install().stdout.splitlines() if ' cursor ' in line))
        self.assertEqual(self.cursor.read_text(), installed)
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.cursor.read_text()), config)
        self.assertEqual(self.read_by_cursor(), config)
        for opener in ('//', '/*'):
            self.assertNotIn(opener, installed + self.cursor.read_text())
        # A lone glob is no comment to Cursor, so this file worked too.
        glob = {'version': 1, 'hooks': {'stop': [{'command': 'ls /src/*'}]}}
        self.cursor.write_text(json.dumps(glob))
        self.install().check_returncode()
        self.assertEqual(self.read_by_cursor()['hooks']['stop'][0], glob['hooks']['stop'][0])

    def test_cursor_file_with_a_comment_like_string_is_refused(self):
        """Cursor rejects the first and runs `echo ` for the second: escaping either
        would start a command that never ran."""
        self.install().check_returncode()
        wired = json.loads(self.cursor.read_text())
        for command in self.COMMENT_LIKE[:2]:
            for ours in (False, True):
                hooks = {**(wired['hooks'] if ours else {}), 'preToolUse': [{'command': command}]}
                original = json.dumps({'version': 1, 'hooks': hooks}, indent=2)
                for args in ((), ('--remove',)):
                    with self.subTest(command=command, ours=ours, args=args):
                        self.cursor.write_text(original)
                        result = self.install(*args)
                        refused = ours or not args  # Nothing of ours to remove: nothing to refuse.
                        self.assertEqual(result.returncode, int(refused))
                        self.assertEqual(r'write its slashes as \u002f' in result.stderr, refused)
                        self.assertEqual(self.cursor.read_text(), original)

    def test_events_cursor_does_not_know_are_reported(self):
        def told(*args):
            result = self.install(*args)
            result.check_returncode()
            [line] = [line for line in result.stdout.splitlines() if ' cursor ' in line]
            return line
        entry, stale = {'command': 'say-done'}, {'command': 'python3 -I /old/agent-notify.py cursor turn-end'}
        self.cursor.write_text(json.dumps({'version': 1, 'hooks': {'afterFileEdit': [entry], 'onStop': [stale]}}))
        self.assertIn('cursor wired into', told())  # Known, or gone with our old entry.
        self.cursor.write_text(json.dumps({'version': 1, 'hooks': {'stopp': [entry], 'onStop': [stale, entry]}}))
        for _ in range(2):  # The rerun changes nothing and still says so.
            line = told()
            self.assertIn("may ignore the whole file: Cursor 2026.12.23 does not know 'stopp', 'onStop'", line)
            self.assertNotIn('wired into', line)
            hooks = json.loads(self.cursor.read_text())['hooks']
            self.assertEqual((hooks['stopp'], hooks['onStop']), ([entry], [entry]))
            self.assertEqual((len(hooks['stop']), len(hooks['beforeSubmitPrompt'])), (1, 1))
        self.assertIn('cursor removed from', told('--remove'))
        self.assertEqual(json.loads(self.cursor.read_text())['hooks'], {'stopp': [entry], 'onStop': [entry]})

    def test_other_claude_hooks_that_cursor_starts_running_are_named(self):
        def told(*args):
            return [line for line in self.install(*args).stdout.splitlines() if 'make cursor run' in line]
        foreign = [{'hooks': [{'type': 'command', 'command': 'make test'}]}]
        # Ours alone, an empty group, and an event that Cursor runs anyway.
        self.claude.write_text(json.dumps({'hooks': {'Stop': [{'hooks': []}], 'SessionStart': foreign}}))
        self.assertEqual(told(), [])
        config = json.loads(self.claude.read_text())
        config['hooks']['Stop'] += foreign
        self.claude.write_text(json.dumps(config))
        self.cursor.unlink()
        for _ in range(2):  # Also when nothing changes.
            [line] = told()
            self.assertIn('your other Stop hooks', line)
        self.assertEqual(told('--remove'), [])
        self.cursor.write_text(json.dumps({'version': 1, 'hooks': {'stopp': [{'command': 'x'}]}}))
        self.assertEqual(len(told()), 1)  # Beside the unknown event's warning.
        self.claude.write_text('{"hooks": ')
        self.assertEqual(told(), [])
        self.assertIn('stop', json.loads(self.cursor.read_text())['hooks'])

    def test_cursor_is_found_by_its_directory_or_its_command(self):
        self.cursor.parent.rmdir()
        self.assertIn('cursor skipped', self.install().stdout)
        self.stub('cursor-agent')
        self.install('--remove').check_returncode()
        self.assertFalse(self.cursor.parent.exists())
        self.install().check_returncode()
        self.assertTrue(self.cursor.exists())

    def test_generated_cursor_commands_notify_once_beside_claudes(self):
        """What Cursor runs for a turn: its own hooks and the Claude file's."""
        self.stub('termux-notification')
        self.install().check_returncode()
        own = {event: entry['command'] for event, [entry] in json.loads(self.cursor.read_text())['hooks'].items()}
        claude = json.loads(self.claude.read_text())
        (self.bin / 'python3').symlink_to(sys.executable)  # Not its directory: the real am may be there.
        payload = json.dumps({'session_id': 's', 'generation_id': 'g', 'cursor_version': 'v', 'status': 'completed'})
        for command in (own['beforeSubmitPrompt'], *self.commands(claude, 'UserPromptSubmit'),
                        own['stop'], *self.commands(claude, 'Stop')):
            result = subprocess.run([shutil.which('sh'), '-c', command], input=payload, text=True, timeout=20, check=True,
                                    env={**self.env, 'AGENT_NOTIFY_MIN_SECONDS': '0'}, capture_output=True)
            self.assertEqual(result.stdout, '{}\n')
        [argv] = self.sent()
        self.assertEqual(argv[argv.index('--title') + 1], 'Cursor finished')
        self.assertNotIn('--action', argv)

    def test_rerun_is_a_no_op_and_takes_no_backup(self):
        self.install()
        first = self.claude.read_text()
        result = self.install()
        self.assertIn('claude wired into', result.stdout)
        self.assertIn('(unchanged)', result.stdout)
        self.assertEqual(self.claude.read_text(), first)
        self.assertEqual(self.backed_up(), [])

    def test_foreign_hooks_and_settings_survive_install_and_remove(self):
        foreign = {'matcher': '', 'hooks': [{'type': 'command', 'command': 'say-done'}]}
        setup = {'matcher': 'startup', 'hooks': [{'type': 'command', 'command': 'load-context'}]}
        self.claude.write_text(json.dumps({'model': 'opus', 'hooks': {'Stop': [foreign], 'SessionStart': [setup]}}))
        self.antigravity.write_text(json.dumps({'mine': {'Stop': [{'command': 'x'}]}}))
        self.install()
        claude = json.loads(self.claude.read_text())
        self.assertEqual(claude['model'], 'opus')
        self.assertEqual(claude['hooks']['Stop'][0], foreign)
        self.assertEqual(len(claude['hooks']['Stop']), 2)
        self.assertEqual(claude['hooks']['SessionStart'][0], setup)
        self.assertEqual(len(claude['hooks']['SessionStart']), 2)
        self.assertTrue(self.backed_up('notify-claude-*'), 'a changed file is backed up')
        self.assertEqual(self.install('--remove').returncode, 0)
        self.assertEqual(json.loads(self.claude.read_text()),
                         {'model': 'opus', 'hooks': {'Stop': [foreign], 'SessionStart': [setup]}})
        self.assertEqual(json.loads(self.antigravity.read_text()), {'mine': {'Stop': [{'command': 'x'}]}})
        self.assertEqual(json.loads(self.codex.read_text()), {})

    def test_antigravity_mixed_handlers_survive_install_move_and_remove(self):
        other = {'type': 'command', 'command': 'keep-me'}
        group = {'matcher': 'ask_question', 'hooks': [other], 'extra': True}
        foreign = {'Stop': [other], 'PreToolUse': [group, {'hooks': []}], 'SessionStart': [other],
                   'PostInvocation': [], 'metadata': 'keep'}
        old = {'command': 'python3 -I /old/agent-notify.py antigravity turn-end'}
        mixed = {**foreign, 'Stop': [old, other], 'SessionStart': [other, old],
                 'PreToolUse': [{**group, 'hooks': [old, other]}, {'hooks': []}]}
        self.antigravity.write_text(json.dumps({'agent-notify': mixed, 'other': {'Stop': [old]}}))
        self.install().check_returncode()
        first = self.antigravity.read_text()
        installed = json.loads(first)['agent-notify']
        self.assertEqual(installed['Stop'][0], other)
        self.assertEqual(installed['PreToolUse'][0], group)
        self.assertNotIn('/old/', json.dumps(installed))
        self.install().check_returncode()
        self.assertEqual(self.antigravity.read_text(), first)
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.antigravity.read_text()), {'agent-notify': foreign, 'other': {'Stop': [old]}})
        for bad in (42, {'Stop': {}}, {'PreToolUse': [{'hooks': 'invalid'}]}):
            original = json.dumps({'agent-notify': bad})
            self.antigravity.write_text(original)
            for args in ([], ['--remove']):
                self.assertEqual(self.install(*args).returncode, 1)
                self.assertEqual(self.antigravity.read_text(), original)

    def test_extra_grouped_events_clean_only_owned_commands(self):
        foreign = {'command': 'keep'}
        for args in ([], ['--remove']):
            for file, tool in [(self.claude, 'claude'), (self.codex, 'codex')]:
                ours = {'command': f'python3 /old/agent-notify.py {tool} permission'}
                file.write_text(json.dumps({'hooks': {'PostToolUse': [{'hooks': [ours, foreign]}],
                                                      'Other': [{'hooks': [ours]}], 'Empty': []}}))
            self.install(*args).check_returncode()
            for file in (self.claude, self.codex):
                hooks = json.loads(file.read_text())['hooks']
                self.assertEqual(hooks['PostToolUse'], [{'hooks': [foreign]}])
                self.assertEqual(hooks['Empty'], [])
                self.assertNotIn('Other', hooks)

    def test_unreadable_config_is_refused_and_untouched(self):
        self.claude.write_text('{"hooks": ')
        self.codex.write_text('[1, 2]')
        result = self.install()
        self.assertEqual(result.returncode, 1)
        self.assertIn('claude NOT wired', result.stderr)
        self.assertIn('codex NOT wired', result.stderr)
        self.assertEqual(self.claude.read_text(), '{"hooks": ')
        self.assertEqual(self.codex.read_text(), '[1, 2]')
        self.assertIn('agent-notify', json.loads(self.antigravity.read_text()))  # The healthy one still installs.
        for constant in ('NaN', 'Infinity', '-Infinity'):
            original = '{"nested": [' + constant + ']}'
            self.claude.write_text(original)
            for args in ([], ['--remove']):
                with self.subTest(constant=constant, args=args):
                    result = self.install(*args)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('claude NOT removed from' if args else 'claude NOT wired into', result.stderr)
                    self.assertEqual(self.claude.read_text(), original)
                    self.assertFalse(self.backed_up('notify-claude-*'))
                    self.assertEqual('agent-notify' in json.loads(self.antigravity.read_text()), not args)

    def test_duplicate_json_keys_are_refused_and_untouched(self):
        first = '"Stop":[{"hooks":[{"type":"command","command":"first"}]}]'
        second = '"Stop":[{"hooks":[{"type":"command","command":"second"}]}]'
        owned = '"PostToolUse":[{"hooks":[{"type":"command","command":"python3 /old/agent-notify.py claude notice"}]}]'
        nested = '{"hooks":{' + first + ',' + second + ',' + owned + '}}'
        top = '{"hooks":{' + first + '},"hooks":{' + second + ',' + owned + '}}'
        for key, original in [('Stop', nested), ('hooks', top)]:
            for args in ([], ['--remove']):
                with self.subTest(key=key, args=args):
                    self.claude.write_bytes(original.encode())
                    result = self.install(*args)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('duplicate JSON key', result.stderr)
                    self.assertIn(key, result.stderr)
                    self.assertEqual(self.claude.read_bytes(), original.encode())
                    self.assertFalse(self.backed_up('notify-claude-*'))
                    self.assertEqual('agent-notify' in json.loads(self.antigravity.read_text()), not args)

        self.claude.write_text(nested.replace('"Stop"', '"PreToolUse"', 1))
        for args in ([], ['--remove']):
            self.install(*args).check_returncode()
            config = json.loads(self.claude.read_text())
            self.assertIn('first', self.commands(config, 'PreToolUse'))
            self.assertIn('second', self.commands(config, 'Stop'))

    def test_codex_notify_goes_above_the_first_table_and_comments_survive(self):
        original = '# my settings\nmodel = "gpt"\n\n[tui]  # the TUI\nscreen = true\n'
        self.codex_config.write_text(original)
        self.assertEqual(self.install().returncode, 0)
        text = self.codex_config.read_text()
        self.assertIn('# my settings', text)
        self.assertIn('[tui]  # the TUI', text)
        self.assertLess(text.index('notify = '), text.index('[tui]'))
        self.assertIn('codex-review wired into', self.install().stdout)
        self.assertEqual(self.codex_config.read_text(), text, 'a re-run changes nothing')
        self.install('--remove')
        self.assertEqual(self.codex_config.read_text(), original)

    def test_an_existing_files_permissions_are_kept(self):
        self.claude.write_text('{}')
        self.claude.chmod(0o640)
        self.install()
        self.assertIn('hooks', json.loads(self.claude.read_text()))
        self.assertEqual(self.claude.stat().st_mode & 0o777, 0o640)

    def test_codex_config_without_a_final_newline(self):
        self.codex_config.write_text('model = "gpt"')  # No table, no final newline.
        self.assertEqual(self.install().returncode, 0)
        config = tomllib.loads(self.codex_config.read_text())
        self.assertEqual(config['model'], 'gpt')
        self.assertIn('notify', config)
        self.install('--remove')
        self.assertEqual(tomllib.loads(self.codex_config.read_text()), {'model': 'gpt'})

    def test_someone_elses_codex_notify_is_left_alone(self):
        original = 'notify = ["my-notifier"]\n'
        self.codex_config.write_text(original)
        result = self.install()
        self.assertEqual(result.returncode, 0)
        self.assertIn('has its own notify command; left alone', result.stdout)
        self.assertEqual(self.codex_config.read_text(), original)

    def test_codex_notify_ignores_brackets_inside_values(self):
        for value, newline in (
            ('matrix = [\n  [1, 2]\n]\n', '\n'),
            ('banner = """\n[not a table]\nnotify = ["python3", "-I", "/old/agent-notify.py", "codex", "turn-complete"]\n"""\n', '\r\n'),
        ):
            with self.subTest(value=value):
                original = (value + '[profiles."a]b"] # keep this comment\nprompt = "test"\n').replace('\n', newline)
                self.codex_config.write_bytes(original.encode())
                result = self.install()
                self.assertEqual(result.returncode, 0, result.stderr)
                content = self.codex_config.read_bytes().decode()
                entry = tomllib.loads(content)['notify']
                self.assertEqual(entry, ['python3', '-I', str(self.script), 'codex', 'turn-complete'])
                self.assertEqual(tomllib.loads(content), {**tomllib.loads(original), 'notify': entry})
                self.assertEqual(self.install().returncode, 0)
                self.assertEqual(self.codex_config.read_bytes(), content.encode())
                self.assertEqual(self.install('--remove').returncode, 0)
                self.assertEqual(self.codex_config.read_bytes(), original.encode())

    def test_identical_multiline_codex_notify_is_not_moved_or_backed_up(self):
        original = ('notify = [\n  "python3", "-I", # keep this comment\n'
                    f'  {json.dumps(str(self.script))}, "codex", "turn-complete",\n]\n'
                    'model = "test"\n[tui]\nscreen = true\n')
        self.codex_config.write_text(original)
        result = self.install()
        result.check_returncode()
        self.assertIn(f'codex-review wired into {self.codex_config} (unchanged)', result.stdout)
        self.assertEqual(self.codex_config.read_bytes(), original.encode())
        self.assertEqual(self.backed_up('notify-codex-review-*'), [])
        self.install('--remove').check_returncode()
        self.assertEqual(self.codex_config.read_text(), 'model = "test"\n[tui]\nscreen = true\n')

    def test_multiline_codex_notify_replaced_and_removed(self):
        header = b'# user settings\r\n'
        assignment = (b'notify = [\r\n  "python3", "-I", # ]\r\n\r\n'
                      b'  "/old/agent-notify.py", "codex", "turn-complete",\r\n]\r\n')
        footer = b'# model\r\nmodel = "test"\r\n[tui]\r\nscreen = true'
        for args in ([], ['--remove']):
            self.codex_config.write_bytes(header + assignment + footer)
            self.install(*args).check_returncode()
            if not args:
                updated = self.codex_config.read_bytes()
                self.assertEqual(tomllib.loads(updated.decode())['notify'][2], str(self.script))
                self.assertNotIn(b'/old/', updated)
                self.assertNotIn(b'\n', updated.replace(b'\r\n', b''))
                self.install('--remove').check_returncode()
            self.assertEqual(self.codex_config.read_bytes(), header + footer)

    def test_codex_notify_unicode_checkout(self):
        repo = self.installer.parent.rename(self.home / 'repo-📱-\x7f')
        self.installer = repo / 'install-hooks.py'
        self.install().check_returncode()
        first = self.codex_config.read_text()
        self.assertEqual(tomllib.loads(first)['notify'][2], str(repo / 'agent-notify.py'))
        self.install().check_returncode()
        self.assertEqual(self.codex_config.read_text(), first)
        self.install('--remove').check_returncode()
        self.assertEqual(self.codex_config.read_text(), '')

    def test_codex_edit_that_would_change_other_values_is_refused(self):
        # Ours by value, but a quoted key the line scan cannot own: refused, not doubled.
        original = '"notify" = ["python3", "-I", "/old/agent-notify.py", "codex", "turn-complete"]\n'
        self.codex_config.write_text(original)
        result = self.install('--remove')
        self.assertEqual(result.returncode, 1)
        self.assertIn('edit would change more than notify', result.stderr)
        self.assertEqual(self.codex_config.read_text(), original)

    def test_unparseable_codex_config_is_refused(self):
        self.codex_config.write_text('model = \n')
        result = self.install()
        self.assertEqual(result.returncode, 1)
        self.assertIn('codex-review NOT wired', result.stderr)
        self.assertEqual(self.codex_config.read_text(), 'model = \n')

    def test_generated_codex_notify_actually_notifies(self):
        """Run the array exactly as Codex does: the payload appended as the last argument."""
        self.stub('termux-notification')
        self.install()
        command = tomllib.loads(self.codex_config.read_text())['notify']
        env = {**self.env, 'PATH': f'{self.bin}:{Path(sys.executable).parent}'}
        subprocess.run(command + [json.dumps({'turn-id': 't', 'last-assistant-message': review_json()})],
                       stdin=subprocess.DEVNULL, env={**env, 'AGENT_NOTIFY_DETACH': '0'}, timeout=20, check=True)
        self.assertEqual(len(self.sent()), 1)

    def test_absent_harness_is_skipped(self):
        (self.home / '.codex').rmdir()
        result = self.install()
        self.assertIn('codex skipped', result.stdout)
        self.assertFalse(self.codex.exists())
        self.assertTrue(self.claude.exists())

    def installer_module(self):
        return runpy.run_path(str(self.installer), run_name='installer_probe')

    def test_installer_knows_the_notifiers_tools_and_events(self):
        installer, notifier = self.installer_module(), runpy.run_path(str(NOTIFY), run_name='names_probe')
        self.assertEqual(installer['TOOLS'], tuple(notifier['NAMES']))
        self.assertEqual(installer['EVENTS'], notifier['EVENTS'])

    def test_hooks_are_recognised_by_their_command_wherever_the_script_lives(self):
        ours = self.installer_module()['ours_command']
        for command in ('python3 -I /opt/old-checkout/notify/agent-notify.py claude turn-end',
                        "python3 -I '/opt/my checkout/agent-notify.py' codex permission",
                        'python3 -B -I /x/agent-notify.py antigravity question',
                        '/usr/bin/python3 /x/agent-notify.py grok notice',
                        'python3 -I /x/agent-notify.py cursor turn-end'):
            with self.subTest(command=command):
                self.assertTrue(ours(command))
        for command in ('python3 /x/agent-notify.py claude unknown-event',
                        'python3 /x/agent-notify.py codex',
                        'python3 /x/agent-notify.py.bak claude turn-end',
                        'python3 /x/my-agent-notify.py claude turn-end',
                        'python3 -c pass /x/agent-notify.py claude turn-end',
                        "sh -c 'python3 /x/agent-notify.py claude turn-end'",
                        'node /x/agent-notify.py claude turn-end',
                        "python3 '/x/agent-notify.py claude turn-end",
                        'say-done', None, 42):
            with self.subTest(command=command):
                self.assertFalse(ours(command))

    def test_legacy_and_moved_hooks_are_replaced_by_one_set(self):
        """An older checkout's hooks (another path, the same commands) are taken out in
        the same write that adds ours: never both, never neither."""
        old = '/opt/old-checkout/notify/agent-notify.py'
        foreign = {'hooks': [{'type': 'command', 'command': 'say-done'}]}
        def legacy(tool, events):
            return {'hooks': {event: [{**({'matcher': matcher} if matcher else {}),
                                       'hooks': [{'type': 'command', 'command': f'python3 -I {old} {tool} {ours}'}]}]
                              for event, (ours, matcher) in events.items()}}
        module = self.installer_module()
        claude = legacy('claude', module['CLAUDE'])
        claude['hooks']['Stop'].insert(0, foreign)
        self.claude.write_text(json.dumps(claude))
        self.codex.write_text(json.dumps(legacy('codex', module['CODEX'])))
        self.codex_config.write_text(f'model = "gpt"\nnotify = {json.dumps(["python3", "-I", old, "codex", "turn-complete"])}\n')
        self.antigravity.write_text(json.dumps({'agent-notify': {'Stop': [{'command': f'python3 -I {old} antigravity turn-end'}]},
                                                'mine': {'Stop': [{'command': 'x'}]}}))
        self.install().check_returncode()
        new = f'python3 -I {self.script}'
        for path, events in ((self.claude, module['CLAUDE']), (self.codex, module['CODEX'])):
            config = json.loads(path.read_text())
            for event in events:
                with self.subTest(path=path.name, event=event):
                    commands = [c for c in self.commands(config, event) if c != 'say-done']
                    self.assertEqual(len(commands), 1)
                    self.assertTrue(commands[0].startswith(new + ' '))
            self.assertNotIn(old, path.read_text())
        self.assertEqual(self.commands(json.loads(self.claude.read_text()), 'Stop')[0], 'say-done')
        self.assertEqual(tomllib.loads(self.codex_config.read_text()),
                         {'model': 'gpt', 'notify': ['python3', '-I', str(self.script), 'codex', 'turn-complete']})
        ag = json.loads(self.antigravity.read_text())
        self.assertEqual(ag['mine'], {'Stop': [{'command': 'x'}]})
        self.assertNotIn(old, self.antigravity.read_text())
        self.assertTrue(ag['agent-notify']['Stop'][0]['command'].startswith(new + ' '))
        self.assertEqual(sorted(p.name.split('-2')[0] for p in self.backed_up()),
                         ['notify-antigravity', 'notify-claude', 'notify-codex', 'notify-codex-review'])
        # And back: --remove takes the new set out and leaves the foreign ones.
        self.install('--remove').check_returncode()
        self.assertEqual(json.loads(self.claude.read_text()), {'hooks': {'Stop': [foreign]}})
        self.assertEqual(tomllib.loads(self.codex_config.read_text()), {'model': 'gpt'})

    def test_a_foreign_codex_notify_naming_the_script_is_left_alone(self):
        original = 'notify = ["my-wrapper", "--then", "/x/agent-notify.py", "codex", "turn-complete"]\n'
        self.codex_config.write_text(original)
        result = self.install()
        self.assertIn('has its own notify command; left alone', result.stdout)
        self.assertEqual(self.codex_config.read_text(), original)

    def test_backups_honour_xdg_state_home_and_are_private(self):
        self.claude.write_text('{}')
        state = self.home / 'xdg-state'
        self.env['XDG_STATE_HOME'] = str(state)
        self.install().check_returncode()
        backups = state / 'agent-notify/backups'
        self.assertEqual([p.name.split('-2')[0] for p in backups.iterdir()], ['notify-claude'])
        self.assertEqual(backups.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.backups.exists())
        self.assertEqual([p.name for p in (self.home / 'repo').iterdir() if p.name.startswith('.')], [])

    def test_backups_survive_marker_pruning(self):
        self.claude.write_text('{}')
        self.install().check_returncode()
        state = self.home / '.local/state/agent-notify'
        [backup] = self.backed_up()
        stale = state / 'abandoned.start'
        stale.write_text('0')
        old = time.time() - 5 * 86400
        for path in (backup, self.backups, stale):
            os.utime(path, (old, old))
        subprocess.run([sys.executable, '-I', str(self.script), 'claude', 'turn-start'], input='{"session_id": "s"}',
                       env=self.env, capture_output=True, text=True, timeout=20, check=True)
        self.assertFalse(stale.exists())  # Probe: pruning ran.
        self.assertTrue(backup.exists())


if __name__ == '__main__':
    unittest.main()
