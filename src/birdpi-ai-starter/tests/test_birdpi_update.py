import configparser
import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from birdpi_update import (DEFAULT_ANNOUNCE, DEFAULT_MANUAL_PATHS, DEFAULT_STEPS, EXIT_AVAILABLE,
                           EXIT_BLOCKED, EXIT_ERROR, EXIT_OK, EXIT_ROLLED_BACK, HISTORY_LIMIT,
                           BootResult, Config, State, System, UpdateError, VerifyReport, announcement,
                           boot, check, github_status, lms_rescan, main, post_github_status, verify,
                           verify_and_recover)

BRANCH = 'deploy/polly'
REPO_ROOT = Path(__file__).resolve().parents[3]


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class RepoFixture(unittest.TestCase):
    """A bare 'GitHub' repo, a dev clone that pushes to it, and a 'Pi' clone."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.origin = root / 'origin.git'
        self.dev = root / 'dev'
        self.pi = root / 'pi'
        git(root, 'init', '--quiet', '--bare', str(self.origin))
        git(root, 'init', '--quiet', '-b', 'main', str(self.dev))
        (self.dev / 'app.py').write_text('v1\n')
        git(self.dev, 'add', '.')
        git(self.dev, 'commit', '--quiet', '-m', 'v1')
        git(self.dev, 'push', '--quiet', str(self.origin), f'HEAD:refs/heads/{BRANCH}')
        git(root, 'clone', '--quiet', '--branch', BRANCH, str(self.origin), str(self.pi))
        self.config_path = root / 'update.conf'
        self.state = State(root / 'state')
        self.write_config()

    def write_config(self, **overrides):
        data = {'repo_dir': str(self.pi), 'remote_url': str(self.origin), 'branch': BRANCH,
                'state_dir': str(self.state.dir), 'announce': None,
                'github_token_file': str(self.state.dir.parent / 'no_token')}
        data.update(overrides)
        self.config_path.write_text(json.dumps(data))
        self.cfg = Config.load(self.config_path)

    def push_new_commit(self):
        (self.dev / 'app.py').write_text('v2\n')
        git(self.dev, 'commit', '--quiet', '-am', 'v2')
        git(self.dev, 'push', '--quiet', str(self.origin), f'HEAD:refs/heads/{BRANCH}')
        return git(self.dev, 'rev-parse', 'HEAD')

    def push_files(self, files):
        for name, text in files.items():
            path = self.dev / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.dev, 'add', '.')
        git(self.dev, 'commit', '--quiet', '-m', ', '.join(files))
        git(self.dev, 'push', '--quiet', str(self.origin), f'HEAD:refs/heads/{BRANCH}')
        return git(self.dev, 'rev-parse', 'HEAD')

    def head(self):
        return git(self.pi, 'rev-parse', 'HEAD')

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--config', str(self.config_path), *args])
        return code, out.getvalue(), err.getvalue()


class CheckTests(RepoFixture):
    def test_up_to_date(self):
        result = check(self.cfg)
        self.assertEqual(result.status, 'up-to-date')
        self.assertEqual(result.local, result.remote)
        self.assertEqual(result.exit_code, EXIT_OK)

    def test_update_available_does_not_touch_checkout(self):
        before = git(self.pi, 'rev-parse', 'HEAD')
        new_sha = self.push_new_commit()
        result = check(self.cfg)
        self.assertEqual(result.status, 'update-available')
        self.assertEqual((result.local, result.remote), (before, new_sha))
        self.assertEqual(result.exit_code, EXIT_AVAILABLE)
        self.assertEqual(git(self.pi, 'rev-parse', 'HEAD'), before)
        self.assertEqual((self.pi / 'app.py').read_text(), 'v1\n')

    def test_force_pushed_rollback_is_detected(self):
        old = git(self.pi, 'rev-parse', 'HEAD')
        self.push_new_commit()
        git(self.pi, 'pull', '--quiet')
        git(self.dev, 'push', '--quiet', '--force', str(self.origin), f'{old}:refs/heads/{BRANCH}')
        result = check(self.cfg)
        self.assertEqual(result.status, 'update-available')
        self.assertEqual(result.remote, old)

    def test_modified_tracked_file_blocks(self):
        self.push_new_commit()
        (self.pi / 'app.py').write_text('edited on the pi\n')
        result = check(self.cfg)
        self.assertEqual(result.status, 'blocked')
        self.assertEqual(result.modified, ['app.py'])
        self.assertEqual(result.exit_code, EXIT_BLOCKED)

    def test_untracked_files_do_not_block(self):
        self.push_new_commit()
        (self.pi / 'voice.onnx').write_text('local model')
        self.assertEqual(check(self.cfg).status, 'update-available')

    def test_unreachable_remote_is_error(self):
        self.write_config(remote_url=str(self.origin.parent / 'missing.git'))
        with self.assertRaisesRegex(UpdateError, 'git fetch failed'):
            check(self.cfg)

    def test_missing_branch_is_error(self):
        self.write_config(branch='deploy/nope')
        with self.assertRaises(UpdateError):
            check(self.cfg)

    def test_not_a_checkout_is_error(self):
        self.write_config(repo_dir=str(self.origin.parent))
        with self.assertRaisesRegex(UpdateError, 'not a git checkout'):
            check(self.cfg)


class ConfigTests(unittest.TestCase):
    def load(self, data):
        with tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False) as f:
            json.dump(data, f)
        self.addCleanup(Path(f.name).unlink)
        return Config.load(f.name)

    def test_defaults(self):
        cfg = self.load({'repo_dir': '/x', 'remote_url': 'https://example.invalid/r.git',
                         'branch': 'deploy/polly', 'unknown_key': 1})
        self.assertEqual(cfg.services, ['birdpi-tts', 'birdpi-voice'])
        self.assertEqual(cfg.health_url, 'http://127.0.0.1:8081/health')
        self.assertEqual(cfg.state_dir, Path('/var/lib/birdpi-update'))

    def test_bad_number(self):
        with self.assertRaisesRegex(UpdateError, 'invalid value'):
            self.load({'repo_dir': '/x', 'remote_url': 'u', 'branch': 'b', 'fetch_timeout': 'soon'})

    def test_missing_keys(self):
        with self.assertRaisesRegex(UpdateError, 'missing: remote_url, branch'):
            self.load({'repo_dir': '/x'})

    def test_rejects_unsafe_values(self):
        base = {'repo_dir': '/x', 'remote_url': 'https://example.invalid/r.git'}
        for branch in ('-x', 'a..b', 'a b', 'a;rm'):
            with self.subTest(branch=branch), self.assertRaises(UpdateError):
                self.load({**base, 'branch': branch})
        with self.assertRaises(UpdateError):
            self.load({**base, 'branch': 'main', 'remote_url': '--upload-pack=evil'})

    def test_unreadable_config(self):
        with self.assertRaisesRegex(UpdateError, 'cannot read config'):
            Config.load('/nonexistent/update.conf')


class CliTests(RepoFixture):
    def test_cli_reports_update(self):
        new_sha = self.push_new_commit()
        code, out, _ = self.run_cli('check')
        self.assertEqual(code, EXIT_AVAILABLE)
        self.assertIn('status=update-available', out)
        self.assertIn(f'remote={new_sha}', out)

    def test_cli_error_exit_code(self):
        self.write_config(remote_url=str(self.origin.parent / 'missing.git'))
        code, out, err = self.run_cli('check')
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(out, '')
        self.assertIn('error:', err)

    def test_cli_boot_applies(self):
        new_sha = self.push_new_commit()
        code, out, _ = self.run_cli('boot')
        self.assertEqual(code, EXIT_OK)
        self.assertIn('status=applied', out)
        self.assertEqual(git(self.pi, 'rev-parse', 'HEAD'), new_sha)

    def test_cli_boot_blocked_exit_code(self):
        self.push_new_commit()
        (self.pi / 'app.py').write_text('edited on the pi\n')
        code, out, _ = self.run_cli('boot')
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertIn('modified=app.py', out)

    def test_cli_refuses_concurrent_run(self):
        with self.state.lock():
            code, _, err = self.run_cli('boot')
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn('another birdpi-update is running', err)

    def test_cli_verify_records_last_good(self):
        self.state.update(pending_verify=True)
        with mock.patch('birdpi_update.System', return_value=FakeSystem()):
            code, out, _ = self.run_cli('verify')
        head = git(self.pi, 'rev-parse', 'HEAD')
        self.assertEqual(code, EXIT_OK)
        self.assertIn('status=healthy', out)
        self.assertIn(f'current={head}', out)
        st = self.state.load()
        self.assertEqual((st['last_good'], st['pending_verify']), (head, False))

    def test_cli_verify_unhealthy(self):
        fake = FakeSystem(states=lambda name, t: ('failed', 0))
        with mock.patch('birdpi_update.System', return_value=fake):
            code, out, _ = self.run_cli('verify')
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn('problems=birdpi-tts is failed', out)
        self.assertIn('birdpi-tts is failed', self.state.load()['history'][-1]['problems'])

    def test_cli_status_prints_state(self):
        self.state.update(current='abc')
        code, out, _ = self.run_cli('status')
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(out)['current'], 'abc')


class HistoryTests(RepoFixture):
    def test_boot_and_verify_are_recorded(self):
        new_sha = self.push_new_commit()
        self.run_cli('boot')
        with mock.patch('birdpi_update.System', return_value=FakeSystem()):
            self.run_cli('verify')
        boot_entry, verify_entry = self.state.load()['history']
        self.assertEqual((boot_entry['command'], boot_entry['status'], boot_entry['remote']),
                         ('boot', 'applied', new_sha))
        self.assertEqual((verify_entry['command'], verify_entry['status']), ('verify', 'healthy'))
        self.assertIn('at', boot_entry)
        self.assertNotIn('error', boot_entry)

    def test_errors_are_recorded(self):
        self.write_config(remote_url=str(self.origin.parent / 'missing.git'))
        self.run_cli('boot')
        entry = self.state.load()['history'][-1]
        self.assertEqual(entry['status'], 'error')
        self.assertIn('git fetch failed', entry['error'])

    def test_history_is_capped(self):
        for _ in range(HISTORY_LIMIT + 5):
            self.state.record('boot', status='up-to-date')
        self.assertEqual(len(self.state.load()['history']), HISTORY_LIMIT)


class BootTests(RepoFixture):
    def test_up_to_date_changes_nothing(self):
        before = self.head()
        result = boot(self.cfg, self.state)
        self.assertEqual(result.status, 'up-to-date')
        self.assertEqual(self.head(), before)
        self.assertNotIn('applying', self.state.load())

    def test_applies_update_and_records_previous(self):
        old = self.head()
        new = self.push_new_commit()
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.local, result.remote), ('applied', old, new))
        self.assertEqual(self.head(), new)
        self.assertEqual((self.pi / 'app.py').read_text(), 'v2\n')
        st = self.state.load()
        self.assertEqual((st['previous'], st['current'], st['applying'], st['pending_verify']),
                         (old, new, None, True))

    def test_blocked_keeps_local_edit(self):
        before = self.head()
        self.push_new_commit()
        (self.pi / 'app.py').write_text('edited on the pi\n')
        result = boot(self.cfg, self.state)
        self.assertEqual(result.status, 'blocked')
        self.assertEqual(self.head(), before)
        self.assertEqual((self.pi / 'app.py').read_text(), 'edited on the pi\n')

    def test_offline_keeps_current_release(self):
        before = self.head()
        self.push_new_commit()
        self.write_config(remote_url=str(self.origin.parent / 'missing.git'))
        with self.assertRaises(UpdateError):
            boot(self.cfg, self.state)
        self.assertEqual(self.head(), before)

    def simulate_power_cut_mid_apply(self):
        old = self.head()
        new = self.push_new_commit()
        check(self.cfg)
        self.state.update(applying=new, previous=old)
        (self.pi / 'app.py').write_text('half-writ')
        return old, new

    def test_resumes_interrupted_apply(self):
        old, new = self.simulate_power_cut_mid_apply()
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.resumed), ('up-to-date', new))
        self.assertEqual(self.head(), new)
        self.assertEqual((self.pi / 'app.py').read_text(), 'v2\n')
        st = self.state.load()
        self.assertEqual((st['previous'], st['applying'], st['pending_verify']), (old, None, True))

    def test_resumes_interrupted_apply_while_offline(self):
        _, new = self.simulate_power_cut_mid_apply()
        self.write_config(remote_url=str(self.origin.parent / 'missing.git'))
        with self.assertRaises(UpdateError):
            boot(self.cfg, self.state)
        self.assertEqual(self.head(), new)
        self.assertEqual((self.pi / 'app.py').read_text(), 'v2\n')
        self.assertIsNone(self.state.load()['applying'])

    def test_corrupt_state_file_is_ignored(self):
        self.state.dir.mkdir(parents=True)
        self.state.path.write_text('{"applyi')
        self.assertEqual(boot(self.cfg, self.state).status, 'up-to-date')


class FakeSystem:
    """Clock-driven fake: `states(name, t)` -> (ActiveState, NRestarts); `http(t)` -> bool."""

    def __init__(self, states=None, http=None):
        self.t = 0.0
        self.states = states or (lambda name, t: ('active', 0))
        self.http = http or (lambda t: True)
        self.restarted = []

    def restart(self, names):
        self.restarted.append(list(names))

    def service(self, name):
        return self.states(name, self.t)

    def http_ok(self, url):
        return self.http(self.t)

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class VerifyTests(unittest.TestCase):
    def cfg(self, **kw):
        return Config(repo_dir='/x', remote_url='u', branch='b',
                      **{'verify_timeout': 30, 'settle_seconds': 10, **kw})

    def test_healthy_immediately(self):
        result = verify(self.cfg(), FakeSystem())
        self.assertTrue(result.healthy)
        self.assertEqual(result.exit_code, EXIT_OK)

    def test_waits_for_slow_start(self):
        fake = FakeSystem(states=lambda n, t: ('active' if t >= 12 else 'activating', 0),
                          http=lambda t: t >= 16)
        self.assertTrue(verify(self.cfg(), fake).healthy)
        self.assertGreaterEqual(fake.t, 26)

    def test_never_starts(self):
        fake = FakeSystem(states=lambda n, t: ('failed', 0) if n == 'birdpi-voice' else ('active', 0))
        result = verify(self.cfg(), fake)
        self.assertFalse(result.healthy)
        self.assertEqual(result.problems, ['birdpi-voice is failed'])
        self.assertEqual(result.exit_code, EXIT_ERROR)
        self.assertLessEqual(fake.t, 32)

    def test_restart_loop_during_settle(self):
        fake = FakeSystem(states=lambda n, t: ('active', int(t // 6)) if n == 'birdpi-voice' else ('active', 0))
        result = verify(self.cfg(), fake)
        self.assertFalse(result.healthy)
        self.assertIn('birdpi-voice restarted', result.problems[0])

    def test_restarts_before_settling_are_tolerated(self):
        fake = FakeSystem(states=lambda n, t: ('active', 3) if t >= 4 else ('activating', min(int(t), 3)))
        self.assertTrue(verify(self.cfg(), fake).healthy)

    def test_health_endpoint_down(self):
        result = verify(self.cfg(), FakeSystem(http=lambda t: False))
        self.assertFalse(result.healthy)
        self.assertEqual(result.problems, ['http://127.0.0.1:8081/health not OK'])

    def test_health_url_optional(self):
        self.assertTrue(verify(self.cfg(health_url=None), FakeSystem(http=lambda t: False)).healthy)


class SystemTests(unittest.TestCase):
    def test_parses_systemctl_show(self):
        done = subprocess.CompletedProcess([], 0, stdout='NRestarts=2\nActiveState=active\n')
        with mock.patch('birdpi_update.subprocess.run', return_value=done) as run:
            self.assertEqual(System().service('birdpi-voice'), ('active', 2))
        self.assertEqual(run.call_args.args[0][-1], 'birdpi-voice')

    def test_unknown_service(self):
        done = subprocess.CompletedProcess([], 0, stdout='')
        with mock.patch('birdpi_update.subprocess.run', return_value=done):
            self.assertEqual(System().service('nope'), ('unknown', 0))

    def test_http_ok(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == '/health' else 500)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_address[1]}'
        self.assertTrue(System().http_ok(f'{base}/health'))
        self.assertFalse(System().http_ok(f'{base}/broken'))
        self.assertFalse(System().http_ok('http://127.0.0.1:1/health'))


def log_step(name, log, paths, **extra):
    """Step that appends '<name> <cwd>' to `log`."""
    code = 'import os, sys; open(sys.argv[1], "a").write(sys.argv[2] + " " + os.getcwd() + "\\n")'
    return {'name': name, 'paths': paths, 'command': [sys.executable, '-c', code, str(log), name], **extra}


# Fails while requirements.txt says "broken", like pip on a bad pin.
FAILING_DEPS = [sys.executable, '-c', 'import sys; sys.exit("broken" in open("requirements.txt").read())']


class StepTests(RepoFixture):
    def setUp(self):
        super().setUp()
        self.log = self.state.dir.parent / 'steps.log'
        self.write_config(steps=[log_step('deps', self.log, ['requirements.txt']),
                                 log_step('music', self.log, ['music/'], cwd='music')],
                          manual_paths=['setup.sh'])

    def ran(self):
        return [line.split()[0] for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_unrelated_change_runs_nothing(self):
        self.push_new_commit()
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.steps, self.ran()), ('applied', [], []))

    def test_only_matching_steps_run_in_order_and_cwd(self):
        self.push_files({'music/new_song/song.mp3': 'x', 'requirements.txt': 'vosk\n'})
        result = boot(self.cfg, self.state)
        self.assertEqual(result.steps, ['deps', 'music'])
        self.assertEqual(self.ran(), ['deps', 'music'])
        music_cwd = self.log.read_text().splitlines()[1].split(' ', 1)[1]
        self.assertEqual(Path(music_cwd).resolve(), (self.pi / 'music').resolve())

    def test_manual_paths_are_reported_not_run(self):
        self.push_files({'setup.sh': 'echo hi\n'})
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.manual), ('applied', ['setup.sh']))
        self.assertEqual(self.state.load()['needs_manual'], ['setup.sh'])

    def test_optional_step_failure_is_a_warning(self):
        self.write_config(steps=[{'name': 'rescan', 'paths': ['music/'], 'required': False,
                                  'command': [sys.executable, '-c', 'raise SystemExit("LMS down")']}])
        new = self.push_files({'music/a.mp3': 'x'})
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, self.head()), ('applied', new))
        self.assertIn('LMS down', result.warnings[0])

    def test_required_step_failure_reverts_before_app_starts(self):
        self.push_files({'requirements.txt': 'vosk\n'})
        good = boot(self.cfg, self.state).remote
        self.write_config(steps=[{'name': 'deps', 'paths': ['requirements.txt'], 'command': FAILING_DEPS}])
        bad = self.push_files({'requirements.txt': 'broken\n'})

        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.exit_code), ('rolled-back', EXIT_ROLLED_BACK))
        self.assertIn('step deps failed', result.error)
        self.assertNotIn('revert also failed', result.error)
        self.assertEqual(self.head(), good)
        self.assertEqual((self.pi / 'requirements.txt').read_text(), 'vosk\n')
        st = self.state.load()
        self.assertEqual((st['bad'], st['current'], st['applying'], st['pending_verify']),
                         (bad, good, None, False))

        self.assertEqual(boot(self.cfg, self.state).status, 'skipped-bad')
        self.assertEqual(self.head(), good)

        fixed = self.push_files({'requirements.txt': 'vosk==1\n'})
        self.assertEqual(boot(self.cfg, self.state).status, 'applied')
        self.assertEqual(self.head(), fixed)


class RollbackTests(RepoFixture):
    """Health depends on the checked-out app.py: 'v2' is the broken release."""

    def setUp(self):
        super().setUp()
        self.log = self.state.dir.parent / 'steps.log'
        self.write_config(verify_timeout=10, settle_seconds=5,
                          steps=[log_step('deps', self.log, ['requirements.txt'])])
        self.fake = FakeSystem(states=lambda name, t: ('failed', 0) if self.broken() else ('active', 0))

    def broken(self):
        return (self.pi / 'app.py').read_text() == 'v2\n'

    def test_healthy_update_becomes_last_good(self):
        verify_and_recover(self.cfg, self.state, self.fake)
        v3 = self.push_files({'app.py': 'v3\n'})
        boot(self.cfg, self.state)
        report = verify_and_recover(self.cfg, self.state, self.fake)
        self.assertEqual((report.status, report.current), ('healthy', v3))
        self.assertEqual(self.state.load()['last_good'], v3)

    def test_broken_update_rolls_back_to_last_good(self):
        v1 = self.head()
        verify_and_recover(self.cfg, self.state, self.fake)
        v2 = self.push_new_commit()
        boot(self.cfg, self.state)

        report = verify_and_recover(self.cfg, self.state, self.fake)
        self.assertEqual((report.status, report.current, report.bad), ('rolled-back', v1, v2))
        self.assertEqual(report.exit_code, EXIT_ROLLED_BACK)
        self.assertEqual(self.head(), v1)
        self.assertEqual(self.fake.restarted, [['birdpi-tts', 'birdpi-voice']])
        st = self.state.load()
        self.assertEqual((st['bad'], st['last_good'], st['current'], st['pending_verify']),
                         (v2, v1, v1, False))

        self.assertEqual(boot(self.cfg, self.state).status, 'skipped-bad')
        v3 = self.push_files({'app.py': 'v3\n'})
        self.assertEqual(boot(self.cfg, self.state).status, 'applied')
        self.assertEqual(verify_and_recover(self.cfg, self.state, self.fake).current, v3)

    def test_first_deploy_rolls_back_to_previous(self):
        v1 = self.head()
        self.push_new_commit()
        boot(self.cfg, self.state)
        report = verify_and_recover(self.cfg, self.state, self.fake)
        self.assertEqual((report.status, self.head()), ('rolled-back', v1))

    def test_rollback_reruns_steps_for_the_old_files(self):
        verify_and_recover(self.cfg, self.state, self.fake)
        self.push_files({'app.py': 'v2\n', 'requirements.txt': 'new\n'})
        boot(self.cfg, self.state)
        verify_and_recover(self.cfg, self.state, self.fake)
        self.assertEqual(len(self.log.read_text().splitlines()), 2)
        self.assertFalse((self.pi / 'requirements.txt').exists())

    def test_no_rollback_without_a_fresh_update(self):
        before = self.head()
        fake = FakeSystem(states=lambda name, t: ('failed', 0))
        report = verify_and_recover(self.cfg, self.state, fake)
        self.assertEqual((report.status, report.exit_code), ('unhealthy', EXIT_ERROR))
        self.assertEqual((self.head(), fake.restarted), (before, []))

    def test_both_versions_unhealthy_is_not_blamed_on_the_update(self):
        v1 = self.head()
        verify_and_recover(self.cfg, self.state, self.fake)
        self.push_new_commit()
        boot(self.cfg, self.state)
        mic_unplugged = FakeSystem(states=lambda name, t: ('failed', 0))
        report = verify_and_recover(self.cfg, self.state, mic_unplugged)
        self.assertEqual((report.status, report.current), ('unhealthy', v1))
        self.assertIn('after rollback: birdpi-tts is failed', report.problems)
        self.assertIsNone(self.state.load()['bad'])
        self.assertEqual(boot(self.cfg, self.state).status, 'applied')


class LmsRescanTests(unittest.TestCase):
    def test_sends_rescan(self):
        received = []
        server = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(server.close)

        def serve():
            conn, _ = server.accept()
            with conn:
                received.append(conn.recv(64))
                conn.sendall(b'rescan\n')

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        lms_rescan('127.0.0.1', server.getsockname()[1], wait=5)
        thread.join(5)
        self.assertEqual(received, [b'rescan\n'])

    def test_gives_up_when_lms_is_down(self):
        with self.assertRaisesRegex(UpdateError, 'unreachable'):
            lms_rescan('127.0.0.1', 1, wait=0)


class DefaultConfigTests(unittest.TestCase):
    def test_default_step_and_manual_paths_exist_in_repo(self):
        for pattern in [p for s in DEFAULT_STEPS for p in s['paths']] + DEFAULT_MANUAL_PATHS:
            with self.subTest(pattern=pattern):
                self.assertTrue((REPO_ROOT / pattern).exists())
        for step in DEFAULT_STEPS:
            if 'cwd' in step:
                self.assertTrue((REPO_ROOT / step['cwd']).is_dir())

    def test_invalid_step_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'command list required'):
            Config(repo_dir='/x', remote_url='u', branch='b', steps=[{'name': 'x', 'paths': []}])
        with self.assertRaisesRegex(ValueError, 'step needs'):
            Config(repo_dir='/x', remote_url='u', branch='b', steps=[{'command': ['true']}])

    def test_default_announce_targets_the_bridge(self):
        self.assertTrue((REPO_ROOT / DEFAULT_ANNOUNCE['cwd'] / DEFAULT_ANNOUNCE['command'][1]).is_file())

    def test_github_repo_from_remote_url(self):
        for url in ('https://github.com/emricht32/SquawkersMccaw.git', 'git@github.com:emricht32/SquawkersMccaw.git',
                    'https://github.com/emricht32/SquawkersMccaw'):
            with self.subTest(url=url):
                self.assertEqual(Config(repo_dir='/x', remote_url=url, branch='b').github_repo,
                                 'emricht32/SquawkersMccaw')
        self.assertIsNone(Config(repo_dir='/x', remote_url='/tmp/origin.git', branch='b').github_repo)
        with self.assertRaisesRegex(ValueError, 'owner/name'):
            Config(repo_dir='/x', remote_url='u', branch='b', github_repo='a/b/../c')


def boot_result(status, **kw):
    return BootResult(status, local='old', remote='new', **kw)


def verify_report(status, fresh=True, **kw):
    return VerifyReport(status, current='cur', checked='chk', fresh=fresh, **kw)


class GithubStatusMappingTests(unittest.TestCase):
    def test_boot(self):
        self.assertEqual(github_status('boot', boot_result('applied'))[:2], ('new', 'pending'))
        self.assertEqual(github_status('boot', boot_result('rolled-back', error='step deps failed')),
                         ('new', 'failure', 'Install failed, Polly kept the old version: step deps failed'))
        self.assertEqual(github_status('boot', boot_result('blocked', modified=['a.py']))[1:],
                         ('failure', 'Not installed, local edits on Polly: a.py'))
        for status in ('up-to-date', 'skipped-bad'):
            self.assertIsNone(github_status('boot', boot_result(status)))

    def test_verify(self):
        self.assertEqual(github_status('verify', verify_report('healthy')), ('chk', 'success', 'Healthy on Polly'))
        self.assertIn('needs manual setup: setup.sh',
                      github_status('verify', verify_report('healthy', manual=['setup.sh']))[2])
        self.assertEqual(github_status('verify', verify_report('rolled-back', problems=['voice is failed'])),
                         ('chk', 'failure', 'Rolled back: voice is failed'))
        self.assertEqual(github_status('verify', verify_report('unhealthy', problems=['x']))[1], 'failure')
        self.assertIsNone(github_status('verify', verify_report('healthy', fresh=False)))
        self.assertIsNone(github_status('verify', verify_report('unhealthy', fresh=False, problems=['x'])))


class AnnouncementTests(unittest.TestCase):
    def test_messages(self):
        self.assertEqual(announcement('verify', verify_report('healthy'), None), 'Update installed.')
        self.assertIn('need a human', announcement('verify', verify_report('healthy', manual=['s']), None))
        self.assertIn('went back', announcement('verify', verify_report('rolled-back'), None))
        self.assertIn('still on the old version',
                      announcement('verify', verify_report('healthy', fresh=False), 'rolled-back'))
        self.assertIn('changed my files', announcement('verify', verify_report('healthy', fresh=False), 'blocked'))

    def test_silent_when_nothing_happened(self):
        for last_boot in (None, 'up-to-date', 'skipped-bad', 'error'):
            self.assertIsNone(announcement('verify', verify_report('healthy', fresh=False), last_boot))
        self.assertIsNone(announcement('verify', verify_report('unhealthy'), None))
        self.assertIsNone(announcement('boot', boot_result('applied'), None))


class FakeGithub:
    """Local stand-in for POST /repos/{repo}/statuses/{sha}."""

    def __init__(self, test, code=201):
        self.posts = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                outer.posts.append({'path': self.path, 'auth': self.headers['Authorization'], **body})
                self.send_response(code)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'


class PostStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = Path(tmp.name) / 'token'
        self.token.write_text('s3cret\n')

    def cfg(self, api, **kw):
        return Config(repo_dir='/x', remote_url='https://github.com/o/r.git', branch='b',
                      github_api=api, github_token_file=self.token, **kw)

    def test_posts_status(self):
        gh = FakeGithub(self)
        self.assertTrue(post_github_status(self.cfg(gh.url), 'abc123', 'success', 'x' * 200))
        post = gh.posts[0]
        self.assertEqual(post['path'], '/repos/o/r/statuses/abc123')
        self.assertEqual(post['auth'], 'Bearer s3cret')
        self.assertEqual((post['state'], post['context'], len(post['description'])), ('success', 'birdpi/polly', 140))

    def test_no_token_skips(self):
        gh = FakeGithub(self)
        self.token.unlink()
        self.assertFalse(post_github_status(self.cfg(gh.url), 'abc', 'success', 'd'))
        self.assertEqual(gh.posts, [])

    def test_http_error_does_not_leak_token(self):
        gh = FakeGithub(self, code=401)
        with self.assertRaisesRegex(UpdateError, 'GitHub status not posted') as ctx:
            post_github_status(self.cfg(gh.url), 'abc', 'success', 'd')
        self.assertNotIn('s3cret', str(ctx.exception))

    def test_unreachable_api(self):
        with self.assertRaises(UpdateError):
            post_github_status(self.cfg('http://127.0.0.1:1'), 'abc', 'success', 'd')


class NotifyCliTests(RepoFixture):
    """boot/verify through main(): GitHub statuses + Polly's line, never failing the update."""

    def setUp(self):
        super().setUp()
        self.gh = FakeGithub(self)
        token = self.state.dir.parent / 'token'
        token.write_text('t0k\n')
        self.said = self.state.dir.parent / 'said.txt'
        speak = 'import sys; open(sys.argv[1], "a").write(sys.argv[2] + "\\n")'
        self.write_config(github_api=self.gh.url, github_repo='o/r', github_token_file=str(token),
                          announce={'command': [sys.executable, '-c', speak, str(self.said)]})

    def verify_cli(self, fake=None):
        with mock.patch('birdpi_update.System', return_value=fake or FakeSystem()):
            return self.run_cli('verify')

    def test_update_cycle_posts_pending_then_success_and_announces(self):
        new = self.push_new_commit()
        self.run_cli('boot')
        code, _, _ = self.verify_cli()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual([(p['path'].rsplit('/', 1)[1], p['state']) for p in self.gh.posts],
                         [(new, 'pending'), (new, 'success')])
        self.assertEqual(self.said.read_text(), 'Update installed.\n')

    def test_quiet_boot_posts_and_says_nothing(self):
        self.run_cli('boot')
        self.verify_cli()
        self.assertEqual(self.gh.posts, [])
        self.assertFalse(self.said.exists())

    def test_blocked_is_reported_on_the_pushed_commit(self):
        new = self.push_new_commit()
        (self.pi / 'app.py').write_text('edited on the pi\n')
        self.run_cli('boot')
        self.verify_cli()
        self.assertEqual((self.gh.posts[0]['path'].rsplit('/', 1)[1], self.gh.posts[0]['state']), (new, 'failure'))
        self.assertEqual(self.said.read_text(), 'Update skipped. Someone changed my files.\n')

    def test_notify_failures_are_warnings_only(self):
        self.write_config(github_api='http://127.0.0.1:1', github_repo='o/r',
                          github_token_file=str(self.state.dir.parent / 'token'),
                          announce={'command': [sys.executable, '-c', 'raise SystemExit("TTS down")']})
        self.push_new_commit()
        code, out, _ = self.run_cli('boot')
        self.assertEqual(code, EXIT_OK)
        self.assertIn('notify_warning=GitHub status not posted', out)
        code, out, _ = self.verify_cli()
        self.assertEqual(code, EXIT_OK)
        self.assertIn('TTS down', out)
        self.assertIn('notify_warnings', self.state.load()['history'][-1])


STARTER = REPO_ROOT / 'src' / 'birdpi-ai-starter'


def read_unit(name):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(STARTER / 'systemd' / name)
    return parser


class UnitFileTests(unittest.TestCase):
    def test_boot_unit_runs_before_the_app(self):
        unit = read_unit('birdpi-update.service')
        app_units = {f'{s}.service' for s in Config(repo_dir='/x', remote_url='u', branch='b').services}
        self.assertEqual(set(unit['Unit']['Before'].split()), app_units)
        self.assertIn('network-online.target', unit['Unit']['After'])
        self.assertEqual(unit['Service']['Type'], 'oneshot')
        self.assertTrue(unit['Service']['ExecStart'].endswith('/usr/local/sbin/birdpi-update boot'))
        self.assertIn('TimeoutStartSec', unit['Service'])
        self.assertNotIn('Requires', unit['Unit'])
        self.assertEqual(unit['Install']['WantedBy'], 'multi-user.target')

    def test_verify_unit_runs_after_the_app(self):
        unit = read_unit('birdpi-update-verify.service')
        after = set(unit['Unit']['After'].split())
        self.assertLessEqual({'birdpi-update.service', 'birdpi-tts.service', 'birdpi-voice.service'}, after)
        self.assertEqual(unit['Service']['Type'], 'exec')
        self.assertTrue(unit['Service']['ExecStart'].endswith('/usr/local/sbin/birdpi-update verify'))
        self.assertEqual(unit['Install']['WantedBy'], 'multi-user.target')


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def install(self, *args):
        return subprocess.run(['bash', str(STARTER / 'install_updater.sh'), '--prefix', str(self.root), *args],
                              capture_output=True, text=True)

    def test_installs_files_and_config(self):
        r = self.install('--user', 'tester')
        self.assertEqual(r.returncode, 0, r.stderr)
        sbin = self.root / 'usr/local/sbin/birdpi-update'
        self.assertEqual(sbin.read_bytes(), (STARTER / 'birdpi_update.py').read_bytes())
        self.assertTrue(os.access(sbin, os.X_OK))
        for unit in ('birdpi-update.service', 'birdpi-update-verify.service'):
            self.assertTrue((self.root / 'etc/systemd/system' / unit).is_file())
        conf_path = self.root / 'etc/birdpi/update.conf'
        self.assertEqual(stat.S_IMODE(conf_path.stat().st_mode), 0o600)
        cfg = Config.load(conf_path)
        self.assertEqual((cfg.repo_dir, cfg.branch, cfg.run_as, cfg.github_repo),
                         (REPO_ROOT, 'deploy/polly', 'tester', 'emricht32/SquawkersMccaw'))
        self.assertIn('Storage=persistent', (self.root / 'etc/systemd/journald.conf.d/birdpi.conf').read_text())
        self.assertFalse((self.root / 'etc/birdpi/github_token').exists())

    def test_rerun_keeps_edited_config_and_installs_token(self):
        self.install('--user', 'tester')
        conf_path = self.root / 'etc/birdpi/update.conf'
        conf_path.write_text(conf_path.read_text().replace('deploy/polly', 'deploy/custom'))
        token = self.root / 'token.txt'
        token.write_text('t\n')
        r = self.install('--user', 'tester', '--github-token-file', str(token))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Config.load(conf_path).branch, 'deploy/custom')
        installed = self.root / 'etc/birdpi/github_token'
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o600)

    def test_requires_a_non_root_user(self):
        for args in ((), ('--user', 'root')):
            with self.subTest(args=args):
                env_free = subprocess.run(['env', '-u', 'SUDO_USER', 'bash', str(STARTER / 'install_updater.sh'),
                                           '--prefix', str(self.root), *args], capture_output=True, text=True)
                self.assertEqual(env_free.returncode, 2)
                self.assertIn('--user', env_free.stderr)


if __name__ == '__main__':
    unittest.main()
