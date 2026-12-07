"""Detached Grok hook controls; all tool actions and files are synthetic."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1] / 'claude-plugin/expect'
WIRE = {'PreToolUse': 'pre_tool_use', 'PostToolUse': 'post_tool_use'}


class GrokExpect(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.plugin = self.base / "plugin root with spaces and 'quotes'"
        self.cwd = self.base / 'untrusted work'
        self.cwd.mkdir()
        (self.cwd / 'observe.py').write_text('raise RuntimeError("must not be imported")')
        self.data = self.base / 'plugin state' / 'grok-expect'
        self.data.mkdir(parents=True)
        self.db = self.data / 'expect.db'
        self.target = self.cwd / 'synthetic.txt'
        self.content = 'a synthetic file payload'
        self.args = {'file_path': self.target.name, 'old_string': '', 'new_string': self.content}
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.base), 'PYTHONPATH': str(self.cwd),
                    'GROK_PLUGIN_ROOT': str(self.plugin), 'GROK_PLUGIN_DATA': str(self.data.parent)}
        shutil.copytree(PLUGIN, self.plugin, ignore=shutil.ignore_patterns('__pycache__'))
        manifest = json.loads((self.plugin / '.grok-plugin/plugin.json').read_text())
        self.config = self.plugin / manifest['hooks']
        self.hooks = json.loads(self.config.read_text())['hooks']
        self.assertEqual(set(self.hooks), set(WIRE))

    def cmd(self, phase):
        [group] = self.hooks[phase]
        self.assertEqual(group['matcher'], '^search_replace$')
        [handler] = group['hooks']
        self.assertEqual(handler['type'], 'command')
        self.assertEqual(handler['timeout'], 3)
        self.assertIs(handler['failClosed'], False)
        return [str(self.config.parent / handler['command'])]

    def enable(self):
        (self.data / 'settings.json').write_text('{"enabled":true}')

    def event(self, phase, **kw):
        args = kw.get('toolInput', self.args)
        packet = {'hookEventName': WIRE[phase], 'hook_event_name': phase, 'sessionId': 'synthetic',
                  'timestamp': datetime.now(timezone.utc).isoformat(),
                  'cwd': str(self.cwd), 'workspaceRoot': str(self.cwd), 'toolName': 'search_replace',
                  'toolUseId': 'call', 'toolInput': args, 'toolInputTruncated': False}
        if phase == 'PostToolUse':
            packet.update(toolResultTruncated=False, isBackgrounded=False, toolResult={
                'type': 'SearchReplace', 'EditsApplied': {'absolute_path': str(self.target),
                    'old_string': args['old_string'], 'new_string': args['new_string'],
                    'edits': {'details': [{'old_string': args['old_string'], 'new_string': args['new_string']}]}}})
        return dict(packet, **kw)

    def invoke(self, phase, *, payload=None, **parts):
        raw = json.dumps(self.event(phase, **parts)).encode() if payload is None else payload
        run = subprocess.run(self.cmd(phase), input=raw, cwd=self.cwd, capture_output=True, timeout=5,
                             env=dict(self.env, GROK_HOOK_EVENT=WIRE[phase]))
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b'', b''))

    def tick(self):
        run = subprocess.run([sys.executable, '-IB', str(self.plugin / 'grok_observe.py'), 'tick'],
                             cwd=self.cwd, capture_output=True, timeout=5, env=self.env)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b'', b''))

    def query(self, sql):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(sql).fetchall()

    def states(self):
        return self.query('SELECT kind, state FROM expectations ORDER BY rowid')

    def test_disabled_returns_silently_without_waiting_for_stdin(self):
        for phase in WIRE:
            with subprocess.Popen(self.cmd(phase), cwd=self.cwd, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=dict(self.env, GROK_HOOK_EVENT=WIRE[phase])) as run:
                try:
                    self.assertEqual(run.wait(timeout=1.5), 0)
                    self.assertEqual((run.stdout.read(), run.stderr.read()), (b'', b''))
                finally:
                    if run.poll() is None:
                        run.kill()
        self.assertEqual(list(self.data.iterdir()), [])

    def test_create_or_overwrite_ticks_to_hash_match_without_capturing_content(self):
        self.enable()
        self.invoke('PreToolUse')
        self.target.write_text(self.content)
        self.invoke('PostToolUse')
        self.assertEqual(self.states(), [('file_written', 'pending')])
        self.query('UPDATE expectations SET deadline=1, max_wait=1, next_check=NULL')
        self.tick()
        self.assertEqual(self.states(), [('file_written', 'match')])
        self.assertNotIn(self.content.encode(), self.db.read_bytes())
        self.assertEqual(self.target.read_text(), self.content)

    def test_exact_edit_ticks_to_match(self):
        self.enable()
        args = dict(self.args, old_string='before')
        self.invoke('PreToolUse', toolInput=args)
        self.target.write_text(self.content)
        self.invoke('PostToolUse', toolInput=args)
        self.assertEqual(self.states(), [('file_patched', 'pending')])
        self.query('UPDATE expectations SET deadline=1, max_wait=1, next_check=NULL')
        self.tick()
        self.assertEqual(self.states(), [('file_patched', 'match')])

    def test_post_must_pair_exact_id_and_inputs_and_only_consumes_once(self):
        self.enable()
        self.invoke('PostToolUse')
        self.assertFalse(self.db.exists())
        self.invoke('PreToolUse')
        self.invoke('PostToolUse', toolUseId='other')
        self.invoke('PostToolUse', sessionId='other')
        self.invoke('PostToolUse', toolInput=dict(self.args, new_string='rewritten'))
        self.assertEqual(self.states(), [])
        self.invoke('PostToolUse')
        self.invoke('PreToolUse', toolInput=dict(self.args, old_string='before'))
        self.invoke('PostToolUse', toolInput=dict(self.args, old_string='before'))
        self.invoke('PostToolUse')
        self.assertEqual(self.states(), [('file_written', 'pending')])

    def test_ambiguous_events_and_nonmatching_success_markers_are_not_predictions(self):
        self.enable()
        self.invoke('PreToolUse')
        ok = self.event('PostToolUse')['toolResult']['EditsApplied']
        contradictory = dict(ok, edits={'details': [{'old_string': 'not empty', 'new_string': self.content}]})
        for extra in ({'toolResultTruncated': True}, {'toolInputTruncated': True}, {'isBackgrounded': True},
                      {'tool_name': 'other'}, {'hook_event_name': 'PreToolUse'},
                      {'toolResult': {'type': 'SearchReplace', 'InvalidInput': 'failure'}},
                      {'toolResult': {'type': 'SearchReplace', 'EditsApplied': contradictory}},
                      {'toolResult': {'type': 'SearchReplace', 'EditsApplied': dict(ok, absolute_path='/different')}},
                      {'toolResult': {'type': 'SearchReplace', 'EditsApplied': dict(ok, unicode_normalized=True)}}):
            with self.subTest(extra=extra):
                self.invoke('PostToolUse', **extra)
                self.assertEqual(self.states(), [])
        self.invoke('PostToolUse')
        self.assertEqual(self.states(), [('file_written', 'pending')])

    def test_completion_older_than_receipt_does_not_consume_it(self):
        self.enable()
        now = datetime.now(timezone.utc)
        old_post = json.dumps(self.event('PostToolUse', timestamp=(now - timedelta(seconds=2)).isoformat())).encode()
        self.invoke('PostToolUse', payload=old_post)
        self.invoke('PreToolUse', timestamp=(now - timedelta(seconds=1)).isoformat())
        self.invoke('PostToolUse', payload=old_post)
        self.assertEqual(self.states(), [])
        self.invoke('PostToolUse')
        self.assertEqual(self.states(), [('file_written', 'pending')])

    def test_unsupported_tools_invalid_json_and_missing_python_never_block(self):
        self.enable()
        self.invoke('PreToolUse', toolName='run_terminal_cmd')
        self.invoke('PreToolUse', payload=b'{')
        empty_bin = self.base / 'empty-bin'
        empty_bin.mkdir()
        self.env['PATH'] = str(empty_bin)
        self.invoke('PreToolUse')
        self.invoke('PostToolUse')
        self.assertFalse(self.db.exists())

    def test_observer_exit_two_does_not_propagate_through_hook(self):
        self.enable()
        (self.plugin / 'grok_observe.py').write_text('raise SystemExit(2)\n')
        for phase in WIRE:
            self.invoke(phase)
        self.assertFalse(self.db.exists())

    def test_legacy_data_alias_isolated_from_claude_state(self):
        self.enable()
        for key in ('ROOT', 'DATA'):
            self.env['CLAUDE_PLUGIN_' + key] = self.env.pop('GROK_PLUGIN_' + key)
        self.invoke('PreToolUse')
        self.invoke('PostToolUse')
        self.assertEqual(self.states(), [('file_written', 'pending')])
        self.assertFalse((self.data.parent / 'expect.db').exists())

    def test_linked_grok_namespace_cannot_activate_or_write_claude_state(self):
        state_parent = self.data.parent
        self.data.rmdir()
        self.data.symlink_to(state_parent, target_is_directory=True)
        (state_parent / 'settings.json').write_text('{"enabled":true}')
        for key in ('ROOT', 'DATA'):
            self.env['CLAUDE_PLUGIN_' + key] = self.env.pop('GROK_PLUGIN_' + key)
        self.invoke('PreToolUse')
        self.invoke('PostToolUse')
        self.assertEqual({p.name for p in state_parent.iterdir()}, {'grok-expect', 'settings.json'})
