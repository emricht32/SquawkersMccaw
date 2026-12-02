#!/usr/bin/env python3
"""BirdPi updater: compares the Pi's checkout with the deploy branch on GitHub.

Stdlib only so it runs with the system python3 even if the app venv is broken.
Installed outside the git checkout (e.g. /usr/local/sbin/birdpi-update).

  birdpi-update check     exit 0 = up to date, 10 = update available,
                          20 = blocked by local edits, 1 = error
  birdpi-update boot      run before the app starts: fetch, check out the deploy commit,
                          run post-update steps; exit 0 = up to date/applied/skipped bad
                          commit, 20 = blocked, 30 = step failed and rolled back, 1 = error
  birdpi-update verify    run after the app starts: health check, roll back a fresh
                          update if unhealthy; exit 0 = healthy, 30 = rolled back, 1 = unhealthy
  birdpi-update status    print the state file (last versions + recent history)
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONFIG = '/etc/birdpi/update.conf'
REMOTE_REF = 'refs/birdpi/deploy'
EXIT_OK, EXIT_ERROR, EXIT_AVAILABLE, EXIT_BLOCKED, EXIT_ROLLED_BACK = 0, 1, 10, 20, 30
HISTORY_LIMIT = 20
_BRANCH_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/-]*$')

_STARTER = 'src/birdpi-ai-starter'
# Steps run (in order) only when the update touches one of their paths; all must be idempotent.
DEFAULT_STEPS = [
    {'name': 'python-deps', 'paths': [f'{_STARTER}/requirements-pi5.txt'], 'cwd': _STARTER,
     'command': ['.venv/bin/python', '-m', 'pip', 'install', '--quiet', '-r', 'requirements-pi5.txt']},
    {'name': 'comedy-library', 'paths': [f'{_STARTER}/libraries/birdpi_comedy_library.json'],
     'cwd': _STARTER,
     'command': ['.venv/bin/python', 'chirp_engine.py', 'import', 'libraries/birdpi_comedy_library.json']},
    {'name': 'music', 'paths': ['music/'], 'as_root': True,
     'command': ['rsync', '-a', '--delete', '--chmod=a+rX', '--include=*/', '--include=*.mp3',
                 '--include=*.flac', '--include=*.wav', '--include=*.m4a', '--exclude=*',
                 'music/', '/srv/birdpi/music/']},
    {'name': 'lms-rescan', 'paths': ['music/'], 'required': False,
     'command': [sys.executable, str(Path(__file__).resolve()), 'lms-rescan']},
]
# Changes here need a human (sudo/apt/systemd or the updater itself); reported, never run.
DEFAULT_MANUAL_PATHS = [f'{_STARTER}/pi5_setup.sh', f'{_STARTER}/install.sh',
                        f'{_STARTER}/install_polly_voice.sh', f'{_STARTER}/birdpi_update.py',
                        f'{_STARTER}/install_updater.sh', f'{_STARTER}/systemd/']
# The message is appended as the last argument.
DEFAULT_ANNOUNCE = {'cwd': _STARTER, 'command': ['.venv/bin/python', 'birdpi_bridge.py', 'say', '--text']}
_GITHUB_URL_RE = re.compile(r'github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$')
_GITHUB_REPO_RE = re.compile(r'^[\w.-]+/[\w.-]+$')


class UpdateError(Exception):
    pass


def _matches(path: str, patterns: list[str]) -> bool:
    return any(path == p or (p.endswith('/') and path.startswith(p)) for p in patterns)


def _tail(text: str, lines: int = 5) -> str:
    return ' | '.join(text.strip().splitlines()[-lines:])


@dataclass
class Config:
    repo_dir: Path
    remote_url: str
    branch: str
    run_as: str | None = None
    fetch_timeout: float = 30.0
    state_dir: Path = Path('/var/lib/birdpi-update')
    services: list[str] = field(default_factory=lambda: ['birdpi-tts', 'birdpi-voice'])
    health_url: str | None = 'http://127.0.0.1:8081/health'
    verify_timeout: float = 120.0
    settle_seconds: float = 20.0
    steps: list[dict] = field(default_factory=lambda: [dict(s) for s in DEFAULT_STEPS])
    manual_paths: list[str] = field(default_factory=lambda: list(DEFAULT_MANUAL_PATHS))
    step_timeout: float = 900.0
    github_repo: str | None = None
    github_token_file: Path = Path('/etc/birdpi/github_token')
    github_api: str = 'https://api.github.com'
    status_context: str = 'birdpi/polly'
    announce: dict | None = field(default_factory=lambda: dict(DEFAULT_ANNOUNCE))

    def __post_init__(self):
        self.repo_dir = Path(self.repo_dir)
        self.state_dir = Path(self.state_dir)
        self.github_token_file = Path(self.github_token_file)
        self.run_as = self.run_as or None
        self.services = list(self.services)
        self.fetch_timeout = float(self.fetch_timeout)
        self.verify_timeout = float(self.verify_timeout)
        self.settle_seconds = float(self.settle_seconds)
        self.step_timeout = float(self.step_timeout)
        self.manual_paths = list(self.manual_paths)
        for step in [*self.steps, *([self.announce] if self.announce else [])]:
            if not (isinstance(step, dict) and isinstance(step.get('command'), list) and step['command']):
                raise ValueError(f'command list required: {step!r}')
        for step in self.steps:
            if not (step.get('name') and isinstance(step.get('paths'), list)):
                raise ValueError(f'step needs name, paths and command: {step!r}')
        if self.github_repo is None:
            match = _GITHUB_URL_RE.search(self.remote_url)
            self.github_repo = match.group(1) if match else None
        elif not _GITHUB_REPO_RE.match(self.github_repo):
            raise ValueError(f'github_repo must be owner/name: {self.github_repo!r}')

    @classmethod
    def load(cls, path: str | Path) -> Config:
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError) as e:
            raise UpdateError(f'cannot read config {path}: {e}') from e
        missing = [k for k in ('repo_dir', 'remote_url', 'branch') if not data.get(k)]
        if missing:
            raise UpdateError(f'config {path} missing: {", ".join(missing)}')
        if not _BRANCH_RE.match(data['branch']) or '..' in data['branch']:
            raise UpdateError(f'invalid branch name: {data["branch"]!r}')
        if data['remote_url'].startswith('-'):
            raise UpdateError(f'invalid remote_url: {data["remote_url"]!r}')
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        try:
            return cls(**known)
        except (TypeError, ValueError) as e:
            raise UpdateError(f'invalid value in config {path}: {e}') from e


class Repo:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _as_app_user(self, cmd: list[str]) -> list[str]:
        # Root must not own files in the app user's checkout or venv.
        if self.cfg.run_as and os.geteuid() == 0:
            return ['runuser', '-u', self.cfg.run_as, '--', *cmd]
        return cmd

    def git(self, *args: str, timeout: float = 15) -> str:
        cmd = self._as_app_user(['git', '-C', str(self.cfg.repo_dir), *args])
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired as e:
            raise UpdateError(f'git {args[0]} timed out after {timeout:g}s') from e
        except FileNotFoundError as e:
            raise UpdateError(f'{cmd[0]} not found') from e
        if r.returncode:
            raise UpdateError(f'git {args[0]} failed: {r.stderr.strip()}')
        return r.stdout

    def head(self) -> str:
        return self.git('rev-parse', 'HEAD').strip()

    def modified_tracked_files(self) -> list[str]:
        out = self.git('status', '--porcelain', '--untracked-files=no')
        return [line[3:] for line in out.splitlines() if line]

    def fetch_remote(self) -> str:
        self.git('fetch', '--quiet', '--no-tags', self.cfg.remote_url,
                 f'+refs/heads/{self.cfg.branch}:{REMOTE_REF}', timeout=self.cfg.fetch_timeout)
        return self.git('rev-parse', REMOTE_REF).strip()

    def checkout(self, sha: str) -> None:
        self.git('checkout', '--quiet', '--force', '--detach', sha, timeout=120)

    def changed_files(self, old: str, new: str) -> list[str]:
        if old == new:
            return []
        return self.git('diff', '--name-only', old, new).splitlines()

    def run_step(self, step: dict) -> None:
        cmd = list(step['command'])
        if not step.get('as_root'):
            cmd = self._as_app_user(cmd)
        name = step['name']
        try:
            r = subprocess.run(cmd, cwd=self.cfg.repo_dir / step.get('cwd', '.'), capture_output=True,
                               text=True, timeout=self.cfg.step_timeout)
        except subprocess.TimeoutExpired as e:
            raise UpdateError(f'step {name} timed out after {self.cfg.step_timeout:g}s') from e
        except OSError as e:
            raise UpdateError(f'step {name}: {e}') from e
        if r.returncode:
            raise UpdateError(f'step {name} failed ({r.returncode}): {_tail(r.stderr or r.stdout)}')


@dataclass
class StepReport:
    ran: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)


def run_steps(cfg: Config, repo: Repo, old: str, new: str) -> StepReport:
    """Run the post-update steps whose paths changed between old and new."""
    changed = repo.changed_files(old, new)
    report = StepReport(manual=[p for p in changed if _matches(p, cfg.manual_paths)])
    for step in cfg.steps:
        if not any(_matches(p, step['paths']) for p in changed):
            continue
        try:
            repo.run_step(step)
        except UpdateError as e:
            if step.get('required', True):
                raise
            report.warnings.append(str(e))
        report.ran.append(step['name'])
    return report


class State:
    """Small JSON file that survives reboots and power cuts."""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.path = self.dir / 'state.json'

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def update(self, **changes) -> dict:
        data = {**self.load(), **changes}
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            f.write(json.dumps(data, indent=2) + '\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        return data

    def record(self, command: str, **details) -> None:
        """Append to a short history; the Pi may lack a synced clock this early in boot."""
        history = self.load().get('history', [])[-(HISTORY_LIMIT - 1):]
        entry = {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'command': command}
        entry.update({k: v for k, v in details.items() if v not in (None, '', [])})
        self.update(history=[*history, entry])

    @contextlib.contextmanager
    def lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / 'lock', 'w') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise UpdateError('another birdpi-update is running') from e
            yield


@dataclass
class CheckResult:
    status: str
    local: str
    remote: str
    modified: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return {'up-to-date': EXIT_OK, 'update-available': EXIT_AVAILABLE,
                'blocked': EXIT_BLOCKED}[self.status]


def check(cfg: Config) -> CheckResult:
    if not (cfg.repo_dir / '.git').exists():
        raise UpdateError(f'{cfg.repo_dir} is not a git checkout')
    repo = Repo(cfg)
    local = repo.head()
    remote = repo.fetch_remote()
    modified = repo.modified_tracked_files()
    if local == remote:
        status = 'up-to-date'
    elif modified:
        status = 'blocked'
    else:
        status = 'update-available'
    return CheckResult(status, local, remote, modified)


@dataclass
class BootResult:
    status: str
    local: str = ''
    remote: str = ''
    modified: list[str] = field(default_factory=list)
    resumed: str | None = None
    steps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def exit_code(self) -> int:
        return {'blocked': EXIT_BLOCKED, 'rolled-back': EXIT_ROLLED_BACK}.get(self.status, EXIT_OK)


def _switch(cfg: Config, state: State, repo: Repo, old: str, new: str) -> StepReport:
    """Check out `new` and run its steps; `applying` lets the next boot finish a power-cut switch."""
    state.update(applying=new, previous=old)
    repo.checkout(new)
    report = run_steps(cfg, repo, old, new)
    state.update(applying=None, current=new)
    return report


def _install(cfg: Config, state: State, repo: Repo, old: str, new: str) -> BootResult:
    try:
        report = _switch(cfg, state, repo, old, new)
    except UpdateError as e:
        error = str(e)
        state.update(bad=new)
        try:
            _switch(cfg, state, repo, new, old)
        except UpdateError as revert_error:
            error = f'{error}; revert also failed: {revert_error}'
        state.update(pending_verify=False)
        return BootResult('rolled-back', old, new, error=error)
    state.update(pending_verify=True, needs_manual=report.manual)
    return BootResult('applied', old, new, steps=report.ran, warnings=report.warnings,
                      manual=report.manual)


def boot(cfg: Config, state: State) -> BootResult:
    """Bring the checkout to the deploy commit. Raises UpdateError when offline."""
    repo = Repo(cfg)
    st = state.load()
    resumed = st.get('applying')
    if resumed:
        result = _install(cfg, state, repo, st.get('previous') or resumed, resumed)
        if result.status == 'rolled-back':
            result.resumed = resumed
            return result

    found = check(cfg)
    if found.status != 'update-available':
        return BootResult(found.status, found.local, found.remote, found.modified, resumed)
    if found.remote == state.load().get('bad'):
        return BootResult('skipped-bad', found.local, found.remote, resumed=resumed)
    result = _install(cfg, state, repo, found.local, found.remote)
    result.resumed = resumed
    return result


class System:
    """systemd + HTTP probes; replaced by a fake in tests."""

    def service(self, name: str) -> tuple[str, int]:
        r = subprocess.run(['systemctl', 'show', '-p', 'ActiveState', '-p', 'NRestarts', name],
                           capture_output=True, text=True, timeout=15)
        props = dict(line.split('=', 1) for line in r.stdout.splitlines() if '=' in line)
        restarts = props.get('NRestarts', '0')
        return props.get('ActiveState', 'unknown'), int(restarts) if restarts.isdigit() else 0

    def http_ok(self, url: str) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url, timeout=5) as resp:
                return resp.status == 200
        except (OSError, ValueError):
            return False

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def restart(self, names: list[str]) -> None:
        r = subprocess.run(['systemctl', 'restart', *names], capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise UpdateError(f'systemctl restart failed: {_tail(r.stderr)}')


@dataclass
class VerifyResult:
    healthy: bool
    problems: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return EXIT_OK if self.healthy else EXIT_ERROR


def _health_problems(cfg: Config, system: System, baseline: dict[str, int] | None = None) -> list[str]:
    problems = []
    for name in cfg.services:
        active, restarts = system.service(name)
        if active != 'active':
            problems.append(f'{name} is {active}')
        elif baseline is not None and restarts > baseline[name]:
            problems.append(f'{name} restarted {restarts - baseline[name]}x while settling')
    if cfg.health_url and not system.http_ok(cfg.health_url):
        problems.append(f'{cfg.health_url} not OK')
    return problems


def verify(cfg: Config, system: System, poll_seconds: float = 2.0) -> VerifyResult:
    """Wait for the app to come up, then require it to stay up for settle_seconds."""
    deadline = system.now() + cfg.verify_timeout
    while problems := _health_problems(cfg, system):
        if system.now() >= deadline:
            return VerifyResult(False, problems)
        system.sleep(poll_seconds)

    baseline = {name: system.service(name)[1] for name in cfg.services}
    system.sleep(cfg.settle_seconds)
    problems = _health_problems(cfg, system, baseline)
    return VerifyResult(not problems, problems)


@dataclass
class VerifyReport:
    status: str
    current: str
    bad: str | None = None
    problems: list[str] = field(default_factory=list)
    error: str | None = None
    checked: str = ''
    fresh: bool = False
    manual: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return {'healthy': EXIT_OK, 'rolled-back': EXIT_ROLLED_BACK}.get(self.status, EXIT_ERROR)


def verify_and_recover(cfg: Config, state: State, system: System) -> VerifyReport:
    """Health-check; if a fresh update is unhealthy, return to the last good commit."""
    repo = Repo(cfg)
    current = repo.head()
    st = state.load()
    fresh = bool(st.get('pending_verify'))
    info = {'checked': current, 'fresh': fresh, 'manual': (st.get('needs_manual') or []) if fresh else []}
    first = verify(cfg, system)
    if first.healthy:
        state.update(pending_verify=False, last_good=current)
        return VerifyReport('healthy', current, **info)

    target = st.get('last_good') or st.get('previous')
    if not fresh or not target or target in (current, st.get('bad')):
        return VerifyReport('unhealthy', current, problems=first.problems, **info)

    state.update(bad=current)
    error = None
    try:
        _switch(cfg, state, repo, current, target)
        system.restart(cfg.services)
    except UpdateError as e:
        error = str(e)
    state.update(pending_verify=False)
    second = verify(cfg, system)
    problems = first.problems + [f'after rollback: {p}' for p in second.problems]
    if second.healthy:
        state.update(last_good=target)
        return VerifyReport('rolled-back', target, bad=current, problems=problems, error=error, **info)
    # Old code is unhealthy too, so the new commit probably wasn't the cause: allow a retry.
    state.update(bad=None)
    return VerifyReport('unhealthy', repo.head(), problems=problems, error=error, **info)


def github_status(command: str, result) -> tuple[str, str, str] | None:
    """(sha, state, description) to show on the commit in GitHub, or None."""
    if command == 'boot':
        if result.status == 'applied':
            return result.remote, 'pending', 'Installed on Polly, checking health'
        if result.status == 'rolled-back':
            return result.remote, 'failure', f'Install failed, Polly kept the old version: {result.error}'
        if result.status == 'blocked':
            return result.remote, 'failure', f'Not installed, local edits on Polly: {", ".join(result.modified)}'
        return None
    if result.status == 'rolled-back':
        return result.checked, 'failure', f'Rolled back: {result.problems[0]}'
    if not result.fresh:
        return None
    if result.status == 'healthy':
        manual = f'; needs manual setup: {", ".join(result.manual)}' if result.manual else ''
        return result.checked, 'success', f'Healthy on Polly{manual}'
    return result.checked, 'failure', f'Unhealthy on Polly: {result.problems[0]}'


def post_github_status(cfg: Config, sha: str, status: str, description: str) -> bool:
    """Returns False when no token is configured."""
    try:
        token = cfg.github_token_file.read_text().strip()
    except FileNotFoundError:
        return False
    except OSError as e:
        raise UpdateError(f'cannot read GitHub token: {e}') from e
    if not token or not cfg.github_repo:
        return False
    body = json.dumps({'state': status, 'description': description[:140],
                       'context': cfg.status_context}).encode()
    req = urllib.request.Request(
        f'{cfg.github_api.rstrip("/")}/repos/{cfg.github_repo}/statuses/{sha}', body, method='POST',
        headers={'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'birdpi-update',
                 'Content-Type': 'application/json'})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10):
            return True
    except urllib.error.HTTPError as e:
        e.close()
        raise UpdateError(f'GitHub status not posted: HTTP {e.code}') from e
    except (OSError, ValueError) as e:
        raise UpdateError(f'GitHub status not posted: {e}') from e


def announcement(command: str, result, last_boot: str | None) -> str | None:
    """What Polly says after verify; silent when nothing changed."""
    if command != 'verify':
        return None
    if result.status == 'rolled-back':
        return 'Update failed. I went back to the previous version.'
    if result.status != 'healthy':
        return None
    if result.fresh:
        return 'Update installed.' + (' Some setup changes need a human.' if result.manual else '')
    if last_boot == 'rolled-back':
        return "Update failed to install. I'm still on the old version."
    if last_boot == 'blocked':
        return 'Update skipped. Someone changed my files.'
    return None


def notify(cfg: Config, state: State, command: str, result) -> list[str]:
    """Best effort: GitHub commit status + Polly's announcement. Returns warnings."""
    warnings = []
    status = github_status(command, result)
    if status:
        try:
            post_github_status(cfg, *status)
        except UpdateError as e:
            warnings.append(str(e))
    message = announcement(command, result, state.load().get('last_boot'))
    if message and cfg.announce:
        try:
            Repo(cfg).run_step({**cfg.announce, 'name': 'announce',
                                'command': [*cfg.announce['command'], message]})
        except UpdateError as e:
            warnings.append(str(e))
    return warnings


def lms_rescan(host: str, port: int, wait: float) -> None:
    """Ask LMS to rescan its library, waiting for LMS to come up during boot."""
    deadline = time.monotonic() + wait
    while True:
        try:
            with socket.create_connection((host, port), timeout=5) as sock:
                sock.sendall(b'rescan\n')
                with contextlib.suppress(OSError):
                    sock.recv(1024)
                return
        except OSError as e:
            if time.monotonic() >= deadline:
                raise UpdateError(f'LMS CLI {host}:{port} unreachable: {e}') from e
            time.sleep(2)


def _print(fields: dict) -> None:
    for key, value in fields.items():
        if isinstance(value, list):
            for item in value:
                print(f'{key}={item}')
        elif value not in (None, ''):
            print(f'{key}={value}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='birdpi-update', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('check', help='fetch the deploy branch and compare; changes nothing')
    sub.add_parser('boot', help='before the app starts: install the deploy commit')
    sub.add_parser('verify', help='after the app starts: health check + rollback')
    sub.add_parser('status', help='print the state file')
    rescan = sub.add_parser('lms-rescan', help='ask LMS to rescan its music library')
    rescan.add_argument('--host', default='127.0.0.1')
    rescan.add_argument('--port', type=int, default=9090)
    rescan.add_argument('--wait', type=float, default=60.0)
    args = parser.parse_args(argv)

    notices: list[str] = []
    try:
        if args.command == 'lms-rescan':
            lms_rescan(args.host, args.port, args.wait)
            print('status=rescan-requested')
            return EXIT_OK
        cfg = Config.load(args.config)
        if args.command == 'check':
            result = check(cfg)
        elif args.command == 'status':
            print(json.dumps(State(cfg.state_dir).load(), indent=2))
            return EXIT_OK
        else:
            state = State(cfg.state_dir)
            with state.lock():
                try:
                    if args.command == 'boot':
                        result = boot(cfg, state)
                        state.update(last_boot=result.status)
                    else:
                        result = verify_and_recover(cfg, state, System())
                except UpdateError as e:
                    if args.command == 'boot':
                        state.update(last_boot='error')
                    state.record(args.command, status='error', error=str(e))
                    raise
                notices = notify(cfg, state, args.command, result)
                state.record(args.command, **asdict(result), notify_warnings=notices)
    except UpdateError as e:
        print(f'error: {e}', file=sys.stderr)
        return EXIT_ERROR

    _print({**asdict(result), 'notify_warning': notices})
    return result.exit_code


if __name__ == '__main__':
    sys.exit(main())
