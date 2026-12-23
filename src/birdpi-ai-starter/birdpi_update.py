#!/usr/bin/env python3
"""BirdPi updater: installs the deploy branch from GitHub at boot, rolls back if unhealthy.

Stdlib only so it runs with the system python3 even if the app venv is broken.
Installed outside the git checkout (e.g. /usr/local/sbin/birdpi-update).
After a healthy verify it updates its own script and systemd units from the verified
commit (read from GitHub, not from the app user's checkout). The voice service imports
the joke libraries itself. Dependency, music and setup changes are reported as
"needs manual setup" because checking out an older commit cannot undo them.

  birdpi-update check     fetch + compare (updates only the private ref refs/birdpi/deploy);
                          exit 0 = up to date, 10 = update available, 20 = blocked, 1 = error
  birdpi-update boot      before the app starts: check out the deploy commit;
                          exit 0 = up to date/applied/resumed/skipped bad/unverified, 20 = blocked, 1 = error
  birdpi-update verify    after the app starts: health check; roll back a fresh, unhealthy update;
                          exit 0 = healthy, 30 = rolled back, 1 = unhealthy / rollback failed
  birdpi-update status    print the state file

An update is only installed on top of a commit that passed verify (`last_good`), so a
rollback always lands on a known-good release. The first boot after installing the
updater only records that baseline; deploys apply from the next boot.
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
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONFIG = '/etc/birdpi/update.conf'
REMOTE_REF = 'refs/birdpi/deploy'
EXIT_OK, EXIT_ERROR, EXIT_AVAILABLE, EXIT_BLOCKED, EXIT_ROLLED_BACK = 0, 1, 10, 20, 30
HISTORY_LIMIT = 20

_STARTER = 'src/birdpi-ai-starter'
# Changes here need a human (re-run pi5_setup.sh / install_updater.sh); reported, never run.
DEFAULT_MANUAL_PATHS = [
    f'{_STARTER}/requirements-pi5.txt', 'music/',
    f'{_STARTER}/pi5_setup.sh', f'{_STARTER}/install.sh', f'{_STARTER}/install_polly_voice.sh',
    f'{_STARTER}/setup_llm.sh', f'{_STARTER}/vision/install_vision.sh', f'{_STARTER}/voice/install_voice.sh',
    f'{_STARTER}/install_updater.sh',
]
SELF_FILE = f'{_STARTER}/birdpi_update.py'
SELF_UNITS = ['birdpi-update.service', 'birdpi-update-verify.service']
# The message is appended as the last argument; runs as the app user.
DEFAULT_ANNOUNCE = {'cwd': _STARTER, 'command': ['.venv/bin/python', 'birdpi_bridge.py', 'say', '--text']}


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
    speech_url: str | None = 'http://127.0.0.1:8081/health/speech?bird=polly'
    # Relative to repo_dir; written by the voice service while it reads mic audio.
    voice_heartbeat: str | None = f'{_STARTER}/data/voice.heartbeat'
    voice_heartbeat_max_age: float = 15.0
    verify_timeout: float = 120.0
    settle_seconds: float = 20.0
    manual_paths: list[str] = field(default_factory=lambda: list(DEFAULT_MANUAL_PATHS))
    announce: dict | None = field(default_factory=lambda: dict(DEFAULT_ANNOUNCE))
    # Where install_updater.sh put the updater and its units; only existing files are replaced.
    self_path: str | None = '/usr/local/sbin/birdpi-update'
    units_dir: str | None = '/etc/systemd/system'

    def __post_init__(self):
        self.repo_dir = Path(self.repo_dir)
        self.state_dir = Path(self.state_dir)
        self.run_as = self.run_as or None
        self.services = list(self.services)
        self.manual_paths = list(self.manual_paths)
        self.fetch_timeout = float(self.fetch_timeout)
        self.verify_timeout = float(self.verify_timeout)
        self.settle_seconds = float(self.settle_seconds)
        self.voice_heartbeat_max_age = float(self.voice_heartbeat_max_age)
        if not (self.remote_url.startswith('https://') or Path(self.remote_url).is_absolute()):
            raise ValueError(f'remote_url must be https:// or an absolute path: {self.remote_url!r}')
        if self.announce is not None and not (isinstance(self.announce.get('command'), list)
                                              and self.announce['command']):
            raise ValueError(f'announce needs a command list: {self.announce!r}')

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


def _boot_id() -> str:
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return ''


class Repo:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def as_app_user(self, cmd: list[str]) -> list[str]:
        # Root must not own files in the app user's checkout.
        if self.cfg.run_as and os.geteuid() == 0:
            return ['runuser', '-u', self.cfg.run_as, '--', *cmd]
        return cmd

    def git(self, *args: str, timeout: float = 15, input: str | None = None) -> str:
        cmd = self.as_app_user(['git', '-C', str(self.cfg.repo_dir), *args])
        r = _run(cmd, timeout, f'git {args[0]}', env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'}, input=input)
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

    def changed_files(self, old: str, new: str) -> list[str]:
        if old == new:
            return []
        return [p for p in self.git('diff', '--name-only', '-z', '--no-renames', old, new).split('\0') if p]

    def tree(self, rev: str) -> dict[str, tuple[str, str]]:
        """path -> (mode, object id) for every file tracked in `rev`."""
        entries = {}
        for record in self.git('ls-tree', '-r', '-z', '--full-tree', rev, timeout=60).split('\0'):
            if record:
                meta, path = record.split('\t', 1)
                mode, _, oid = meta.split(' ')
                entries[path] = (mode, oid)
        return entries

    def _holds_blob(self, path: str, mode: str, oid: str) -> bool:
        full = self.cfg.repo_dir / path
        if mode == '120000':
            return full.is_symlink() and self.git(
                'hash-object', '--stdin', '--no-filters', input=os.readlink(full)).strip() == oid
        return not full.is_symlink() and full.is_file() and self.git('hash-object', '--', path).strip() == oid

    def _untracked_under(self, path: str, owned: set[str]) -> list[str]:
        found = []
        for dirpath, dirnames, filenames in os.walk(self.cfg.repo_dir / path):
            for name in filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
                rel = Path(dirpath, name).relative_to(self.cfg.repo_dir).as_posix()
                if rel not in owned:
                    found.append(rel)
        return found

    def collisions(self, target: str, owners: list[str]) -> list[str]:
        """Local paths no owner tracks that a forced checkout of `target` would overwrite or delete.

        Covers a file in the way of a new file, of a new directory, and a directory (with
        untracked contents) in the way of a new file. A file that already holds exactly what
        `target` wants (a checkout cut short by a power loss) is not a collision.
        """
        wanted = self.tree(target)
        owned: set[str] = set()
        for rev in dict.fromkeys(owners):
            owned.update(self.tree(rev))
        root = self.cfg.repo_dir
        found: set[str] = set()
        for path in sorted(wanted.keys() - owned):
            mode, oid = wanted[path]
            if mode == '160000':
                continue
            parts = path.split('/')
            parents = ('/'.join(parts[:i]) for i in range(1, len(parts)))
            blocked = next((p for p in parents if p not in owned and (
                (root / p).is_symlink() or (os.path.lexists(root / p) and not (root / p).is_dir()))), None)
            if blocked:
                found.add(blocked)
            elif (root / path).is_dir() and not (root / path).is_symlink():
                found.update(self._untracked_under(path, owned))
            elif os.path.lexists(root / path) and not self._holds_blob(path, mode, oid):
                found.add(path)
        return sorted(found)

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

    def amend_last(self, **details) -> None:
        history = self.load().get('history', [])
        if history:
            history[-1].update(details)
            self.update(history=history)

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


def _checkout_safely(repo: Repo, target: str, owners: list[str]) -> None:
    collisions = repo.collisions(target, owners)
    if collisions:
        raise UpdateError(f'checkout of {target[:12]} would overwrite local files: {", ".join(collisions[:5])}')
    repo.checkout(target)


def _installed(state: State, repo: Repo, result: BootResult) -> BootResult:
    """Record a finished install in one write."""
    result.manual = [p for p in repo.changed_files(result.local, result.remote)
                     if _matches(p, repo.cfg.manual_paths)]
    state.update(op=None, current=result.remote, pending_verify=result.remote, needs_manual=result.manual,
                 rollback_to=result.local)
    return result


def boot(cfg: Config, state: State) -> BootResult:
    """Bring the checkout to the deploy commit. Raises UpdateError when offline."""
    repo = Repo(cfg)
    st = state.load()
    op = st.get('op')
    if op:
        # A power cut interrupted a switch: finish exactly that one; fetch again next boot.
        _checkout_safely(repo, op['target'], [op['from'], repo.head()])
        result = BootResult(f'resumed-{op["kind"]}', op['from'], op['target'])
        if op['kind'] == 'revert':
            # The op stays until verify has health-checked the restored release.
            state.update(current=op['target'])
            return result
        return _installed(state, repo, result)

    found = check(cfg)
    if found.status != 'update-available':
        result = BootResult(found.status, found.local, found.remote, found.modified)
    elif found.remote == st.get('bad'):
        result = BootResult('skipped-bad', found.local, found.remote)
    elif found.local != st.get('last_good'):
        # Rolling back must land on a verified release; never stack an update on an unverified one.
        result = BootResult('unverified', found.local, found.remote)
    else:
        result = BootResult('blocked', found.local, found.remote,
                            collisions=repo.collisions(found.remote, [found.local]))
        if not result.collisions:
            state.update(op={'kind': 'install', 'from': found.local, 'target': found.remote})
            repo.checkout(found.remote)
            result.status = 'applied'
            return _installed(state, repo, result)
    return result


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

    def http_ok(self, url: str, timeout: float = 5.0) -> bool:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url, timeout=timeout) as resp:
                return resp.status == 200
        except (OSError, ValueError):
            return False

    def heartbeat_age(self, path: Path) -> float | None:
        """Seconds since the voice service last read mic audio during this boot, else None."""
        try:
            beat = json.loads(Path(path).read_text())
            if beat['boot_id'] != _boot_id():
                return None
            return time.monotonic() - float(beat['monotonic'])
        except (OSError, ValueError, TypeError, KeyError):
            return None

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

    def daemon_reload(self) -> None:
        self._systemctl('daemon-reload', [])

    def undervoltage(self) -> bool:
        """True if the Pi's supply sagged since boot (firmware bits 0 and 16); False if unknown."""
        try:
            r = _run(['vcgencmd', 'get_throttled'], 10, 'vcgencmd')
            return bool(int(r.stdout.strip().split('=')[1], 16) & 0x10001)
        except (UpdateError, IndexError, ValueError):
            return False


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
    if cfg.voice_heartbeat:
        age = system.heartbeat_age(cfg.repo_dir / cfg.voice_heartbeat)
        if age is None or age > cfg.voice_heartbeat_max_age:
            problems.append('voice service is not hearing the mic')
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
    # Once, at the end: a real synthesis with Polly's voice, not just a listening socket.
    if cfg.speech_url and not system.http_ok(cfg.speech_url, timeout=60):
        return VerifyResult(False, ['TTS cannot synthesize Polly speech'])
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
    undervoltage: bool = False

    @property
    def exit_code(self) -> int:
        return {'healthy': EXIT_OK, 'rolled-back': EXIT_ROLLED_BACK}.get(self.status, EXIT_ERROR)


def verify_and_recover(cfg: Config, state: State, system: System) -> VerifyReport:
    """Health-check HEAD; if it is a fresh, unhealthy update, return to the rollback commit."""
    repo = Repo(cfg)
    head = repo.head()
    st = state.load()
    op = st.get('op')
    if op and op['kind'] == 'revert':
        # A rollback was cut short; boot has redone the checkout, now check the fallback.
        return _finish_revert(cfg, state, system, repo, op, VerifyReport('rolled-back', op['from'], head, True))
    if op:
        return VerifyReport('interrupted', head, head, error='an install is unfinished; boot retries it')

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
        if fresh:
            state.update(pending_verify=None)
        return report

    # A forced checkout discards edits and untracked files in the way: check before touching anything.
    blockers = repo.modified_tracked_files() or repo.collisions(target, [head])
    if blockers:
        report.status = 'rollback-failed'
        report.error = f'local files block the rollback: {", ".join(blockers[:5])}'
        state.update(pending_verify=None, bad=head)
        return report

    # `bad` + the revert op are one write: from here on, boot and verify finish the revert.
    op = {'kind': 'revert', 'from': head, 'target': target}
    state.update(op=op, bad=head, pending_verify=None)
    report.status = 'rolled-back'
    try:
        system.stop(cfg.services)
        repo.checkout(target)
        state.update(current=target)
    except UpdateError as e:
        report.status, report.error = 'rollback-failed', str(e)
    try:
        system.start(cfg.services)
    except UpdateError as e:
        report.status, report.error = 'rollback-failed', '; '.join(filter(None, [report.error, str(e)]))
    return _finish_revert(cfg, state, system, repo, op, report)


def _finish_revert(cfg: Config, state: State, system: System, repo: Repo, op: dict,
                   report: VerifyReport) -> VerifyReport:
    """Health-check the restored release; the revert op is cleared only once that is known."""
    report.current = repo.head()
    if report.current != op['target']:
        report.status = 'rollback-failed'
        report.error = report.error or 'checkout did not reach the rollback commit'
    if report.status == 'rollback-failed':
        # The op stays: the next boot redoes the checkout and this check runs again.
        return report

    second = verify(cfg, system)
    report.problems += [f'after rollback: {p}' for p in second.problems]
    if second.healthy:
        report.status, report.rolled_back_to = 'rolled-back', op['target']
        changes = {'last_good': op['target']}
    else:
        # `bad` stays set: retrying the same commit needs a new push, never an automatic flip-flop.
        report.status, changes = 'rollback-unhealthy', {}
    state.update(op=None, current=op['target'], **changes)
    return report


def announcement(command: str, result, last_boot: str | None) -> str | None:
    """What Polly says after verify, plus a power warning if her supply sagged."""
    message = _result_line(command, result, last_boot)
    if command == 'verify' and getattr(result, 'undervoltage', False):
        return f'{message} {POWER_LINE}' if message else POWER_LINE
    return message


POWER_LINE = 'My power supply is too weak. Some things may not work.'


def _result_line(command: str, result, last_boot: str | None) -> str | None:
    if command != 'verify':
        return None
    if result.status == 'rolled-back':
        return 'Update failed. I went back to the previous version.'
    if result.status in ('rollback-failed', 'rollback-unhealthy') or (result.status == 'unhealthy' and result.fresh):
        return 'Update failed and I could not recover. I need help.'
    if result.status != 'healthy':
        return None
    if result.fresh:
        return 'Update installed.' + (' Some setup changes need a human.' if result.manual else '')
    if last_boot == 'blocked':
        return 'Update skipped because of local changes on me.'
    if last_boot == 'unverified':
        return 'An update is waiting. Reboot me again to install it.'
    if last_boot == 'error':
        return "I couldn't check for updates. Polly is now running."
    return 'No update installed. Polly is now running.'


def notify(cfg: Config, state: State, command: str, result) -> list[str]:
    """Best effort: Polly says the result out loud. Returns warnings."""
    warnings = []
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


def _trusted_file(cfg: Config, sha: str, path: str) -> str:
    """`path` at `sha` straight from the remote: root never runs code from the app user's checkout."""
    if Path(cfg.remote_url).is_absolute():
        r = _run(['git', '-C', cfg.remote_url, 'show', f'{sha}:{path}'], 30, f'read {path}')
        if r.returncode:
            raise UpdateError(f'read {path} at {sha[:12]}: {r.stderr.strip()[-300:]}')
        return r.stdout
    m = re.fullmatch(r'https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?', cfg.remote_url)
    if not m:
        raise UpdateError('self-update needs a github.com remote_url')
    url = f'https://raw.githubusercontent.com/{m[1]}/{m[2]}/{sha}/{path}'
    try:
        with urllib.request.urlopen(url, timeout=cfg.fetch_timeout) as resp:
            return resp.read().decode('utf-8')
    except (OSError, UnicodeDecodeError) as e:
        raise UpdateError(f'download {path} at {sha[:12]}: {e}') from e


def update_self(cfg: Config, sha: str, config_path: str, system: System) -> tuple[list[str], list[str]]:
    """After a healthy verify: bring the installed updater and units to `sha`. Returns (installed, warnings)."""
    targets = [(SELF_FILE, Path(cfg.self_path))] if cfg.self_path else []
    if cfg.units_dir:
        targets += [(f'{_STARTER}/systemd/{u}', Path(cfg.units_dir) / u) for u in SELF_UNITS]
    # The checkout only hints that something changed; what gets installed comes from the remote.
    changed = [(src, dst) for src, dst in targets if dst.is_file() and (cfg.repo_dir / src).is_file()
               and (cfg.repo_dir / src).read_text() != dst.read_text()]
    if not changed:
        return [], []
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        return [], [f'self-update: not a commit id: {sha!r}']
    staged = []
    try:
        for src, dst in changed:
            text = _trusted_file(cfg, sha, src)
            if text == dst.read_text():
                continue
            if dst.suffix == '.service' and not ('[Service]' in text and 'ExecStart=' in text):
                raise UpdateError(f'{src} at {sha[:12]} is not a service unit')
            tmp = dst.with_name(dst.name + '.new')
            _write_synced(tmp, text, dst.stat().st_mode & 0o7777)
            staged.append((tmp, dst))
            if src == SELF_FILE:
                r = _run([sys.executable, str(tmp), '--config', str(config_path), 'status'], 60, 'new updater self-test')
                # An empty or broken file can exit 0 too: the real updater prints the state as JSON.
                try:
                    ok = r.returncode == 0 and isinstance(json.loads(r.stdout), dict)
                except ValueError:
                    ok = False
                if not ok:
                    raise UpdateError(f'new updater failed its self-test: {(r.stderr or r.stdout).strip()[-300:]}')
        for tmp, dst in staged:
            os.replace(tmp, dst)
        for folder in {dst.parent for _, dst in staged}:
            _fsync_dir(folder)
        if any(dst.suffix == '.service' for _, dst in staged):
            system.daemon_reload()
    except (UpdateError, OSError) as e:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        return [], [f'self-update: {e}']
    return [str(dst) for _, dst in staged], []


def _write_synced(path: Path, text: str, mode: int) -> None:
    # Polly can lose power right after this (brownouts): unsynced data came back as 0-byte files.
    with open(path, 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, mode)


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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
    installed: list[str] = []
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
                system = System()
                try:
                    if args.command == 'boot':
                        result = boot(cfg, state)
                        state.update(last_boot=result.status)
                    else:
                        result = verify_and_recover(cfg, state, system)
                except UpdateError as e:
                    if args.command == 'boot':
                        state.update(last_boot='error')
                    state.record(args.command, status='error', error=str(e))
                    raise
                if args.command == 'verify':
                    result.undervoltage = system.undervoltage()
                    if result.status == 'healthy':
                        installed, notices = update_self(cfg, result.current, args.config, system)
                # Saved before Polly speaks: a brownout mid-announcement must not lose the result.
                state.record(args.command, **asdict(result), notify_warnings=notices, self_update=installed)
                warnings = notify(cfg, state, args.command, result)
                if warnings:
                    notices += warnings
                    state.amend_last(notify_warnings=notices)
    except UpdateError as e:
        print(f'error: {e}', file=sys.stderr)
        return EXIT_ERROR

    _print({**asdict(result), 'notify_warning': notices, 'self_update': installed})
    return result.exit_code


if __name__ == '__main__':
    sys.exit(main())
