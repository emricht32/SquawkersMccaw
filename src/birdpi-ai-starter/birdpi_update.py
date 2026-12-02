#!/usr/bin/env python3
"""BirdPi updater: installs the deploy branch from GitHub at boot, rolls back if unhealthy.

Stdlib only so it runs with the system python3 even if the app venv is broken.
Installed outside the git checkout (e.g. /usr/local/sbin/birdpi-update).
Updates are code only: dependency, catalog, music and setup changes are reported as
"needs manual setup" because checking out an older commit cannot undo them.

  birdpi-update check     fetch + compare (updates only the private ref refs/birdpi/deploy);
                          exit 0 = up to date, 10 = update available, 20 = blocked, 1 = error
  birdpi-update boot      before the app starts: check out the deploy commit;
                          exit 0 = up to date/applied/resumed/skipped bad, 20 = blocked, 1 = error
  birdpi-update verify    after the app starts: health check; roll back a fresh, unhealthy update;
                          exit 0 = healthy, 30 = rolled back, 1 = unhealthy / rollback failed
  birdpi-update status    print the state file
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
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
UNPOSTED_LIMIT = 10

_STARTER = 'src/birdpi-ai-starter'
# Changes here need a human (re-run pi5_setup.sh / install_updater.sh); reported, never run.
DEFAULT_MANUAL_PATHS = [
    f'{_STARTER}/requirements-pi5.txt', f'{_STARTER}/libraries/birdpi_comedy_library.json', 'music/',
    f'{_STARTER}/pi5_setup.sh', f'{_STARTER}/install.sh', f'{_STARTER}/install_polly_voice.sh',
    f'{_STARTER}/setup_llm.sh', f'{_STARTER}/vision/install_vision.sh', f'{_STARTER}/voice/install_voice.sh',
    f'{_STARTER}/birdpi_update.py', f'{_STARTER}/install_updater.sh', f'{_STARTER}/systemd/',
]
# The message is appended as the last argument; runs as the app user.
DEFAULT_ANNOUNCE = {'cwd': _STARTER, 'command': ['.venv/bin/python', 'birdpi_bridge.py', 'say', '--text']}
_GITHUB_URL_RE = re.compile(r'^https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$')
_GITHUB_REPO_RE = re.compile(r'^[\w.-]+/[\w.-]+$')
_TOKEN_RE = re.compile(r'^[A-Za-z0-9_]+$')


class UpdateError(Exception):
    pass


def _matches(path: str, patterns: list[str]) -> bool:
    return any(path == p or (p.endswith('/') and path.startswith(p)) for p in patterns)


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
    manual_paths: list[str] = field(default_factory=lambda: list(DEFAULT_MANUAL_PATHS))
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
        self.manual_paths = list(self.manual_paths)
        self.fetch_timeout = float(self.fetch_timeout)
        self.verify_timeout = float(self.verify_timeout)
        self.settle_seconds = float(self.settle_seconds)
        if not (self.remote_url.startswith('https://') or Path(self.remote_url).is_absolute()):
            raise ValueError(f'remote_url must be https:// or an absolute path: {self.remote_url!r}')
        if self.announce is not None and not (isinstance(self.announce.get('command'), list)
                                              and self.announce['command']):
            raise ValueError(f'announce needs a command list: {self.announce!r}')
        if self.github_repo is None:
            match = _GITHUB_URL_RE.match(self.remote_url)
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
        _check_branch(data['branch'])
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        try:
            return cls(**known)
        except (TypeError, ValueError) as e:
            raise UpdateError(f'invalid value in config {path}: {e}') from e


def _check_branch(branch: str) -> None:
    ok = isinstance(branch, str) and not branch.startswith('-') and subprocess.run(
        ['git', 'check-ref-format', f'refs/heads/{branch}'], capture_output=True).returncode == 0
    if not ok:
        raise UpdateError(f'invalid branch name: {branch!r}')


def _run(cmd: list[str], timeout: float, what: str, **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as e:
        raise UpdateError(f'{what} timed out after {timeout:g}s') from e
    except OSError as e:
        raise UpdateError(f'{what}: {e}') from e


class Repo:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def as_app_user(self, cmd: list[str]) -> list[str]:
        # Root must not own files in the app user's checkout.
        if self.cfg.run_as and os.geteuid() == 0:
            return ['runuser', '-u', self.cfg.run_as, '--', *cmd]
        return cmd

    def git(self, *args: str, timeout: float = 15) -> str:
        cmd = self.as_app_user(['git', '-C', str(self.cfg.repo_dir), *args])
        r = _run(cmd, timeout, f'git {args[0]}', env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
        if r.returncode:
            raise UpdateError(f'git {args[0]} failed: {r.stderr.strip()}')
        return r.stdout

    def head(self) -> str:
        return self.git('rev-parse', 'HEAD').strip()

    def modified_tracked_files(self) -> list[str]:
        out = self.git('status', '--porcelain', '-z', '--untracked-files=no')
        return [entry[3:] for entry in out.split('\0') if entry]

    def fetch_remote(self) -> str:
        self.git('fetch', '--quiet', '--no-tags', self.cfg.remote_url,
                 f'+refs/heads/{self.cfg.branch}:{REMOTE_REF}', timeout=self.cfg.fetch_timeout)
        return self.git('rev-parse', REMOTE_REF).strip()

    def changed_files(self, old: str, new: str, added_only: bool = False) -> list[str]:
        if old == new:
            return []
        args = ['diff', '--name-only', '-z', '--no-renames', old, new]
        if added_only:
            args.insert(4, '--diff-filter=A')
        return [p for p in self.git(*args).split('\0') if p]

    def collisions(self, old: str, new: str) -> list[str]:
        """Files `new` starts tracking that already exist untracked/ignored here (checkout would clobber them)."""
        return [p for p in self.changed_files(old, new, added_only=True)
                if os.path.lexists(self.cfg.repo_dir / p)]

    def checkout(self, sha: str) -> None:
        self.git('checkout', '--quiet', '--force', '--detach', sha, timeout=120)


class State:
    """Small JSON file; every transition is one durable write so a power cut never splits it."""

    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.path = self.dir / 'state.json'

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def update(self, **changes) -> dict:
        data = {**self.load(), **changes}
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            f.write(json.dumps(data, indent=2) + '\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        dir_fd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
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
    collisions: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return EXIT_BLOCKED if self.status == 'blocked' else EXIT_OK


def _finish(state: State, repo: Repo, op: dict, prior: dict) -> list[str]:
    """Complete an install/revert recorded in `op`; returns manual paths for an install."""
    repo.checkout(op['target'])
    if op['kind'] == 'revert':
        state.update(op=None, current=op['target'], pending_verify=None)
        return []
    manual = [p for p in repo.changed_files(op['from'], op['target']) if _matches(p, repo.cfg.manual_paths)]
    last_good = prior.get('last_good')
    state.update(op=None, current=op['target'], pending_verify=op['target'], needs_manual=manual,
                 rollback_to=last_good if last_good not in (None, op['target']) else op['from'])
    return manual


def boot(cfg: Config, state: State) -> BootResult:
    """Bring the checkout to the deploy commit. Raises UpdateError when offline."""
    repo = Repo(cfg)
    st = state.load()
    op = st.get('op')
    if op:
        # A power cut interrupted a switch: finish exactly that one; fetch again next boot.
        manual = _finish(state, repo, op, st)
        return BootResult(f'resumed-{op["kind"]}', op['from'], op['target'], manual=manual)

    found = check(cfg)
    if found.status != 'update-available':
        return BootResult(found.status, found.local, found.remote, found.modified)
    if found.remote == st.get('bad'):
        return BootResult('skipped-bad', found.local, found.remote)
    collisions = repo.collisions(found.local, found.remote)
    if collisions:
        return BootResult('blocked', found.local, found.remote, collisions=collisions)

    op = {'kind': 'install', 'from': found.local, 'target': found.remote}
    state.update(op=op)
    manual = _finish(state, repo, op, st)
    return BootResult('applied', found.local, found.remote, manual=manual)


class System:
    """systemd + HTTP probes; replaced by a fake in tests."""

    def service(self, name: str) -> tuple[str, int]:
        try:
            r = _run(['systemctl', 'show', '-p', 'ActiveState', '-p', 'NRestarts', name], 15, 'systemctl show')
        except UpdateError:
            return 'unknown', 0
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

    def _systemctl(self, action: str, names: list[str]) -> None:
        r = _run(['systemctl', action, *names], 120, f'systemctl {action}')
        if r.returncode:
            raise UpdateError(f'systemctl {action} failed: {r.stderr.strip()[-300:]}')

    def stop(self, names: list[str]) -> None:
        self._systemctl('stop', names)

    def start(self, names: list[str]) -> None:
        self._systemctl('start', names)


@dataclass
class VerifyResult:
    healthy: bool
    problems: list[str] = field(default_factory=list)


def _probe(cfg: Config, system: System, baseline: dict[str, int] | None = None) -> tuple[list[str], dict[str, int]]:
    problems, restarts = [], {}
    for name in cfg.services:
        active, restarts[name] = system.service(name)
        if active != 'active':
            problems.append(f'{name} is {active}')
        elif baseline is not None and restarts[name] > baseline[name]:
            problems.append(f'{name} restarted while settling')
    if cfg.health_url and not system.http_ok(cfg.health_url):
        problems.append('TTS /health not OK')
    return problems, restarts


def verify(cfg: Config, system: System, poll_seconds: float = 2.0) -> VerifyResult:
    """Wait for the app to come up, then require it to stay up (polled) for settle_seconds."""
    deadline = system.now() + cfg.verify_timeout
    while True:
        problems, baseline = _probe(cfg, system)
        if not problems:
            break
        if system.now() >= deadline:
            return VerifyResult(False, problems)
        system.sleep(poll_seconds)

    settle_end = system.now() + cfg.settle_seconds
    while system.now() < settle_end:
        system.sleep(min(poll_seconds, settle_end - system.now()))
        problems, _ = _probe(cfg, system, baseline)
        if problems:
            return VerifyResult(False, problems)
    return VerifyResult(True)


@dataclass
class VerifyReport:
    status: str
    checked: str
    current: str
    fresh: bool = False
    rolled_back_to: str | None = None
    problems: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def exit_code(self) -> int:
        return {'healthy': EXIT_OK, 'rolled-back': EXIT_ROLLED_BACK}.get(self.status, EXIT_ERROR)


def verify_and_recover(cfg: Config, state: State, system: System) -> VerifyReport:
    """Health-check HEAD; if it is a fresh, unhealthy update, return to the rollback commit."""
    repo = Repo(cfg)
    head = repo.head()
    st = state.load()
    fresh = st.get('pending_verify') == head
    report = VerifyReport('healthy', head, head, fresh, manual=(st.get('needs_manual') or []) if fresh else [])
    first = verify(cfg, system)
    if first.healthy:
        state.update(pending_verify=None, last_good=head, current=head)
        return report

    report.problems = first.problems
    target = st.get('rollback_to')
    if not fresh or not target or target in (head, st.get('bad')):
        report.status = 'unhealthy'
        return report

    # `bad` + the revert op are one write: a power cut from here on finishes the revert at boot.
    state.update(op={'kind': 'revert', 'from': head, 'target': target}, bad=head, pending_verify=None)
    try:
        system.stop(cfg.services)
        repo.checkout(target)
        state.update(op=None, current=target)
    except UpdateError as e:
        report.status, report.error = 'rollback-failed', str(e)
    try:
        system.start(cfg.services)
    except UpdateError as e:
        report.status, report.error = 'rollback-failed', '; '.join(filter(None, [report.error, str(e)]))
    report.current = repo.head()
    if report.status == 'rollback-failed' or report.current != target:
        report.status = 'rollback-failed'
        return report

    second = verify(cfg, system)
    report.problems += [f'after rollback: {p}' for p in second.problems]
    if second.healthy:
        state.update(last_good=target)
        report.status, report.rolled_back_to = 'rolled-back', target
    else:
        # `bad` stays set: retrying the same commit needs a new push, never an automatic flip-flop.
        report.status = 'rollback-unhealthy'
    return report


# Fixed strings only: the repo is public, so no step output, paths or errors go to GitHub.
_STATUS_TEXT = {
    ('boot', 'applied'): ('pending', 'Installed on Polly, checking health'),
    ('boot', 'resumed-install'): ('pending', 'Installed on Polly after a power cut, checking health'),
    ('verify', 'rolled-back'): ('failure', 'Unhealthy on Polly; rolled back to the previous version'),
    ('verify', 'rollback-failed'): ('failure', 'Unhealthy on Polly; rollback failed, needs attention'),
    ('verify', 'rollback-unhealthy'): ('failure', 'Unhealthy on Polly; previous version unhealthy too'),
}


def github_status(command: str, result) -> tuple[str, str, str] | None:
    """(sha, state, description) to show on the commit in GitHub, or None."""
    if command == 'boot':
        if result.status == 'blocked':
            reason = 'would overwrite local files' if result.collisions else 'files were edited on Polly'
            return result.remote, 'failure', f'Not installed: {reason}'
        text = _STATUS_TEXT.get(('boot', result.status))
        return (result.remote, *text) if text else None
    if not result.fresh:
        return None
    if result.status == 'healthy':
        return result.checked, 'success', 'Healthy on Polly' + (' (needs manual setup)' if result.manual else '')
    if result.status == 'unhealthy':
        return result.checked, 'failure', 'Unhealthy on Polly'
    return (result.checked, *_STATUS_TEXT[('verify', result.status)])


def post_github_status(cfg: Config, sha: str, status: str, description: str) -> bool:
    """Returns False when no token is configured."""
    try:
        token = cfg.github_token_file.read_text().strip()
    except FileNotFoundError:
        return False
    except OSError as e:
        raise UpdateError(f'cannot read GitHub token file: {e.strerror}') from e
    if not token or not cfg.github_repo:
        return False
    if not _TOKEN_RE.match(token):
        raise UpdateError('GitHub token file is malformed')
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
    except urllib.error.URLError as e:
        raise UpdateError(f'GitHub status not posted: {e.reason}') from e
    except (OSError, ValueError) as e:
        raise UpdateError(f'GitHub status not posted: {type(e).__name__}') from e


def announcement(command: str, result, last_boot: str | None) -> str | None:
    """What Polly says after verify; silent when nothing changed."""
    if command != 'verify':
        return None
    if result.status == 'rolled-back':
        return 'Update failed. I went back to the previous version.'
    if result.status in ('rollback-failed', 'rollback-unhealthy'):
        return 'Update failed and I could not recover. I need help.'
    if result.status != 'healthy':
        return None
    if result.fresh:
        return 'Update installed.' + (' Some setup changes need a human.' if result.manual else '')
    if last_boot == 'blocked':
        return 'Update skipped because of local changes on me.'
    return None


def notify(cfg: Config, state: State, command: str, result) -> list[str]:
    """Best effort: GitHub commit status (queued and retried) + Polly's line. Returns warnings."""
    warnings = []
    queue = list(state.load().get('unposted') or [])
    status = github_status(command, result)
    if status:
        queue.append(list(status))
        state.update(unposted=queue[-UNPOSTED_LIMIT:])
    unposted = []
    for item in queue[-UNPOSTED_LIMIT:]:
        try:
            post_github_status(cfg, *item)
        except UpdateError as e:
            warnings.append(str(e))
            unposted.append(item)
    if queue:
        state.update(unposted=unposted)

    message = announcement(command, result, state.load().get('last_boot'))
    if message and cfg.announce:
        repo = Repo(cfg)
        cmd = repo.as_app_user([*cfg.announce['command'], message])
        try:
            r = _run(cmd, 180, 'announce', cwd=cfg.repo_dir / cfg.announce.get('cwd', '.'))
            if r.returncode:
                warnings.append(f'announce exited {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}')
        except UpdateError as e:
            warnings.append(str(e))
    return warnings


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
    sub.add_parser('check', help='fetch the deploy branch and compare')
    sub.add_parser('boot', help='before the app starts: install the deploy commit')
    sub.add_parser('verify', help='after the app starts: health check + rollback')
    sub.add_parser('status', help='print the state file')
    args = parser.parse_args(argv)

    notices: list[str] = []
    try:
        cfg = Config.load(args.config)
        state = State(cfg.state_dir)
        if args.command == 'status':
            print(json.dumps(state.load(), indent=2))
            return EXIT_OK
        with state.lock():
            if args.command == 'check':
                result = check(cfg)
            else:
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
