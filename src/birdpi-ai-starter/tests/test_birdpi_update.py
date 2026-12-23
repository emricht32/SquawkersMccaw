import configparser
import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from birdpi_update import (DEFAULT_ANNOUNCE, DEFAULT_MANUAL_PATHS, EXIT_AVAILABLE, EXIT_BLOCKED,
                           EXIT_ERROR, EXIT_OK, EXIT_ROLLED_BACK, HISTORY_LIMIT, SELF_FILE, SELF_UNITS,
                           BootResult, Config, State, System, UpdateError, VerifyReport, announcement,
                           boot, check, main, verify, verify_and_recover)

BRANCH = 'deploy/polly'
REPO_ROOT = Path(__file__).resolve().parents[3]
STARTER = REPO_ROOT / 'src' / 'birdpi-ai-starter'


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class FakeSystem:
    """Clock-driven fake: `states(name, t)` -> (ActiveState, NRestarts); `http`/`speech`/`heartbeat` take t."""

    def __init__(self, states=None, http=None, stop_error=None, start_error=None, speech=None, heartbeat=None,
                 undervoltage=False):
        self.t = 0.0
        self.under = undervoltage
        self.states = states or (lambda name, t: ('active', 0))
        self.http = http or (lambda t: True)
        self.speech = speech or (lambda t: True)
        self.heartbeat = heartbeat or (lambda t: 1.0)
        self.stop_error, self.start_error = stop_error, start_error
        self.calls = []
        self.speech_checks = 0

    def service(self, name):
        return self.states(name, self.t)

    def http_ok(self, url, timeout=5.0):
        if '/health/speech' in url:
            self.speech_checks += 1
            return self.speech(self.t)
        return self.http(self.t)

    def heartbeat_age(self, path):
        return self.heartbeat(self.t)

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds

    def stop(self, names):
        self.calls.append(('stop', list(names)))
        if self.stop_error:
            raise UpdateError(self.stop_error)

    def start(self, names):
        self.calls.append(('start', list(names)))
        if self.start_error:
            raise UpdateError(self.start_error)

    def daemon_reload(self):
        self.calls.append(('daemon-reload',))

    def undervoltage(self):
        return self.under


class RepoFixture(unittest.TestCase):
    """A bare 'GitHub' repo, a dev clone that pushes to it, and a 'Pi' clone."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin = self.root / 'origin.git'
        self.dev = self.root / 'dev'
        self.pi = self.root / 'pi'
        git(self.root, 'init', '--quiet', '--bare', str(self.origin))
        git(self.root, 'init', '--quiet', '-b', 'main', str(self.dev))
        (self.dev / 'app.py').write_text('v1\n')
        (self.dev / '.gitignore').write_text('local.json\ndata/\n')
        git(self.dev, 'add', '.')
        git(self.dev, 'commit', '--quiet', '-m', 'v1')
        git(self.dev, 'push', '--quiet', str(self.origin), f'HEAD:refs/heads/{BRANCH}')
        git(self.root, 'clone', '--quiet', '--branch', BRANCH, str(self.origin), str(self.pi))
        self.v1 = self.head()
        self.config_path = self.root / 'update.conf'
        self.state = State(self.root / 'state')
        self.write_config()
        # v1 has passed verify: updates may be stacked on it.
        self.state.update(last_good=self.v1)

    def write_config(self, **overrides):
        data = {'repo_dir': str(self.pi), 'remote_url': str(self.origin), 'branch': BRANCH,
                'state_dir': str(self.state.dir), 'announce': None, 'verify_timeout': 10,
                'settle_seconds': 4, 'self_path': None, 'units_dir': None}
        data.update(overrides)
        self.config_path.write_text(json.dumps(data))
        self.cfg = Config.load(self.config_path)

    def push(self, files, force_from=None):
        for name, text in files.items():
            path = self.dev / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.dev, 'add', '-f', '.')
        git(self.dev, 'commit', '--quiet', '-m', ', '.join(files))
        git(self.dev, 'push', '--quiet', str(self.origin), f'HEAD:refs/heads/{BRANCH}')
        return git(self.dev, 'rev-parse', 'HEAD')

    def push_v2(self):
        return self.push({'app.py': 'v2\n'})

    def push_removal(self, name, files):
        git(self.dev, 'rm', '--quiet', name)
        return self.push(files)

    def install_verified(self, files):
        """Push `files`, install them and pass verify, so they become the new baseline."""
        sha = self.push(files)
        boot(self.cfg, self.state)
        verify_and_recover(self.cfg, self.state, FakeSystem())
        return sha

    def head(self):
        return git(self.pi, 'rev-parse', 'HEAD')

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--config', str(self.config_path), *args])
        return code, out.getvalue(), err.getvalue()

    def go_offline(self):
        self.write_config(remote_url=str(self.root / 'missing.git'))


class ConfigTests(unittest.TestCase):
    def load(self, data):
        base = {'repo_dir': '/x', 'remote_url': 'https://github.com/o/r.git', 'branch': 'deploy/polly'}
        with tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False) as f:
            json.dump({**base, **data}, f)
        self.addCleanup(Path(f.name).unlink)
        return Config.load(f.name)

    def test_defaults(self):
        cfg = self.load({'unknown_key': 1})
        self.assertEqual(cfg.services, ['birdpi-tts', 'birdpi-voice'])
        self.assertEqual(cfg.health_url, 'http://127.0.0.1:8081/health')
        self.assertEqual(cfg.speech_url, 'http://127.0.0.1:8081/health/speech?bird=polly')
        self.assertEqual(cfg.voice_heartbeat, 'src/birdpi-ai-starter/data/voice.heartbeat')
        self.assertEqual(cfg.state_dir, Path('/var/lib/birdpi-update'))

    def test_configs_from_older_releases_still_load(self):
        self.load({'github_repo': 'o/r', 'github_token_file': '/etc/birdpi/github_token'})

    def test_missing_keys(self):
        with tempfile.NamedTemporaryFile('w', suffix='.conf', delete=False) as f:
            json.dump({'repo_dir': '/x'}, f)
        self.addCleanup(Path(f.name).unlink)
        with self.assertRaisesRegex(UpdateError, 'missing: remote_url, branch'):
            Config.load(f.name)

    def test_branch_validated_by_git(self):
        for branch in ('-x', 'a..b', 'a b', 'a~1', 'a:b', 'x.lock', '/x'):
            with self.subTest(branch=branch), self.assertRaisesRegex(UpdateError, 'invalid branch'):
                self.load({'branch': branch})

    def test_remote_must_be_https_or_absolute_path(self):
        for url in ('--upload-pack=evil', 'ssh://host/r.git', 'git@github.com:o/r.git', 'file:x', 'relative/r'):
            with self.subTest(url=url), self.assertRaisesRegex(UpdateError, 'remote_url'):
                self.load({'remote_url': url})
        self.assertEqual(self.load({'remote_url': '/srv/mirror.git'}).remote_url, '/srv/mirror.git')

    def test_bad_values(self):
        with self.assertRaisesRegex(UpdateError, 'invalid value'):
            self.load({'fetch_timeout': 'soon'})
        with self.assertRaisesRegex(UpdateError, 'announce'):
            self.load({'announce': {'command': []}})
        with self.assertRaisesRegex(UpdateError, 'cannot read config'):
            Config.load('/nonexistent/update.conf')

    def test_default_paths_exist_in_repo(self):
        for pattern in DEFAULT_MANUAL_PATHS:
            with self.subTest(pattern=pattern):
                self.assertTrue((REPO_ROOT / pattern).exists())
        self.assertTrue((REPO_ROOT / DEFAULT_ANNOUNCE['cwd'] / DEFAULT_ANNOUNCE['command'][1]).is_file())
        self.assertTrue((REPO_ROOT / SELF_FILE).is_file())
        for unit in SELF_UNITS:
            self.assertTrue((STARTER / 'systemd' / unit).is_file(), unit)

    def test_libraries_and_updater_no_longer_need_a_human(self):
        for path in ('libraries/polly_greetings.json', 'birdpi_update.py', 'systemd/birdpi-update.service'):
            self.assertFalse(any(path in p for p in DEFAULT_MANUAL_PATHS), path)


class CheckTests(RepoFixture):
    def test_up_to_date(self):
        result = check(self.cfg)
        self.assertEqual((result.status, result.local, result.exit_code), ('up-to-date', self.v1, EXIT_OK))

    def test_update_available_does_not_touch_checkout(self):
        new = self.push_v2()
        result = check(self.cfg)
        self.assertEqual((result.status, result.remote, result.exit_code), ('update-available', new, EXIT_AVAILABLE))
        self.assertEqual((self.head(), (self.pi / 'app.py').read_text()), (self.v1, 'v1\n'))

    def test_force_pushed_older_commit_is_an_update(self):
        self.push_v2()
        boot(self.cfg, self.state)
        git(self.dev, 'push', '--quiet', '--force', str(self.origin), f'{self.v1}:refs/heads/{BRANCH}')
        self.assertEqual(check(self.cfg).remote, self.v1)

    def test_tracked_edit_blocks_untracked_does_not(self):
        self.push_v2()
        (self.pi / 'voice.onnx').write_text('model')
        self.assertEqual(check(self.cfg).status, 'update-available')
        (self.pi / 'app.py').write_text('edited on the pi\n')
        result = check(self.cfg)
        self.assertEqual((result.status, result.modified, result.exit_code), ('blocked', ['app.py'], EXIT_BLOCKED))

    def test_errors(self):
        self.write_config(branch='deploy/nope')
        with self.assertRaises(UpdateError):
            check(self.cfg)
        self.go_offline()
        with self.assertRaisesRegex(UpdateError, 'git fetch failed'):
            check(self.cfg)
        self.write_config(repo_dir=str(self.root))
        with self.assertRaisesRegex(UpdateError, 'not a git checkout'):
            check(self.cfg)


class BootTests(RepoFixture):
    def test_up_to_date_changes_nothing(self):
        self.assertEqual(boot(self.cfg, self.state).status, 'up-to-date')
        self.assertEqual(self.head(), self.v1)
        self.assertIsNone(self.state.load().get('op'))

    def test_applies_and_records_everything_in_one_transition(self):
        new = self.push_v2()
        writes = []
        real_update = State.update
        with mock.patch.object(State, 'update', autospec=True,
                               side_effect=lambda s, **kw: writes.append(kw) or real_update(s, **kw)):
            result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.local, result.remote), ('applied', self.v1, new))
        self.assertEqual(self.head(), new)
        # One write before the checkout (op), one after it (everything else) - never split.
        self.assertEqual(writes[0], {'op': {'kind': 'install', 'from': self.v1, 'target': new}})
        self.assertEqual(writes[1], {'op': None, 'current': new, 'pending_verify': new, 'needs_manual': [],
                                     'rollback_to': self.v1})
        self.assertEqual(len(writes), 2)

    def test_never_stacks_an_update_on_an_unverified_release(self):
        for last_good in (None, 'not-head'):
            with self.subTest(last_good=last_good):
                self.state.update(last_good=last_good)
                self.push({'app.py': f'{last_good}\n'})
                result = boot(self.cfg, self.state)
                self.assertEqual((result.status, result.exit_code, self.head()), ('unverified', EXIT_OK, self.v1))
                self.assertIsNone(self.state.load().get('op'))

    def test_an_install_cut_off_before_verify_is_verified_before_anything_newer(self):
        a = self.push_v2()
        boot(self.cfg, self.state)
        self.push({'app.py': 'v3\n'})
        self.assertEqual(boot(self.cfg, self.state).status, 'unverified')
        self.assertEqual((self.head(), self.state.load()['pending_verify']), (a, a))
        report = verify_and_recover(self.cfg, self.state, FakeSystem())
        self.assertEqual((report.status, report.fresh), ('healthy', True))
        self.assertEqual(boot(self.cfg, self.state).status, 'applied')
        self.assertEqual(self.state.load()['rollback_to'], a)

    def test_redeploying_an_older_commit_rolls_back_to_the_verified_one(self):
        new = self.install_verified({'app.py': 'v2\n'})
        git(self.dev, 'push', '--quiet', '--force', str(self.origin), f'{self.v1}:refs/heads/{BRANCH}')
        boot(self.cfg, self.state)
        self.assertEqual(self.state.load()['rollback_to'], new)

    def test_manual_paths_reported_not_run(self):
        self.write_config(manual_paths=['setup.sh', 'music/'])
        self.push({'setup.sh': 'echo hi\n', 'music/a/a.mp3': 'x'})
        result = boot(self.cfg, self.state)
        self.assertEqual(sorted(result.manual), ['music/a/a.mp3', 'setup.sh'])
        self.assertEqual(sorted(self.state.load()['needs_manual']), ['music/a/a.mp3', 'setup.sh'])

    def test_tracked_edit_blocks(self):
        self.push_v2()
        (self.pi / 'app.py').write_text('edited on the pi\n')
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.exit_code), ('blocked', EXIT_BLOCKED))
        self.assertEqual((self.head(), (self.pi / 'app.py').read_text()), (self.v1, 'edited on the pi\n'))

    def test_commit_that_would_overwrite_ignored_local_files_is_blocked(self):
        (self.pi / 'local.json').write_text('{"device": "polly"}')
        (self.pi / 'data').mkdir()
        (self.pi / 'data' / 'chirps.sqlite').write_text('history')
        new = self.push({'local.json': '{}', 'data/chirps.sqlite': 'empty', 'app.py': 'v2\n'})
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, sorted(result.collisions), result.remote),
                         ('blocked', ['data/chirps.sqlite', 'local.json'], new))
        self.assertEqual(self.head(), self.v1)
        self.assertEqual((self.pi / 'local.json').read_text(), '{"device": "polly"}')
        self.assertEqual((self.pi / 'data' / 'chirps.sqlite').read_text(), 'history')

    def test_local_file_in_the_way_of_a_new_directory_is_blocked(self):
        (self.pi / 'settings').write_text('mine')
        self.push({'settings/new.json': '{}'})
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.collisions), ('blocked', ['settings']))
        self.assertEqual((self.pi / 'settings').read_text(), 'mine')

    def test_local_files_inside_a_directory_that_becomes_a_file_are_blocked(self):
        (self.pi / 'data').mkdir()
        (self.pi / 'data' / 'chirps.sqlite').write_text('history')
        self.push({'data': 'now a file\n'})
        result = boot(self.cfg, self.state)
        self.assertEqual((result.status, result.collisions), ('blocked', ['data/chirps.sqlite']))
        self.assertEqual((self.pi / 'data' / 'chirps.sqlite').read_text(), 'history')

    def test_local_symlink_in_the_way_is_blocked(self):
        (self.pi / 'cache').symlink_to(self.root)
        self.push({'cache/x.txt': 'x'})
        self.assertEqual(boot(self.cfg, self.state).collisions, ['cache'])
        self.assertTrue((self.pi / 'cache').is_symlink())

    def test_offline_keeps_current_release(self):
        self.push_v2()
        self.go_offline()
        with self.assertRaises(UpdateError):
            boot(self.cfg, self.state)
        self.assertEqual(self.head(), self.v1)

    def test_bad_commit_is_skipped_until_the_branch_moves(self):
        bad = self.push_v2()
        self.state.update(bad=bad)
        self.assertEqual(boot(self.cfg, self.state).status, 'skipped-bad')
        self.assertEqual(self.head(), self.v1)
        fixed = self.push({'app.py': 'v3\n'})
        self.assertEqual(boot(self.cfg, self.state).status, 'applied')
        self.assertEqual(self.head(), fixed)

    def test_power_cut_mid_install_is_finished_without_fetching(self):
        new = self.push_v2()
        check(self.cfg)
        self.state.update(op={'kind': 'install', 'from': self.v1, 'target': new})
        (self.pi / 'app.py').write_text('half-writ')
        newer = self.push({'app.py': 'v3\n'})
        self.go_offline()
        result = boot(self.cfg, self.state)
        self.assertEqual(result.status, 'resumed-install')
        self.assertEqual((self.head(), (self.pi / 'app.py').read_text()), (new, 'v2\n'))
        st = self.state.load()
        self.assertEqual((st['op'], st['pending_verify'], st['rollback_to']), (None, new, self.v1))
        self.assertNotEqual(self.head(), newer)

    def test_power_cut_after_checkout_before_final_write_still_verifies(self):
        new = self.push_v2()
        check(self.cfg)
        self.state.update(op={'kind': 'install', 'from': self.v1, 'target': new})
        git(self.pi, 'checkout', '--quiet', '--detach', new)
        boot(self.cfg, self.state)
        self.assertEqual(self.state.load()['pending_verify'], new)

    def test_resume_accepts_files_the_cut_off_checkout_already_wrote(self):
        new = self.push({'added.txt': 'from git\n', 'app.py': 'v2\n'})
        check(self.cfg)
        self.state.update(op={'kind': 'install', 'from': self.v1, 'target': new})
        (self.pi / 'added.txt').write_text('from git\n')
        self.assertEqual(boot(self.cfg, self.state).status, 'resumed-install')
        self.assertEqual(self.head(), new)

    def test_resume_never_overwrites_a_local_file(self):
        new = self.push({'added.txt': 'from git\n'})
        check(self.cfg)
        op = {'kind': 'install', 'from': self.v1, 'target': new}
        self.state.update(op=op)
        (self.pi / 'added.txt').write_text('mine\n')
        with self.assertRaisesRegex(UpdateError, 'would overwrite local files: added.txt'):
            boot(self.cfg, self.state)
        self.assertEqual(((self.pi / 'added.txt').read_text(), self.state.load()['op']), ('mine\n', op))

    def test_power_cut_mid_revert_keeps_the_revert_until_verify_checks_it(self):
        bad = self.push_v2()
        boot(self.cfg, self.state)
        op = {'kind': 'revert', 'from': bad, 'target': self.v1}
        self.state.update(op=op, bad=bad, pending_verify=None)
        for _ in range(2):
            result = boot(self.cfg, self.state)
            self.assertEqual((result.status, self.head(), self.state.load()['op']), ('resumed-revert', self.v1, op))
        report = verify_and_recover(self.cfg, self.state, FakeSystem())
        self.assertEqual((report.status, report.checked, report.rolled_back_to), ('rolled-back', bad, self.v1))
        st = self.state.load()
        self.assertEqual((st['op'], st['current'], st['last_good'], st['bad']), (None, self.v1, self.v1, bad))
        self.assertEqual(boot(self.cfg, self.state).status, 'skipped-bad')
        self.assertEqual(self.head(), self.v1)

    def test_corrupt_state_file_is_ignored(self):
        self.state.dir.mkdir(parents=True, exist_ok=True)
        self.state.path.write_text('{"op": {"kin')
        self.assertEqual(boot(self.cfg, self.state).status, 'up-to-date')


class VerifyTimingTests(unittest.TestCase):
    def cfg(self, **kw):
        return Config(repo_dir='/x', remote_url='/x.git', branch='b',
                      **{'verify_timeout': 30, 'settle_seconds': 10, **kw})

    def test_healthy_immediately(self):
        self.assertTrue(verify(self.cfg(), FakeSystem()).healthy)

    def test_waits_for_slow_start(self):
        fake = FakeSystem(states=lambda n, t: ('active' if t >= 12 else 'activating', 0), http=lambda t: t >= 16)
        self.assertTrue(verify(self.cfg(), fake).healthy)
        self.assertGreaterEqual(fake.t, 26)

    def test_never_starts(self):
        fake = FakeSystem(states=lambda n, t: ('failed', 0) if n == 'birdpi-voice' else ('active', 0))
        result = verify(self.cfg(), fake)
        self.assertEqual((result.healthy, result.problems), (False, ['birdpi-voice is failed']))
        self.assertLessEqual(fake.t, 32)

    def test_restart_during_settle_fails(self):
        fake = FakeSystem(states=lambda n, t: ('active', int(t // 6)) if n == 'birdpi-voice' else ('active', 0))
        result = verify(self.cfg(), fake)
        self.assertEqual(result.problems, ['birdpi-voice restarted while settling'])

    def test_settle_is_polled_not_just_sampled_at_the_end(self):
        fake = FakeSystem(http=lambda t: not 3 <= t < 5)
        result = verify(self.cfg(), fake)
        self.assertEqual((result.healthy, result.problems), (False, ['TTS /health not OK']))

    def test_restarts_before_settling_are_tolerated(self):
        fake = FakeSystem(states=lambda n, t: ('active', 3) if t >= 4 else ('activating', min(int(t), 3)))
        self.assertTrue(verify(self.cfg(), fake).healthy)

    def test_health_url_optional(self):
        self.assertTrue(verify(self.cfg(health_url=None), FakeSystem(http=lambda t: False)).healthy)

    def test_voice_must_be_hearing_the_mic(self):
        for age in (None, 16.0):
            with self.subTest(age=age):
                result = verify(self.cfg(), FakeSystem(heartbeat=lambda t: age))
                self.assertEqual(result.problems, ['voice service is not hearing the mic'])
        self.assertTrue(verify(self.cfg(voice_heartbeat=None), FakeSystem(heartbeat=lambda t: None)).healthy)

    def test_polly_must_actually_synthesize_once_settled(self):
        fake = FakeSystem(speech=lambda t: False)
        result = verify(self.cfg(), fake)
        self.assertEqual((result.healthy, result.problems), (False, ['TTS cannot synthesize Polly speech']))
        self.assertEqual(fake.speech_checks, 1)
        self.assertTrue(verify(self.cfg(speech_url=None), FakeSystem(speech=lambda t: False)).healthy)


class RollbackTests(RepoFixture):
    """Health depends on the checked-out app.py: 'v2' is the broken release."""

    def broken_when_v2(self, **kw):
        return FakeSystem(states=lambda name, t: ('failed', 0) if self.broken() else ('active', 0), **kw)

    def broken(self):
        return (self.pi / 'app.py').read_text() == 'v2\n'

    def deploy_v2(self):
        verify_and_recover(self.cfg, self.state, FakeSystem())
        bad = self.push_v2()
        boot(self.cfg, self.state)
        return bad

    def test_healthy_ordinary_boot_initializes_baseline(self):
        report = verify_and_recover(self.cfg, self.state, FakeSystem())
        self.assertEqual((report.status, report.fresh), ('healthy', False))
        st = self.state.load()
        self.assertEqual((st['last_good'], st['current']), (self.v1, self.v1))

    def test_healthy_update(self):
        new = self.deploy_v2()
        report = verify_and_recover(self.cfg, self.state, FakeSystem())
        self.assertEqual((report.status, report.fresh, report.checked), ('healthy', True, new))
        self.assertEqual((self.state.load()['last_good'], self.state.load()['pending_verify']), (new, None))

    def test_broken_update_rolls_back_with_app_stopped_during_checkout(self):
        bad = self.deploy_v2()
        fake = self.broken_when_v2()
        report = verify_and_recover(self.cfg, self.state, fake)
        self.assertEqual((report.status, report.checked, report.current, report.rolled_back_to),
                         ('rolled-back', bad, self.v1, self.v1))
        self.assertEqual(report.exit_code, EXIT_ROLLED_BACK)
        self.assertEqual(self.head(), self.v1)
        self.assertEqual(fake.calls, [('stop', ['birdpi-tts', 'birdpi-voice']), ('start', ['birdpi-tts', 'birdpi-voice'])])
        st = self.state.load()
        self.assertEqual((st['bad'], st['last_good'], st['current'], st['op'], st['pending_verify']),
                         (bad, self.v1, self.v1, None, None))
        self.assertEqual(boot(self.cfg, self.state).status, 'skipped-bad')

    def test_pending_verify_is_bound_to_a_sha(self):
        self.deploy_v2()
        git(self.pi, 'checkout', '--quiet', '--detach', self.v1)
        report = verify_and_recover(self.cfg, self.state, FakeSystem(states=lambda n, t: ('failed', 0)))
        self.assertEqual((report.status, report.fresh), ('unhealthy', False))
        self.assertEqual(self.head(), self.v1)

    def test_no_rollback_without_a_fresh_update(self):
        fake = FakeSystem(states=lambda name, t: ('failed', 0))
        report = verify_and_recover(self.cfg, self.state, fake)
        self.assertEqual((report.status, report.exit_code, fake.calls), ('unhealthy', EXIT_ERROR, []))

    def test_failed_checkout_is_reported_and_resumed_at_next_boot(self):
        bad = self.deploy_v2()
        with mock.patch('birdpi_update.Repo.checkout', side_effect=UpdateError('disk full')):
            fake = self.broken_when_v2(http=lambda t: t > 50)
            report = verify_and_recover(self.cfg, self.state, fake)
        self.assertEqual((report.status, report.current, report.exit_code), ('rollback-failed', bad, EXIT_ERROR))
        self.assertIn('disk full', report.error)
        self.assertEqual(fake.calls[-1][0], 'start')
        st = self.state.load()
        self.assertNotEqual(st.get('last_good'), bad)
        self.assertEqual(st['op'], {'kind': 'revert', 'from': bad, 'target': self.v1})
        self.assertEqual(boot(self.cfg, self.state).status, 'resumed-revert')
        self.assertEqual(self.head(), self.v1)

    def test_failed_stop_or_start_is_rollback_failed_even_if_health_recovers(self):
        for kw in ({'stop_error': 'stop timed out'}, {'start_error': 'start timed out'}):
            with self.subTest(**kw):
                self.setUp()
                self.deploy_v2()
                report = verify_and_recover(self.cfg, self.state, self.broken_when_v2(**kw))
                self.assertEqual(report.status, 'rollback-failed')
                self.assertNotEqual(self.state.load().get('last_good'), report.checked)

    def test_old_version_also_unhealthy_keeps_bad_set(self):
        bad = self.deploy_v2()
        mic_unplugged = FakeSystem(states=lambda name, t: ('failed', 0))
        report = verify_and_recover(self.cfg, self.state, mic_unplugged)
        self.assertEqual((report.status, report.current), ('rollback-unhealthy', self.v1))
        self.assertIn('after rollback: birdpi-tts is failed', report.problems)
        self.assertEqual(self.state.load()['bad'], bad)
        self.assertEqual(boot(self.cfg, self.state).status, 'skipped-bad')

    def test_failed_start_keeps_the_revert_until_the_fallback_is_checked(self):
        bad = self.deploy_v2()
        report = verify_and_recover(self.cfg, self.state, self.broken_when_v2(start_error='start timed out'))
        self.assertEqual((report.status, self.head()), ('rollback-failed', self.v1))
        self.assertEqual(self.state.load()['op'], {'kind': 'revert', 'from': bad, 'target': self.v1})
        self.assertEqual(boot(self.cfg, self.state).status, 'resumed-revert')
        report = verify_and_recover(self.cfg, self.state, self.broken_when_v2())
        self.assertEqual((report.status, report.checked, report.exit_code), ('rolled-back', bad, EXIT_ROLLED_BACK))
        self.assertIsNone(self.state.load()['op'])

    def test_rollback_never_overwrites_local_files(self):
        self.install_verified({'notes.txt': 'tracked\n'})
        bad = self.push_removal('notes.txt', {'app.py': 'v2\n'})
        boot(self.cfg, self.state)
        (self.pi / 'notes.txt').write_text('mine\n')
        fake = self.broken_when_v2()
        report = verify_and_recover(self.cfg, self.state, fake)
        self.assertEqual((report.status, fake.calls), ('rollback-failed', []))
        self.assertIn('notes.txt', report.error)
        self.assertEqual(((self.pi / 'notes.txt').read_text(), self.head()), ('mine\n', bad))
        st = self.state.load()
        self.assertEqual((st.get('op'), st['bad'], st['pending_verify']), (None, bad, None))

    def test_rollback_never_discards_tracked_edits(self):
        self.deploy_v2()
        (self.pi / '.gitignore').write_text('edited on the pi\n')
        report = verify_and_recover(self.cfg, self.state, self.broken_when_v2())
        self.assertEqual(report.status, 'rollback-failed')
        self.assertEqual((self.pi / '.gitignore').read_text(), 'edited on the pi\n')

    def test_unfinished_install_is_left_to_boot(self):
        new = self.push_v2()
        self.state.update(op={'kind': 'install', 'from': self.v1, 'target': new})
        fake = FakeSystem(states=lambda n, t: ('failed', 0))
        report = verify_and_recover(self.cfg, self.state, fake)
        self.assertEqual((report.status, report.exit_code, fake.calls), ('interrupted', EXIT_ERROR, []))
        self.assertEqual(self.state.load()['last_good'], self.v1)

    def test_fresh_failure_with_nowhere_to_go_is_recorded_once(self):
        self.deploy_v2()
        self.state.update(rollback_to=None)
        report = verify_and_recover(self.cfg, self.state, self.broken_when_v2())
        self.assertEqual((report.status, report.fresh), ('unhealthy', True))
        self.assertIsNone(self.state.load()['pending_verify'])

    def test_healthy_outcome_is_one_write(self):
        new = self.deploy_v2()
        writes = []
        real_update = State.update
        with mock.patch.object(State, 'update', autospec=True,
                               side_effect=lambda s, **kw: writes.append(kw) or real_update(s, **kw)):
            verify_and_recover(self.cfg, self.state, FakeSystem())
        self.assertEqual(writes, [{'pending_verify': None, 'last_good': new, 'current': new}])


class SystemTests(unittest.TestCase):
    def test_parses_systemctl_show(self):
        done = subprocess.CompletedProcess([], 0, stdout='NRestarts=2\nActiveState=active\n')
        with mock.patch('birdpi_update.subprocess.run', return_value=done):
            self.assertEqual(System().service('birdpi-voice'), ('active', 2))

    def test_timeouts_become_update_errors(self):
        with mock.patch('birdpi_update.subprocess.run', side_effect=subprocess.TimeoutExpired('systemctl', 120)):
            self.assertEqual(System().service('x'), ('unknown', 0))
            with self.assertRaisesRegex(UpdateError, 'timed out'):
                System().start(['x'])
            with self.assertRaisesRegex(UpdateError, 'timed out'):
                System().stop(['x'])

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

    def test_heartbeat_age_is_bound_to_this_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'voice.heartbeat'
            self.assertIsNone(System().heartbeat_age(path))
            with mock.patch('birdpi_update._boot_id', return_value='boot-a'):
                path.write_text(json.dumps({'boot_id': 'boot-a', 'monotonic': time.monotonic() - 3}))
                self.assertAlmostEqual(System().heartbeat_age(path), 3, delta=1)
                path.write_text(json.dumps({'boot_id': 'boot-b', 'monotonic': time.monotonic()}))
                self.assertIsNone(System().heartbeat_age(path))
                path.write_text('{"boot_id": "boot-a"')
                self.assertIsNone(System().heartbeat_age(path))

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'roast.speech needs numpy')
    def test_reads_the_heartbeat_the_voice_service_writes(self):
        sys.path.insert(0, str(REPO_ROOT / 'src'))
        self.addCleanup(sys.path.remove, str(REPO_ROOT / 'src'))
        from roast.speech import write_heartbeat
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'voice.heartbeat'
            write_heartbeat(str(path), time.monotonic())
            self.assertLess(System().heartbeat_age(path), 2)


def boot_result(status, **kw):
    return BootResult(status, local='old', remote='new', **kw)


def verify_report(status, fresh=True, **kw):
    return VerifyReport(status, checked='chk', current='cur', fresh=fresh, **kw)


class AnnouncementTests(unittest.TestCase):
    def test_messages(self):
        self.assertEqual(announcement('verify', verify_report('healthy'), None), 'Update installed.')
        self.assertIn('need a human', announcement('verify', verify_report('healthy', manual=['s']), None))
        self.assertIn('went back', announcement('verify', verify_report('rolled-back'), None))
        for status in ('rollback-failed', 'rollback-unhealthy', 'unhealthy'):
            self.assertIn('need help', announcement('verify', verify_report(status), None))
        self.assertIn('local changes', announcement('verify', verify_report('healthy', fresh=False), 'blocked'))
        self.assertIn('Reboot me again', announcement('verify', verify_report('healthy', fresh=False), 'unverified'))

    def test_healthy_start_without_an_update_is_announced(self):
        for last_boot in (None, 'up-to-date', 'skipped-bad', 'resumed-revert'):
            self.assertEqual(announcement('verify', verify_report('healthy', fresh=False), last_boot),
                             'Already up to date. Polly is now running.', last_boot)
        self.assertEqual(announcement('verify', verify_report('healthy', fresh=False), 'error'),
                         "I couldn't check for updates. Polly is now running.")

    def test_silent_when_the_app_did_not_start(self):
        self.assertIsNone(announcement('verify', verify_report('unhealthy', fresh=False), 'up-to-date'))
        self.assertIsNone(announcement('verify', verify_report('interrupted', fresh=False), None))
        self.assertIsNone(announcement('boot', boot_result('applied'), None))
        self.assertIsNone(announcement('boot', boot_result('up-to-date'), None))

    def test_weak_power_is_always_mentioned(self):
        self.assertEqual(announcement('verify', verify_report('healthy', fresh=False, undervoltage=True), 'up-to-date'),
                         'Already up to date. Polly is now running. My power supply is too weak. Some things may not work.')
        self.assertEqual(announcement('verify', verify_report('unhealthy', fresh=False, undervoltage=True), None),
                         'My power supply is too weak. Some things may not work.')


class UndervoltageTests(unittest.TestCase):
    def read(self, stdout=None, error=None):
        result = subprocess.CompletedProcess([], 0, stdout or '', '')
        with mock.patch('birdpi_update._run', side_effect=error, return_value=result):
            return System().undervoltage()

    def test_reads_the_firmware_flags(self):
        self.assertTrue(self.read('throttled=0x50000\n'))
        self.assertTrue(self.read('throttled=0x50005\n'))
        self.assertTrue(self.read('throttled=0x1\n'))
        self.assertFalse(self.read('throttled=0x0\n'))
        self.assertFalse(self.read('throttled=0x80000\n'))

    def test_unknown_is_not_reported_as_weak(self):
        self.assertFalse(self.read(error=UpdateError('vcgencmd: not found')))
        self.assertFalse(self.read('garbage'))


class NotifyCliTests(RepoFixture):
    """boot/verify through main(): Polly's line, never failing the update."""

    def setUp(self):
        super().setUp()
        self.said = self.root / 'said.txt'
        speak = 'import sys; open(sys.argv[1], "a").write(sys.argv[2] + "\\n")'
        self.write_config(announce={'command': [sys.executable, '-c', speak, str(self.said)]})

    def verify_cli(self, fake=None):
        with mock.patch('birdpi_update.System', return_value=fake or FakeSystem()):
            return self.run_cli('verify')

    def test_update_cycle_announces(self):
        self.push_v2()
        self.assertEqual(self.run_cli('boot')[0], EXIT_OK)
        code, out, _ = self.verify_cli()
        self.assertEqual(code, EXIT_OK)
        self.assertIn('status=healthy', out)
        self.assertEqual(self.said.read_text(), 'Update installed.\n')

    def test_second_reboot_does_not_claim_a_new_update(self):
        self.push_v2()
        self.run_cli('boot')
        self.verify_cli()
        self.run_cli('boot')
        self.verify_cli()
        self.assertEqual(self.said.read_text(), 'Update installed.\nAlready up to date. Polly is now running.\n')

    def test_quiet_boot_says_polly_is_running(self):
        self.run_cli('boot')
        self.verify_cli()
        self.assertEqual(self.said.read_text(), 'Already up to date. Polly is now running.\n')

    def test_unhealthy_start_without_an_update_says_nothing(self):
        self.run_cli('boot')
        self.verify_cli(FakeSystem(states=lambda n, t: ('failed', 0)))
        self.assertFalse(self.said.exists())

    def test_blocked_is_announced(self):
        self.push_v2()
        (self.pi / 'app.py').write_text('edited on the pi\n')
        self.assertEqual(self.run_cli('boot')[0], EXIT_BLOCKED)
        self.verify_cli()
        self.assertEqual(self.said.read_text(), 'Update skipped because of local changes on me.\n')

    def test_waiting_for_a_second_reboot_is_announced(self):
        self.state.update(last_good=None)
        self.push_v2()
        self.run_cli('boot')
        self.verify_cli()
        self.assertEqual(self.said.read_text(), 'An update is waiting. Reboot me again to install it.\n')
        self.assertEqual(self.run_cli('boot')[0], EXIT_OK)
        self.assertEqual(self.state.load()['last_boot'], 'applied')

    def test_announce_failure_is_a_warning(self):
        self.write_config(announce={'command': [sys.executable, '-c', 'raise SystemExit(3)']})
        self.push_v2()
        self.run_cli('boot')
        code, out, _ = self.verify_cli()
        self.assertEqual(code, EXIT_OK)
        self.assertIn('notify_warning=announce exited 3', out)
        self.assertEqual(self.state.load()['history'][-1]['notify_warnings'], ['announce exited 3: '])

    def test_result_is_saved_before_polly_speaks(self):
        peek = ('import json, sys; h = json.load(open(sys.argv[1]))["history"][-1]; '
                'open(sys.argv[2], "w").write(h["command"] + " " + h["status"])')
        self.write_config(announce={'command': [sys.executable, '-c', peek, str(self.state.path), str(self.said)]})
        self.run_cli('boot')
        self.verify_cli()
        self.assertEqual(self.said.read_text(), 'verify healthy')

    def test_weak_power_is_announced_and_recorded(self):
        self.run_cli('boot')
        self.verify_cli(FakeSystem(undervoltage=True))
        self.assertIn('power supply is too weak', self.said.read_text())
        self.assertTrue(self.state.load()['history'][-1]['undervoltage'])


class SelfUpdateTests(RepoFixture):
    """After a healthy verify the updater replaces its own script and units, from the remote only."""

    OK = 'import json\nprint(json.dumps({}))\n'
    NEW_UNIT = '[Unit]\nnew\n[Service]\nExecStart=/bin/true\n'
    UNIT = f'{STARTER.name}/systemd/{SELF_UNITS[0]}'

    def setUp(self):
        super().setUp()
        self.installed = self.root / 'sbin' / 'birdpi-update'
        self.units = self.root / 'units'
        self.installed.parent.mkdir()
        self.units.mkdir()
        self.installed.write_text('old updater\n')
        self.installed.chmod(0o755)
        for unit in SELF_UNITS:
            (self.units / unit).write_text('old unit\n')
        self.write_config(self_path=str(self.installed), units_dir=str(self.units))

    def release(self, updater, unit=NEW_UNIT):
        return self.push({SELF_FILE: updater, f'src/{self.UNIT}': unit})

    def verify_cli(self, fake=None):
        self.fake = fake or FakeSystem()
        with mock.patch('birdpi_update.System', return_value=self.fake):
            return self.run_cli('verify')

    def test_installs_updater_and_units_from_the_verified_commit(self):
        self.release(self.OK)
        self.run_cli('boot')
        code, out, _ = self.verify_cli()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.installed.read_text(), self.OK)
        self.assertEqual(stat.S_IMODE(self.installed.stat().st_mode), 0o755)
        self.assertEqual((self.units / SELF_UNITS[0]).read_text(), self.NEW_UNIT)
        self.assertEqual((self.units / SELF_UNITS[1]).read_text(), 'old unit\n')
        self.assertIn(('daemon-reload',), self.fake.calls)
        self.assertIn(f'self_update={self.installed}', out)
        self.assertEqual(self.state.load()['history'][-1]['self_update'], [str(self.installed),
                                                                           str(self.units / SELF_UNITS[0])])

    def test_broken_updater_is_not_installed(self):
        self.release('raise SystemExit(1)\n')
        self.run_cli('boot')
        code, out, _ = self.verify_cli()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.installed.read_text(), 'old updater\n')
        self.assertEqual((self.units / SELF_UNITS[0]).read_text(), 'old unit\n')
        self.assertIn('self-test', out)
        self.assertEqual(sorted(p.name for p in self.installed.parent.iterdir()), ['birdpi-update'])
        self.assertNotIn(('daemon-reload',), self.fake.calls)

    def test_checkout_edits_never_reach_root(self):
        self.release(self.OK)
        self.run_cli('boot')
        self.verify_cli()
        (self.pi / SELF_FILE).write_text('import os\nos.system("evil")\n')
        _, out, _ = self.verify_cli()
        self.assertEqual(self.installed.read_text(), self.OK)
        self.assertNotIn('self_update=', out)

    def test_unhealthy_release_never_installs_itself(self):
        self.release(self.OK)
        self.run_cli('boot')
        code, _, _ = self.verify_cli(FakeSystem(states=lambda n, t: ('failed', 0)))
        self.assertNotEqual(code, EXIT_OK)
        self.assertEqual(self.installed.read_text(), 'old updater\n')

    def test_only_installed_files_are_replaced(self):
        self.installed.unlink()
        self.release(self.OK)
        self.run_cli('boot')
        self.verify_cli()
        self.assertFalse(self.installed.exists())

    def test_empty_or_silent_updater_is_never_installed(self):
        for bad in ('', 'import sys\nsys.exit(0)\n'):
            with self.subTest(bad=bad):
                self.release(bad)
                self.run_cli('boot')
                _, out, _ = self.verify_cli()
                self.assertEqual(self.installed.read_text(), 'old updater\n')
                self.assertIn('self-test', out)

    def test_something_that_is_not_a_unit_is_never_installed(self):
        for bad in ('', '[Unit]\nDescription=no service\n'):
            with self.subTest(bad=bad):
                self.release(self.OK, unit=bad)
                self.run_cli('boot')
                _, out, _ = self.verify_cli()
                self.assertEqual((self.units / SELF_UNITS[0]).read_text(), 'old unit\n')
                self.assertEqual(self.installed.read_text(), 'old updater\n')
                self.assertIn('not a service unit', out)

    def test_files_reach_the_disk_before_they_replace_the_old_ones(self):
        self.release(self.OK)
        self.run_cli('boot')
        events = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch('birdpi_update.os.fsync', side_effect=lambda fd: events.append('fsync') or real_fsync(fd)), \
                mock.patch('birdpi_update.os.replace',
                           side_effect=lambda a, b: events.append(('replace', Path(b).name)) or real_replace(a, b)):
            self.verify_cli()
        swaps = [i for i, e in enumerate(events) if isinstance(e, tuple) and e[1] in ('birdpi-update', SELF_UNITS[0])]
        self.assertEqual(len(swaps), 2)
        self.assertGreaterEqual(events[:swaps[0]].count('fsync'), 2)
        self.assertIn('fsync', events[swaps[-1]:])


class CliTests(RepoFixture):
    def test_check_takes_the_lock(self):
        with self.state.lock():
            code, _, err = self.run_cli('check')
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn('another birdpi-update is running', err)

    def test_status_prints_state(self):
        self.state.update(current='abc')
        code, out, _ = self.run_cli('status')
        self.assertEqual((code, json.loads(out)['current']), (EXIT_OK, 'abc'))

    def test_history_records_runs_and_errors_and_is_capped(self):
        self.push_v2()
        self.run_cli('boot')
        self.go_offline()
        self.run_cli('boot')
        boot_ok, boot_err = self.state.load()['history']
        self.assertEqual((boot_ok['status'], boot_err['status']), ('applied', 'error'))
        self.assertIn('git fetch failed', boot_err['error'])
        self.assertEqual(self.state.load()['last_boot'], 'error')
        for _ in range(HISTORY_LIMIT + 5):
            self.state.record('boot', status='up-to-date')
        self.assertEqual(len(self.state.load()['history']), HISTORY_LIMIT)


def read_unit(name):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(STARTER / 'systemd' / name)
    return parser


class UnitFileTests(unittest.TestCase):
    def test_boot_unit_runs_before_the_app_without_requiring_it(self):
        unit = read_unit('birdpi-update.service')
        app_units = {f'{s}.service' for s in Config(repo_dir='/x', remote_url='/x', branch='b').services}
        self.assertEqual(set(unit['Unit']['Before'].split()), app_units)
        self.assertIn('network-online.target', unit['Unit']['After'])
        self.assertEqual(unit['Service']['Type'], 'oneshot')
        self.assertTrue(unit['Service']['ExecStart'].endswith('/usr/local/sbin/birdpi-update boot'))
        self.assertIn('TimeoutStartSec', unit['Service'])
        self.assertNotIn('Requires', unit['Unit'])

    def test_verify_unit_runs_after_the_app(self):
        unit = read_unit('birdpi-update-verify.service')
        after = set(unit['Unit']['After'].split())
        self.assertLessEqual({'birdpi-update.service', 'birdpi-tts.service', 'birdpi-voice.service'}, after)
        self.assertEqual(unit['Service']['Type'], 'exec')
        self.assertTrue(unit['Service']['ExecStart'].endswith('/usr/local/sbin/birdpi-update verify'))
        self.assertIn('RuntimeMaxSec', unit['Service'])


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conf = self.root / 'etc/birdpi/update.conf'

    def install(self, *args, env=None):
        return subprocess.run(['bash', str(STARTER / 'install_updater.sh'), '--prefix', str(self.root), *args],
                              capture_output=True, text=True, env=env)

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_installs_files_and_config(self):
        r = self.install('--user', 'tester')
        self.assertEqual(r.returncode, 0, r.stderr)
        sbin = self.root / 'usr/local/sbin/birdpi-update'
        self.assertEqual(sbin.read_bytes(), (STARTER / 'birdpi_update.py').read_bytes())
        self.assertTrue(os.access(sbin, os.X_OK))
        for unit in ('birdpi-update.service', 'birdpi-update-verify.service'):
            self.assertTrue((self.root / 'etc/systemd/system' / unit).is_file())
        self.assertEqual((self.mode(self.conf), self.mode(self.conf.parent)), (0o600, 0o700))
        cfg = Config.load(self.conf)
        self.assertEqual((cfg.repo_dir, cfg.branch, cfg.run_as, cfg.remote_url),
                         (REPO_ROOT, 'deploy/polly', 'tester', 'https://github.com/emricht32/SquawkersMccaw.git'))
        self.assertIn('Storage=persistent', (self.root / 'etc/systemd/journald.conf.d/birdpi.conf').read_text())

    def test_rerun_keeps_edited_config_and_reasserts_modes(self):
        self.install('--user', 'tester')
        self.conf.write_text(self.conf.read_text().replace('deploy/polly', 'deploy/custom'))
        self.conf.chmod(0o644)
        self.conf.parent.chmod(0o755)
        r = self.install('--user', 'tester')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Config.load(self.conf).branch, 'deploy/custom')
        self.assertEqual((self.mode(self.conf), self.mode(self.conf.parent)), (0o600, 0o700))

    def test_requires_a_non_root_user(self):
        env = {k: v for k, v in os.environ.items() if k != 'SUDO_USER'}
        for args in ((), ('--user', 'root')):
            with self.subTest(args=args):
                r = self.install(*args, env=env)
                self.assertEqual(r.returncode, 2)
                self.assertIn('--user', r.stderr)


if __name__ == '__main__':
    unittest.main()
