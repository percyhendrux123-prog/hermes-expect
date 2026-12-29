"""Synthetic regressions; no real cron, git remotes, or Messages data."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from unittest.mock import patch

from expect import probes as P, templates as T
from expect.engine import Engine, load_config, poll_local_cron


class ProbeRegressions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.path.realpath('/tmp'))
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        env = patch.dict(os.environ, HOME=str(self.root), TMPDIR=str(self.root / 'temp'))
        env.start()
        self.addCleanup(env.stop)

    def engine(self, **settings):
        cfg = load_config(self.root / 'no-settings.json', {
            'store': str(self.root / 'expect.db'), 'events': str(self.root / 'events.jsonl'), **settings})
        eng = Engine(cfg, surfacer=lambda *args: self.fail('unexpected notice'))
        self.addCleanup(eng.store.con.close)
        return eng

    @staticmethod
    def git(repo, *args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True,
                              capture_output=True, text=True, timeout=10)

    def init_git_repo(self, repo, branch='main'):
        repo.mkdir(parents=True)
        self.git(repo, 'init', '-q', '-b', branch)
        self.git(repo, 'config', 'user.name', 'Fixture')
        self.git(repo, 'config', 'user.email', 'fixture@example.invalid')
        self.git(repo, 'commit', '--allow-empty', '-m', 'fixture')
        return self.git(repo, 'rev-parse', 'HEAD').stdout.strip()

    def test_axl_finds_commit_in_default_workspace(self):
        self.assert_axl_commit_resolves(self.root / 'dev' / 'sample-repo')

    def test_axl_finds_commit_in_linked_worktree(self):
        primary = self.root / 'primary'
        sha = self.init_git_repo(primary)
        repo = self.root / 'dev' / 'sample-repo'
        repo.parent.mkdir()
        self.git(primary, 'worktree', 'add', '--detach', str(repo), sha)
        self.assert_axl_commit_resolves(repo, sha=sha)

    def test_axl_finds_commit_in_configured_roots_including_for_explicit_probe(self):
        parent = self.root / 'custom'
        self.assert_axl_commit_resolves(parent / 'fixture-repo', axl_repo_roots=[str(parent)])

    def assert_axl_commit_resolves(self, repo, sha=None, **settings):
        sha = sha or self.init_git_repo(repo)
        gate = self.root / 'fixture-gate'
        gate.mkdir()
        (gate / 'core.py').write_text('''\
import os
from pathlib import Path

extract_block = str.strip
Card = lambda *args: None

class Settings:
    checker = 'fixture'
    root = '.'

def run_checker(block, card, settings, db):
    assert list(map(os.path.realpath, settings.repos)) == [
        os.path.realpath(Path.home() / block.split('repo:', 1)[1].strip())]
    return 'GREEN', 'fixture commit found'
''')
        note = f'AXL/1\nEV commit:{sha[:7]}\nrepo:{repo.relative_to(self.root)}'
        eng = self.engine(axl_checker='fixture', axl_gate_dir=str(gate), **settings)
        e, = T.kanban_complete({'task_id': 't_fixture', 'summary': note}, {}, 100, eng.cfg)
        for spec in (e['probes'][1], {'type': 'axl', 'note': note, 'gate_dir': str(gate)}):
            result = P.run_probe(eng._prepare(spec))
            self.assertIs(result['ok'], True, result)

    def test_renamed_outbox_requires_an_exact_hash(self):
        original = self.root / 'draft[x].txt'
        sibling = self.root / 'draft[x]-SENT.txt'
        with_id = self.root / 'draft[x]-SENT-42.txt'
        sibling.write_bytes(b'older draft')
        spec = {'type': 'file', 'path': str(original), 'sha256': hashlib.sha256(b'fixture').hexdigest()}
        (self.root / 'draft[x]-SENTIMENT.txt').write_bytes(b'fixture')
        self.assertIs(P.run_probe(spec)['ok'], False)
        with_id.write_bytes(b'fixture')
        self.assertIs(P.run_probe(spec)['ok'], True)
        sibling.unlink()
        self.assertIs(P.run_probe(dict(spec, sha256=None))['ok'], False)
        original.write_bytes(b'wrong')
        self.assertIs(P.run_probe(spec)['ok'], False)

        original.unlink()
        with_id.write_bytes(b'wrong')
        os.utime(with_id, (105, 105))
        self.assertIs(P.run_probe(dict(spec, action_ts=100))['ok'], False)

    def test_missing_draft_accepts_sent_sibling_with_matching_hash(self):
        original = self.root / 'note-DRAFT.txt'
        sent = self.root / 'note-SENT.txt'
        action_ts = 100
        original.write_bytes(b'fixture')
        os.utime(original, (action_ts, action_ts))
        e, = T.for_tool_call('write_file', {'path': str(original), 'content': 'fixture'}, {}, action_ts,
                             {'skip_defaults': False})
        spec, = e['probes']
        original.rename(sent)
        result = P.run_probe(spec)
        self.assertEqual(Engine.classify([result], [spec]), 'match', result)
        self.assertEqual(result['observed']['note'], 'renamed to SENT')
        self.assertEqual(result['observed']['renamed_to'], sent.name)
        self.assertNotIn('superseded', result['observed'])
        self.assertIs(P.run_probe(dict(spec, mtime_after='nan'))['ok'], False)
        sent.write_bytes(b'unrelated')
        os.utime(sent, (action_ts, action_ts))
        self.assertIs(P.run_probe(spec)['ok'], False)

    def test_edited_outbox_draft_can_match_after_rename(self):
        outbox = self.root / 'outbox'
        outbox.mkdir()
        original = outbox / 'note.txt'
        sent = outbox / 'note-SENT.txt'
        action_ts = 100
        original.write_text('first version')
        os.utime(original, (action_ts, action_ts))
        e, = T.for_tool_call('write_file', {'path': str(original), 'content': 'first version'}, {},
                             action_ts, {'skip_defaults': False})
        spec, = e['probes']
        original.write_text('edited version')
        os.utime(original, (action_ts + 5, action_ts + 5))
        original.rename(sent)

        cases = (spec, dict(spec, action_ts=0), {**spec, 'sha256': None, 'contains': 'first version'})
        for case in cases:
            with self.subTest(case=case):
                result = P.run_probe(case)
                self.assertEqual(Engine.classify([result], [case]), 'match', result)
                self.assertEqual(result['observed']['renamed_to'], sent.name)
                self.assertEqual(result['observed']['note'], 'renamed to SENT')
                self.assertIs(result['observed']['superseded'], True)

    def test_wrong_sent_hash_requires_later_mtime_and_supersession_enabled(self):
        original = self.root / 'note-DRAFT.txt'
        sent = self.root / 'note-SENT.txt'
        sent.write_text('unrelated')
        action_ts = 100
        spec = {'type': 'file', 'path': str(original), 'action_ts': action_ts,
                'sha256': hashlib.sha256(b'first version').hexdigest()}
        for mtime, settings in ((action_ts - 1, {}), (action_ts + 2, {}),
                                (action_ts + 5, {'superseded_ok': False}),
                                (action_ts + 5, {'mtime_after': action_ts + 6}),
                                (-1, {'action_ts': -10, 'mtime_after': 0}),
                                (action_ts + 5, {'action_ts': '-inf'})):
            with self.subTest(mtime=mtime, settings=settings):
                os.utime(sent, (mtime, mtime))
                result = P.run_probe({**spec, **settings})
                self.assertIs(result['ok'], False, result)

    def test_sent_supersession_uses_current_mtime_after_content_check(self):
        original = self.root / 'note-DRAFT.txt'
        sent = self.root / 'note-SENT.txt'
        sent.write_text('edited version')
        os.utime(sent, (105, 105))
        spec = {'type': 'file', 'path': str(original), 'action_ts': 100, 'mtime_after': 104,
                'sha256': hashlib.sha256(b'first version').hexdigest()}
        real_sha256 = P._file_sha256

        def reset_mtime(path):
            os.utime(path, (101, 101))
            return real_sha256(path)

        with patch.object(P, '_file_sha256', side_effect=reset_mtime):
            result = P.run_probe(spec)
        self.assertIs(result['ok'], False, result)

    def test_matching_sent_content_wins_over_an_earlier_mismatched_candidate(self):
        original = self.root / 'note-DRAFT.txt'
        fallback = self.root / 'note-SENT.txt'
        exact = self.root / 'note-DRAFT-SENT.txt'
        fallback.write_text('other version')
        os.utime(fallback, (105, 105))
        exact.write_text('first version')
        spec = {'type': 'file', 'path': str(original), 'contains': 'first version'}
        with os.scandir(self.root) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name != fallback.name)
        for action_ts in (100, 'not-a-timestamp'):
            with self.subTest(action_ts=action_ts), patch.object(P.os, 'scandir', return_value=nullcontext(ordered)):
                result = P.run_probe(dict(spec, action_ts=action_ts))
                self.assertIs(result['ok'], True, result)
                self.assertEqual(result['observed']['renamed_to'], exact.name)
                self.assertNotIn('superseded', result['observed'])

    def test_sent_scan_continues_after_matching_candidate_changes_during_read(self):
        original = self.root / 'note-DRAFT.txt'
        first = self.root / 'note-SENT-7.txt'
        second = self.root / 'note-DRAFT-SENT.txt'
        content = b'version one'
        sha256 = hashlib.sha256(content).hexdigest()
        spec = {'type': 'file', 'path': str(original), 'sha256': sha256, 'mtime_after': 104}
        real_sha256 = P._file_sha256

        for change in ('older', 'replaced'):
            for candidate in (first, second):
                candidate.write_bytes(content)
                os.utime(candidate, (105, 105))

            def hash_then_change(path):
                digest = real_sha256(path)
                if Path(path) == first:
                    if change == 'older':
                        os.utime(first, (101, 101))
                    else:
                        replacement = self.root / 'replacement.txt'
                        replacement.write_bytes(b'version two')
                        os.utime(replacement, (105, 105))
                        replacement.replace(first)
                return digest

            with os.scandir(self.root) as entries:
                ordered = sorted(entries, key=lambda entry: entry.name != first.name)
            with (self.subTest(change=change),
                  patch.object(P.os, 'scandir', return_value=nullcontext(ordered)),
                  patch.object(P, '_file_sha256', side_effect=hash_then_change)):
                result = P.run_probe(spec)
                self.assertIs(result['ok'], True, result)
                self.assertEqual(result['observed']['renamed_to'], second.name)

    def test_missing_draft_accepts_sent_sibling_with_matching_contains(self):
        original = self.root / 'note-DRAFT.txt'
        (self.root / 'note-SENT.txt').write_text('old copy')
        sent = self.root / 'note-DRAFT-SENT.txt'
        sent.write_text('edited fixture text')
        spec = {'type': 'file', 'path': str(original), 'contains': 'fixture text'}
        result = P.run_probe(spec)
        self.assertIs(result['ok'], True, result)
        self.assertEqual(result['observed']['renamed_to'], sent.name)
        self.assertIs(P.run_probe(dict(spec, contains='something else'))['ok'], False)

    def test_missing_text_file_accepts_exact_sent_name_without_content_evidence(self):
        outbox = self.root / 'outbox'
        outbox.mkdir()
        spec = {'type': 'file', 'path': str(outbox / 'note.txt')}
        sent = outbox / 'note-SENT.txt'
        sent.write_text('fixture')
        self.assertIs(P.run_probe(spec)['ok'], True)
        spec['path'] = str(self.root / 'missing-DRAFT.txt')
        alias = self.root / 'missing-SENT.txt'
        alias.symlink_to(sent)
        self.assertIs(P.run_probe(spec)['ok'], False)
        (self.root / 'ordinary-SENT.txt').write_text('unrelated')
        self.assertIs(P.run_probe(dict(spec, path=str(self.root / 'ordinary.txt')))['ok'], False)

    def test_sent_match_requires_a_candidate_that_passes_mtime_and_content(self):
        spec = {'type': 'file', 'path': str(self.root / 'note-DRAFT.txt'),
                'contains': 'fixture', 'mtime_after': 100}
        old = self.root / 'note-SENT.txt'
        new = self.root / 'note-DRAFT-SENT.txt'
        for path, stamp in ((old, 90), (new, 110)):
            path.write_text('fixture')
            os.utime(path, (stamp, stamp))
        result = P.run_probe(spec)
        self.assertIs(result['ok'], True, result)
        self.assertEqual(result['observed']['renamed_to'], new.name)

    def test_observed_mv_to_sent_leaves_hash_verification_to_file_probe(self):
        eng = self.engine(skip_defaults=False)
        draft = self.root / 'note-DRAFT.txt'
        sent = self.root / 'note-SENT.txt'
        self.assertEqual(eng.record_tool_call('write_file', {'path': str(draft), 'content': 'wanted'},
                                             {}, now=100), 1)
        draft.write_text('unrelated')
        os.utime(draft, (102, 102))  # a mismatch inside the grace window must still be checked
        draft.rename(sent)
        eng.record_tool_call('terminal', {'command': shlex.join(['mv', str(draft), str(sent)])},
                             {'exit_code': 0}, now=110)
        stats = eng.check_due(130)
        self.assertEqual((stats['match'], stats['rechecked']), (0, 1), stats)

    def test_cleaned_temp_and_workspaces_are_unchecked(self):
        task = self.root / '.hermes' / 'kanban' / 'workspaces' / 't_fixture'
        task.mkdir(parents=True)
        path = task / 'nested' / 'note.txt'
        spec = {'type': 'file', 'path': str(path)}
        self.assertIs(P.run_probe(spec)['ok'], False)  # missing from an active workspace
        with patch.dict(os.environ, TMPDIR=str(self.root)):
            self.assertIs(P.run_probe(spec)['ok'], False)  # workspace lifecycle takes precedence
        task.rmdir()
        self.assertIsNone(P.run_probe(spec)['ok'])
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertIsNone(P.run_probe(dict(spec, path=str(alias / 'temp' / 'wrapper.sh')))['ok'])
        mac_tmp = '/private/var/folders/zz/fixture/T/expect-fixture-missing.sh'
        self.assertIsNone(P.run_probe(dict(spec, path=mac_tmp))['ok'])
        self.assertIs(P.run_probe(dict(spec, path=str(self.root / 'temp-other' / 'file')))['ok'], False)
        self.assertIs(P.run_probe(dict(spec, exists=False))['ok'], True)

    def test_cron_change_routes_by_ssh_or_run_history_and_never_guesses(self):
        local = self.root / 'local-jobs.json'
        remote = self.root / 'remote-jobs.json'
        direct, historical, unknown, unconfigured, ambiguous = [f'{n:012x}' for n in range(1, 6)]
        local.write_text(json.dumps({'jobs': [{'id': n, 'enabled': False}
                                               for n in (direct, historical, unknown, unconfigured, ambiguous)]}))
        remote.write_text(json.dumps({'jobs': [{'id': n, 'enabled': True} for n in (direct, historical)]}))
        eng = self.engine(jobs_path=str(local), hosts={'peer': {'ssh': 'user@peer', 'jobs_path': str(remote)}})
        calls = []

        def read_peer(host, specs):
            calls.append(host)
            for spec in specs:
                self.assertEqual(os.path.realpath(spec['jobs']), os.path.realpath(remote))
            return [P.run_probe(spec) for spec in specs]

        eng.remote_runner = read_peer
        for job, host in ((historical, 'peer'), (unconfigured, 'peer'), (ambiguous, 'peer'), (ambiguous, None)):
            eng.store.add(f'cron:{host or "local"}:{job}:fixture', 'cron_run', 'run', [], host=host, now=0)

        def record(job, command):
            return eng.record_tool_call('terminal', {'command': command}, {'output': f'Job {job} updated'},
                                        job, now=100)

        record(direct, f"cd /tmp && ssh -o BatchMode=yes user@peer 'cd ~/bin && hermes cron edit {direct}'")
        record(historical, f'hermes cron edit {historical}')
        record(unknown, f'hermes cron edit {unknown}')
        record(unconfigured, f"ssh user@peer-other 'hermes cron edit {unconfigured}'")
        record(ambiguous, f'hermes cron edit {ambiguous}')
        stored = dict(eng.store.con.execute("select action_id, host from expectations where kind='cron_changed'"))
        for job in (direct, historical):
            self.assertEqual(stored['tool:terminal:' + job], 'peer')
        for job in (unknown, unconfigured, ambiguous):
            self.assertIsNone(stored['tool:terminal:' + job])
        # A pre-fix recorded row had no host and carried the local jobs path.
        eng.store.add('legacy', 'cron_changed', 'legacy',
                      [{'type': 'cron_job', 'job_id': historical, 'jobs': str(local)}],
                      source='template:terminal', now=100)
        stats = eng.check_due(now=230)
        self.assertEqual((stats['match'], stats['surprise']), (3, 0))
        unchecked_changes = eng.store.con.execute(
            "select count(*) from expectations where kind='cron_changed' and state='unchecked'").fetchone()[0]
        self.assertEqual(unchecked_changes, 3)
        self.assertEqual(calls, ['peer'])

    def test_cron_ssh_cannot_override_endpoint_or_reuse_ambiguous_history(self):
        job = '0123456789ab'
        hosts = {'peer': {'ssh': 'user@peer.invalid'}}
        eng = self.engine(hosts=hosts)
        result = {'output': f'Job {job} updated', 'exit_code': 0}
        eng.store.add(f'cron:peer:{job}:fixture', 'cron_run', 'run', [], deadline_s=3600, host='peer', now=0)
        args = lambda command: {'command': command + f' hermes cron edit {job}'}
        commands = ['ssh -o HostName=elsewhere.invalid user@peer.invalid', 'ssh user@peer.invalid -p 2222', 'ssh peer',
                    'timeout 30 ssh user@elsewhere.invalid', '']
        for i, command in enumerate(commands):
            self.assertEqual(eng.record_tool_call('terminal', args(command), result, f'c{i}', now=100), 1)
        self.assertEqual(eng.record_tool_call('terminal', args('echo'), result, 'echo', now=100), 0)
        failed = dict(result, exit_code=1)
        self.assertEqual(eng.record_tool_call('terminal', args(''), failed, 'failed', now=100), 0)
        eng.store.add(f'cron:local:{job}:fixture', 'cron_run', 'run', [], deadline_s=3600, now=105)
        calls = []
        eng.remote_runner = lambda host, specs: calls.append(host) or [P._res(True, 'fixture') for _ in specs]
        eng.check_due(230)
        self.assertEqual(calls, [])
        states = eng.store.con.execute("select state from expectations where kind='cron_changed'").fetchall()
        self.assertEqual(states, [('unchecked',)] * len(commands))

    def test_imsg_ssh_routes_only_to_an_exact_configured_destination(self):
        cfg = {'hosts': {'peer': {'ssh': 'user@peer.invalid'}}}
        result = {'output': 'SENT chat 3: fixture.txt :: {}', 'exit_code': 0}
        args = {'command': "ssh user@peer.invalid.other 'imsg send --chat-id 3 --json'"}
        self.assertEqual(T.for_tool_call('terminal', args, result, 100, cfg), [])

    def test_a_model_stated_file_check_never_reads_a_renamed_neighbour(self):
        """The SENT-rename match looks at sibling files. A path the model chose is confined to itself."""
        sibling = self.root / 'note-SENT.md'
        sibling.write_text('hello')
        spec = {'type': 'file', 'path': str(self.root / 'note.md'), 'contains': 'hello'}
        self.assertTrue(P.run_probe(dict(spec))['ok'])                       # owner or template probe
        out = P.run_probe(dict(spec, _probe_roots=[str(self.root)]))          # model-stated probe
        self.assertIs(out['ok'], False)
        self.assertNotIn('renamed_to', str(out))

    @staticmethod
    def record_template_push(eng, name, spec, deadline_s, max_wait_s, now):
        """A push recorded from the terminal template; an agent can't state a Git probe itself."""
        eng.store.add('tool:terminal:' + name, 'git_pushed', name, [spec], deadline_s, source='template:terminal',
                      now=now, max_wait_s=max_wait_s)

    def hermes_env(self):
        """Environment for a child process with a made-up Hermes home."""
        stub = self.root / 'hermes_constants.py'
        stub.write_text(f'from pathlib import Path\ndef get_hermes_home():\n    return Path({str(self.root)!r})\n')
        return dict(os.environ, PYTHONPATH=str(self.root))

    def test_git_timeout_rechecks_then_matches_or_settles_unchecked(self):
        eng = self.engine()
        repo = str(self.root)
        spec = {'type': 'git_pushed', 'repo': repo}
        head = 'a' * 40
        mode = 'timeout'

        def git(argv, **kwargs):
            cmd = argv[3:]
            if cmd[0] == 'rev-parse':
                text = 'main' if '--abbrev-ref' in cmd else head
            elif cmd[0] in ('remote', 'config') or '--get-url' in cmd:
                text = 'https://example.invalid/repo.git'
            elif mode == 'timeout':
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            elif mode == 'offline':
                return subprocess.CompletedProcess(argv, 128, '', 'network unavailable')
            else:
                remote_head = head if mode == 'match' else 'b' * 40
                text = head + '\trefs/heads/aaa/refs/heads/main\n' + remote_head + '\trefs/heads/main'
            return subprocess.CompletedProcess(argv, 0, text + '\n', '')

        with patch.object(P.subprocess, 'run', side_effect=git):
            self.assertIsNone(P.run_probe(spec)['ok'])
            self.record_template_push(eng, 'first push', spec, deadline_s=0, max_wait_s=60, now=100)
            stats = eng.check_due(100)
            self.assertEqual((stats['rechecked'], stats['surprise']), (1, 0))
            mode = 'match'
            self.assertEqual(eng.check_due(130)['match'], 1)
            mode = 'offline'
            self.record_template_push(eng, 'second push', spec, deadline_s=0, max_wait_s=60, now=200)
            self.assertEqual(eng.check_due(200)['rechecked'], 1)
            self.assertEqual(eng.check_due(260)['unchecked'], 1)
            self.record_template_push(eng, 'overdue push', spec, deadline_s=0, max_wait_s=60, now=300)
            self.assertEqual(eng.check_due(1000)['rechecked'], 1)
            self.assertEqual(eng.check_due(1030)['unchecked'], 1)
            mode = 'mismatch'
            self.assertIs(P.run_probe(spec)['ok'], False)

    def test_git_read_error_in_single_pass_replay_is_not_pending(self):
        actions = self.root / 'actions.jsonl'
        output = self.root / 'result.jsonl'
        settings = self.root / 'settings.json'
        settings.write_text('{}')
        actions.write_text(json.dumps({'action_id': 'git-fixture', 'kind': 'git_pushed', 'probes': [
            {'type': 'git_pushed', 'repo': str(self.root / 'missing-repo')},
        ]}) + '\n')
        r = subprocess.run([sys.executable, '-m', 'expect.cli', '--settings', str(settings), 'replay',
                            str(actions), '--out', str(output)], capture_output=True, text=True, timeout=15,
                           cwd=Path(__file__).resolve().parents[1], env=self.hermes_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(output.read_text())['state'], 'unchecked')
        self.assertEqual(json.loads(r.stdout)['surfaced_notices'], 0)

    def test_git_repo_uses_worker_environment_at_record_time(self):
        eng = self.engine()
        workspace = self.root / 'workspace with spaces'
        repo = workspace / 'repo'
        repo.mkdir(parents=True)
        records = [
            {'command': 'cd "${HERMES_KANBAN_WORKSPACE}/repo" && git push origin main'},
            {'command': 'git -C "$HERMES_KANBAN_WORKSPACE/repo" push origin main'},
            {'command': 'git push origin main', 'workdir': '$HERMES_KANBAN_WORKSPACE/repo'},
            {'command': 'cd "$REPO_SUBDIR" && git push origin main', 'workdir': str(workspace)},
        ]
        with patch.dict(os.environ, HERMES_KANBAN_WORKSPACE=str(workspace), REPO_SUBDIR='repo'):
            for i, args in enumerate(records):
                self.assertEqual(eng.record_tool_call('terminal', args, {'exit_code': 0}, str(i), now=100), 1)
        remote = {'command': f"ssh fixture.invalid 'git -C {repo} push origin main'", 'workdir': str(workspace)}
        self.assertEqual(eng.record_tool_call('terminal', remote, {'exit_code': 0}, 'remote', now=100), 0)
        with patch.dict(os.environ, HERMES_KANBAN_WORKSPACE=str(self.root / 'different-checker-env')):
            specs = [json.loads(r[0])[0] for r in eng.store.con.execute('select probes from expectations')]
            for spec in specs:
                self.assertEqual(os.path.realpath(spec['repo']), os.path.realpath(repo))

    def push_fixture(self):
        repo = self.root / 'working tree'
        sha = self.init_git_repo(repo, 'feat/v4')
        for remote in ('origin', 'fork'):
            bare = self.root / (remote + '.git')
            bare.mkdir()
            self.git(bare, 'init', '--bare', '-q')
            self.git(repo, 'remote', 'add', remote, str(bare))
        self.git(repo, 'checkout', '-qb', 'feat/v5-local')
        self.git(repo, 'commit', '--allow-empty', '-m', 'local work')
        return repo, sha

    def record_push(self, repo, *args):
        result = self.git(repo, 'push', *args)
        eng = self.engine(store=':memory:')
        cmd = shlex.join(['git', '-C', str(repo), 'push', *args])
        self.assertEqual(eng.record_tool_call('terminal', {'command': cmd},
                                            {'output': result.stderr, 'exit_code': 0}, now=100), 1)
        e, = eng.store.due(160)
        spec, = e['probes']
        self.assertEqual(os.path.realpath(spec['repo']), os.path.realpath(repo))
        return eng, spec

    def test_git_push_records_named_branch_even_when_another_branch_is_checked_out(self):
        repo, sha = self.push_fixture()
        eng, spec = self.record_push(repo, '-u', 'origin', 'feat/v4')
        self.git(repo, 'branch', '-f', 'feat/v4', 'HEAD')  # source moves before the probe runs
        stats = eng.check_due(160)
        self.assertEqual((stats['match'], stats['rechecked']), (1, 0), stats)
        self.assertEqual((spec['remote'], spec['ref'], spec['sha']), ('origin', 'refs/heads/feat/v4', sha))

    def test_git_push_records_fork_and_refspec_destination(self):
        repo, sha = self.push_fixture()
        eng, spec = self.record_push(repo, 'fork', 'feat/v4:refs/heads/ship/v4')
        stats = eng.check_due(160)
        self.assertEqual((stats['match'], stats['rechecked']), (1, 0), stats)
        self.assertEqual((spec['remote'], spec['ref'], spec['sha']), ('fork', 'refs/heads/ship/v4', sha))
        # A matching SHA on another remote or ref does not excuse a missing explicit target.
        elsewhere = {k: v for k, v in spec.items() if k != 'address'}
        self.assertIs(P.run_probe(dict(elsewhere, remote='origin'))['ok'], False)
        self.assertIsNone(P.run_probe(dict(spec, remote='origin'))['ok'])
        self.assertIs(P.run_probe(dict(spec, ref='refs/heads/wrong'))['ok'], False)

    def test_git_push_can_find_recorded_sha_on_any_remote_when_target_is_unknown(self):
        repo, sha = self.push_fixture()
        self.git(repo, 'push', 'fork', 'feat/v4')
        spec = {'type': 'git_pushed', 'repo': str(repo), 'sha': sha}
        result = P.run_probe(spec)
        self.assertIs(result['ok'], True, result)
        self.assertEqual(result['observed']['remote'], 'fork')
        self.assertIs(P.run_probe(dict(spec, sha=self.git(repo, 'rev-parse', 'HEAD').stdout.strip()))['ok'], False)

    def test_git_dry_run_does_not_record_a_push_expectation(self):
        repo, _ = self.push_fixture()
        for push in ('git push --dry-run origin feat/v4', 'git push -un fork feat/v4'):
            result = T.for_tool_call('terminal', {'command': push, 'workdir': str(repo)}, {'exit_code': 0}, 100, {})
            self.assertEqual(result, [])

    def test_git_checks_push_url_instead_of_fetch_url(self):
        repo, _ = self.push_fixture()
        push_target = self.root / 'push-only.git'
        push_target.mkdir()
        self.git(push_target, 'init', '--bare', '-q')
        self.git(repo, 'remote', 'set-url', '--push', 'fork', str(push_target))
        _, spec = self.record_push(repo, 'fork', 'feat/v4')
        self.assertIs(P.run_probe(spec)['ok'], True)
        self.git(repo, 'remote', 'set-url', '--push', 'fork', str(self.root / 'fork.git'))
        result = P.run_probe(spec)  # the push went somewhere else: neither right nor wrong
        self.assertIsNone(result['ok'])
        self.assertIn('address changed', result['error'])
        self.assertIsNone(P.run_probe(dict(spec, address=None))['ok'])
        self.assertNotIn('push-only', json.dumps(spec))

    def test_git_uses_the_address_it_compared(self):
        repo, _ = self.push_fixture()
        elsewhere = self.root / 'elsewhere.git'
        self.git(repo, 'clone', '-q', '--bare', str(self.root / 'fork.git'), str(elsewhere))
        _, spec = self.record_push(repo, 'fork', 'feat/v4')
        run, asked, reached = P.subprocess.run, [], []

        def moved(argv, **kw):  # the remote is pointed elsewhere right after its address was first read
            result = run(argv, **kw)
            reached.extend(a for a in argv if a == str(elsewhere) and 'ls-remote' in argv and '--get-url' not in argv)
            if 'get-url' in argv and not asked:
                asked.append(argv)
                run(['git', '-C', str(repo), 'remote', 'set-url', 'fork', str(elsewhere)], check=True)
            return result

        with patch.object(P.subprocess, 'run', side_effect=moved):
            P.run_probe(spec)
        self.assertEqual((len(asked), reached), (1, []))

    def test_git_does_not_apply_url_rewrite_twice_to_push_endpoint(self):
        repo, _ = self.push_fixture()
        actual = str(self.root / 'fork.git')
        wrong = str(self.root / 'origin.git')
        self.git(repo, 'remote', 'set-url', '--push', 'fork', 'fixture-push-url')
        self.git(repo, 'config', f'url.{actual}.insteadOf', 'fixture-push-url')
        self.git(repo, 'config', f'url.{wrong}.insteadOf', actual)
        _, spec = self.record_push(repo, 'fork', 'feat/v4')
        result = P.run_probe(spec)
        self.assertIs(result['ok'], True, result)

    def test_git_default_current_push_records_effective_remote_and_branch(self):
        repo, _ = self.push_fixture()
        self.git(repo, 'config', 'push.default', 'current')
        self.git(repo, 'config', 'remote.pushDefault', 'fork')
        expected = 'refs/heads/feat/v5-local'
        for args in ((), ('fork',)):
            with self.subTest(args=args):
                _, spec = self.record_push(repo, *args)
                self.assertEqual((spec.get('remote'), spec.get('ref')), ('fork', expected))
                self.assertIs(P.run_probe(spec)['ok'], True)
                self.git(repo, 'push', 'fork', 'HEAD:refs/heads/unrelated', ':' + expected)
                self.assertIs(P.run_probe(spec)['ok'], False)

    def test_git_uses_configured_push_refspec_when_destination_was_not_specified(self):
        repo, sha = self.push_fixture()
        self.git(repo, 'config', 'remote.fork.push', 'refs/heads/feat/v4:refs/heads/ship/v4')
        for args in (('fork',), ('fork', 'feat/v4')):
            with self.subTest(args=args):
                _, spec = self.record_push(repo, *args)
                self.assertEqual((spec.get('sha'), spec.get('ref')), (sha, 'refs/heads/ship/v4'))
                self.assertIs(P.run_probe(spec)['ok'], True)

    def test_git_shorthand_destination_does_not_match_a_tag_after_the_branch_disappears(self):
        repo, _ = self.push_fixture()
        _, spec = self.record_push(repo, 'fork', 'feat/v4:ship/v4')
        self.assertEqual(spec.get('ref'), 'refs/heads/ship/v4')
        self.assertIs(P.run_probe(spec)['ok'], True)
        self.git(repo, 'push', 'fork', 'feat/v4:refs/tags/ship/v4', ':refs/heads/ship/v4')
        self.assertIs(P.run_probe(spec)['ok'], False)

    def test_git_replay_does_not_invent_historical_sha_from_present_branch(self):
        repo, _ = self.push_fixture()
        self.git(repo, 'push', 'origin', 'HEAD')
        sha = self.git(repo, 'rev-parse', 'HEAD').stdout.strip()
        command = shlex.join(['git', '-C', str(repo), 'push', 'origin', 'HEAD'])
        actions = self.root / 'actions.jsonl'
        rows = [{'tool': 'terminal', 'args': {'command': command}, 'result': {'exit_code': 0}, 'ts': 1},
                {'action_id': 'legacy-fixture', 'kind': 'git_pushed', 'ts': 2,
                 'probes': [{'type': 'git_pushed', 'repo': str(repo)}]},
                {'action_id': 'enriched-fixture', 'kind': 'git_pushed', 'ts': 3,
                 'probes': [{'type': 'git_pushed', 'repo': str(repo), 'sha': sha,
                             'remote': 'origin', 'ref': 'refs/heads/feat/v5-local'}]}]
        actions.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        output = self.root / 'out.jsonl'
        settings = self.root / 'settings.json'
        settings.write_text('{}')
        r = subprocess.run([sys.executable, '-m', 'expect.cli', '--settings', str(settings), 'replay',
                            str(actions), '--out', str(output)], capture_output=True, text=True, timeout=15,
                           cwd=Path(__file__).resolve().parents[1], env=self.hermes_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([json.loads(line)['state'] for line in output.read_text().splitlines()],
                         ['unchecked', 'unchecked', 'match'])

    def test_imsg_since_includes_row_stamped_just_before_tool_start(self):
        start = P.APPLE_EPOCH + 1000
        db = self.root / 'messages.db'
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('create table message (is_sent, is_delivered, error, date, is_from_me)')
            conn.executemany('insert into message values (?, ?, ?, ?, ?)', [
                (1, 0, 0, 996 * 10**9, 1),  # four seconds before call start; sent successfully
                (0, 0, 0, 984 * 10**9, 1),  # outside the 15-second minimum lookback
            ])
        result = {'output': '{"status":"sent"}', 'exit_code': 0}
        e, = T.for_tool_call('terminal', {'command': 'imsg send --json'}, result, start + 10,
                            {'started_at': start, 'clock_skew_s': 0})
        spec, = e['probes']
        self.assertEqual(spec['type'], 'imsg_since')
        self.assertEqual(spec['since'], start - 15)
        self.assertIs(P.run_probe(dict(spec, db=str(db)))['ok'], True)

    def test_brief_reader_skips_only_the_automatic_completion_judge(self):
        report = self.root / 'brief.md'
        report.write_text('# Cron Job\n\n## Response\n\nActive: 2. Waiting: 1.\n')
        extra = [{'type': 'process', 'pattern': 'fixture-worker'}]
        brief = T.cron_run('36444a091a22', str(report), 100, extra_probes=extra, fuzzy_agent_runs=True)
        regular = T.cron_run('0123456789ab', str(report), 100, extra_probes=extra, fuzzy_agent_runs=True)
        self.assertEqual([p['type'] for p in brief['probes']], ['cron_output', 'process'])
        self.assertEqual([p['type'] for p in regular['probes']], ['cron_output', 'fuzzy', 'process'])

    def test_cron_reporter_does_not_mistake_quoted_problems_for_its_own_failure(self):
        job = 'abcdef012345'
        output_dir = self.root / 'cron'
        job_dir = output_dir / job
        job_dir.mkdir(parents=True)
        eng = self.engine(cron_output=str(output_dir), reporter_jobs=[job])
        self.assertEqual(poll_local_cron(eng, now=100), 0)
        report = job_dir / '2026-11-30_01-00-00.md'
        header = '**Mode:** no_agent (script)\n**Status:** ok\n\n## Response\n\n'
        body = 'PROBLEMS\n- other job: RuntimeError: fixture\n\nNEXT\n- no follow-up\n'
        report.write_text(header + body)
        self.assertEqual(poll_local_cron(eng, now=110), 1)
        stats = eng.check_due(110)
        self.assertEqual((stats['match'], stats['rechecked']), (1, 0), stats)

        reporter = {'type': 'cron_output', 'path': str(report), 'reporter': True}
        self.assertIs(P.run_probe(dict(reporter, reporter=False))['ok'], False)
        report.write_text(header + body + 'ValueError: reporter itself failed\n')
        self.assertIs(P.run_probe(reporter)['ok'], False)
        report.write_text(header.replace('**Status:** ok', '**Status:** script failed') + body)
        self.assertIs(P.run_probe(reporter)['observed']['loud'], True)

    def test_cron_reporter_respects_nested_headings_and_keeps_its_own_traceback(self):
        path = self.root / 'report.md'
        spec = {'type': 'cron_output', 'path': str(path), 'reporter': True}
        report = ('**Mode:** no_agent (script)\n**Status:** ok\n\n## Response\n\n'
                  '## PROBLEMS\n### Other job\n- RuntimeError: quoted\n\n')
        path.write_text(report)
        self.assertIs(P.run_probe(spec)['ok'], True)
        path.write_text(report + 'Traceback (most recent call last):\nRuntimeError: reporter crash\n')
        self.assertIs(P.run_probe(spec)['ok'], False)
        path.write_text(report + 'reporter: RuntimeError: own failure\n')
        self.assertIs(P.run_probe(spec)['ok'], False)
