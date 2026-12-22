"""OS write/network isolation and CLI-owned control-state observations.

Only checkout and fresh command scratch are writable. A missing backend is
explicit evidence, never permission to accept. Child processes inherit policy.
On macOS, LaunchServices opens and Apple events are denied because an app they
start runs outside the profile (T48b). Mach lookups are an allow-list and bwrap
unshares every namespace with a private /run (T56).
"""

from contextvars import ContextVar
from functools import lru_cache, wraps
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import subprocess
import tempfile

from orcexe import ledger, proc
from orcexe.envfilter import child_env


_active = ContextVar('orcexe_isolation', default=None)


class CwdChanged(ValueError):
    """The command directory is a link, missing, or no longer the directory its caller created."""

    def __init__(self):
        super().__init__('sandbox_cwd_changed')


def identity(path):
    """Record a directory's (st_dev, st_ino) before its caller's first command there.

    This cannot detect replacement if the old directory is removed and its inode
    is reused; keeping the old directory alive prevents that reuse.
    """
    info = os.lstat(path)
    return info.st_dev, info.st_ino


class StateTampered(ValueError):
    def __init__(self, detail=None):
        super().__init__('state_tampered')
        # Generic .detail means an unanchored plan decision to existing CLI callers.
        self.tamper_detail = _short_detail(detail)


def _short_detail(detail):
    """Bound a check/path diagnostic and escape untrusted filename controls."""
    if detail is None:
        return None
    safe = ''.join(char if char.isprintable() else ascii(char)[1:-1] for char in detail)
    return safe if len(safe) <= 240 else safe[:237] + '...'


def backend():
    # Injection for hermetic regression tests and unsupported hosts.
    if os.environ.get('ORCEXE_NO_SANDBOX') == '1':
        return 'none'
    return _available_backend()


def _available_backend():
    return _probe()[0]


def unavailable_reason():
    """Why no OS sandbox is available on this host ('' when one is)."""
    if os.environ.get('ORCEXE_NO_SANDBOX') == '1':
        return 'ORCEXE_NO_SANDBOX=1'
    return _probe()[1]


def _bwrap_argv(bwrap, checkout, temporary):
    return [bwrap, '--die-with-parent', '--ro-bind', '/', '/',
            '--bind', str(checkout), str(checkout), '--bind', str(temporary), str(temporary),
            '--dev', '/dev', '--tmpfs', '/run',
            # T56: all namespaces (network included); /run hides the session bus
            # (/run/user/<uid>/bus) and the docker socket.
            '--unshare-all', '--chdir', str(checkout), '--']


def _bwrap_setup_failed(result):
    # bwrap reports its own setup errors (user namespace denied, e.g. by Ubuntu
    # 24.04 AppArmor, or a mount refused) as "bwrap: ..." with exit 1 before the
    # command starts. A child forging this only downgrades evidence to 'none'.
    return (result.status == 'exited' and result.returncode == 1
            and result.stderr_tail.lstrip().startswith('bwrap:'))


@lru_cache(maxsize=1)
def _probe():
    """Create a sandbox shaped like `run` uses; any refusal means 'none' (T63b)."""
    mode, command = None, None
    with tempfile.TemporaryDirectory(prefix='orcexe-probe-') as raw:
        scratch = Path(raw).resolve()
        if sys.platform == 'darwin' and os.access('/usr/bin/sandbox-exec', os.X_OK):
            mode = 'seatbelt'
            command = ['/usr/bin/sandbox-exec', '-p', profile(scratch, scratch), '/usr/bin/true']
        elif sys.platform.startswith('linux') and shutil.which('bwrap'):
            mode = 'bwrap'
            command = _bwrap_argv(shutil.which('bwrap'), scratch, scratch) + ['/usr/bin/true']
        if command is None:
            return 'none', 'no OS sandbox backend (sandbox-exec or bwrap) on this host'
        try:
            done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, env=child_env()[0], timeout=5)
        except (OSError, subprocess.TimeoutExpired) as error:
            return 'none', '{} probe failed: {}'.format(mode, type(error).__name__)
    if done.returncode == 0:
        return mode, ''
    detail = ' '.join(done.stderr.decode('utf-8', 'replace').split())[-200:]
    return 'none', '{} cannot create a sandbox on this host (exit {}): {}'.format(
        mode, done.returncode, detail or 'no stderr')


def _escape(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t') + '"'


def _quote(path):
    return _escape(str(Path(path).resolve()))


def _quote_entry(path):
    """The entry itself, never its target: a symlink in an exec chain must be readable as a link."""
    path = Path(os.path.abspath(path))
    return _escape(str(path.parent.resolve() / path.name))


def profile(checkout, temporary):
    return ('(version 1)\n(allow default)\n(deny file-write*)\n'
            '(deny network-outbound)\n'
            # LaunchServices (`open`) and Apple events start or drive processes
            # outside this profile, which would escape the write policy (T48b).
            '(deny lsopen)\n(deny appleevent-send)\n'
            # T56: no mach service is reachable (pasteboard, ps via launchd, ...)
            # except this allow-list, each needed by a measured tool.
            '(deny mach-lookup)\n(allow mach-lookup\n'
            # getpwuid / getgrgid (git, python, ssh resolve the user through these).
            ' (global-name "com.apple.system.opendirectoryd.libinfo")\n'
            ' (global-name "com.apple.system.opendirectoryd.membership"))\n'
            '(allow file-write* (subpath ' + _quote(checkout)
            + ') (subpath ' + _quote(temporary) + ')\n'
            ' (literal "/dev/null") (literal "/dev/tty")'
            ' (literal "/dev/dtracehelper") (subpath "/dev/fd"))\n'
            # The roots stay in place: a command must not remove, rename, swap or
            # replace its checkout or scratch with a link, which would move the next
            # command's cwd and write grant elsewhere. Content, times, modes and
            # xattrs of the roots stay writable (touch ., tar ./, xattr -w .); their
            # flags (chflags) and owner do not.
            '(deny file-write-unlink file-write-create file-write-flags file-write-owner'
            ' (literal ' + _quote(checkout) + ') (literal ' + _quote(temporary) + '))\n'
            # An unprivileged user may mount devfs onto a directory it owns, which also
            # moves the next command's cwd (st_dev changes); no command needs to mount.
            '(deny file-mount file-unmount)\n')


# Executor test tool only (decision 038, security review P1): system and toolchain
# prefixes a read-restricted run may read. The gate keeps `profile` above.
SYSTEM_READS = ('/usr', '/bin', '/sbin', '/System', '/Library', '/opt/homebrew', '/usr/local',
                '/private/etc', '/private/var/db/timezone', '/private/var/select', '/dev/fd',
                '/Applications/Xcode.app')
# Devices are exact: a terminal (pty) under /dev must never be readable (re-review P2).
DEVICE_READS = ('/dev/null', '/dev/zero', '/dev/random', '/dev/urandom', '/dev/tty', '/dev/dtracehelper')
# Package-manager state and configuration inside allowed system prefixes.
SYSTEM_DENIES = ('/opt/homebrew/var', '/opt/homebrew/etc', '/usr/local/var', '/usr/local/etc')
LINUX_READS = ('/usr', '/bin', '/sbin', '/lib', '/lib32', '/lib64', '/libx32', '/etc', '/opt')
# Credential locations relative to a home directory; denied after every allow.
CREDENTIAL_DIRS = ('.ssh', '.aws', '.codex', '.claude', '.config/gh', '.config/gcloud', '.gnupg',
                   '.docker', '.kube', '.azure', '.cursor', '.gemini', '.password-store',
                   '.local/share/keyrings', 'Library/Keychains', 'Library/Cookies',
                   'Library/Application Support/Claude', '.config/git')
CREDENTIAL_FILES = ('.claude.json', '.claude.json.backup', '.gitconfig', '.git-credentials', '.netrc',
                    '.npmrc', '.pypirc', '.yarnrc', '.cargo/credentials', '.cargo/credentials.toml',
                    '.bash_history', '.zsh_history')


def homes():
    """The real home (from the user database) and $HOME, resolved; both may hold credentials."""
    found = []
    try:
        import pwd
        found.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, AttributeError):
        pass
    found.append(os.environ.get('HOME') or '')
    result = []
    for home in found:
        if home and os.path.isabs(home):
            resolved = str(Path(home).resolve())
            if resolved not in result and resolved != '/':
                result.append(resolved)
    return result


def credential_paths():
    """(directories, files) that a read-restricted run never reads, even under an allowed prefix."""
    directories = [str(Path(home) / name) for home in homes() for name in CREDENTIAL_DIRS]
    files = [str(Path(home) / name) for home in homes() for name in CREDENTIAL_FILES]
    return directories, files


def _ancestors(paths):
    found = {'/'}
    for path in paths:
        parent = os.path.dirname(path)
        while parent and parent != '/':
            found.add(parent)
            parent = os.path.dirname(parent)
    return sorted(found)


def restricted_profile(checkout, temporary, reads, read_files=()):
    """The gate profile's write/network/mach rules plus reads denied by default (Seatbelt).

    Reads: system prefixes, the derived toolchain prefixes in `reads`, the checkout and
    scratch, plus the exact files in `read_files` and a few devices (never a pty).
    Ancestors get metadata only (path lookup); a denied path answers EPERM rather than
    ENOENT, so a command can still learn whether a path exists, never its content.
    Credential locations under every home and package-manager state are denied last,
    so no allowed prefix can reopen them. Signals and process information reach only
    this sandbox; other processes' arguments and environments (kern.procargs*) are
    unreadable; POSIX and System V shared memory are denied. Semaphores, flock and port
    binding still reach other processes, so this profile alone is not a channel barrier.
    """
    allowed = sorted({str(Path(p)) for p in SYSTEM_READS} | {str(Path(p).resolve()) for p in reads}
                     | {str(Path(checkout).resolve()), str(Path(temporary).resolve())})
    directories, files = credential_paths()
    text = profile(checkout, temporary)
    files_allowed = sorted({str(Path(p)) for p in DEVICE_READS} | {os.path.abspath(p) for p in read_files})
    text += ('(deny file-read*)\n(allow file-read* (literal "/")\n'
             + ''.join(' (subpath ' + _quote(p) + ')\n' for p in allowed)
             + ''.join(' (literal ' + _quote_entry(p) + ')\n' for p in files_allowed) + ')\n'
             '(allow file-read-metadata (literal "/etc") (literal "/var") (literal "/tmp")\n'
             + ''.join(' (literal ' + _quote(p) + ')\n' for p in _ancestors(allowed + files_allowed)) + ')\n'
             '(deny file-read*\n'
             + ''.join(' (subpath ' + _quote(p) + ')\n' for p in SYSTEM_DENIES)
             + ''.join(' (subpath ' + _quote(p) + ')\n' for p in directories)
             + ''.join(' (literal ' + _quote(p) + ')\n' for p in files) + ')\n'
             '(deny process-info*)\n(allow process-info* (target same-sandbox))\n'
             '(deny signal)\n(allow signal (target same-sandbox))\n'
             '(deny sysctl-read (sysctl-name "kern.procargs2") (sysctl-name "kern.procargs")'
             ' (sysctl-name-prefix "kern.proc"))\n'
             '(deny ipc-posix-shm*)\n(deny ipc-sysv*)\n')
    return text


def _bwrap_restricted_argv(bwrap, checkout, temporary, reads, read_files=()):
    """Linux counterpart: bind only system and derived prefixes, a private /proc and PID space.

    --unshare-all includes IPC, so System V and POSIX shared memory (/dev/shm is the
    private --dev) do not reach other calls. Observed root denials: Linux returns
    EEXIST (17) for a symlink swap and, in the gate profile, EROFS (30) for removal;
    macOS returns EPERM (1).
    """
    argv = [bwrap, '--die-with-parent', '--unshare-all', '--new-session']
    for path in LINUX_READS + tuple(sorted({str(Path(p).resolve()) for p in reads}
                                           | {os.path.abspath(p) for p in read_files})):
        argv += ['--ro-bind-try', path, path]
    directories, files = credential_paths()
    bound = [str(Path(p).resolve()) for p in reads]
    # Hide credential locations that fall inside a bound derived prefix.
    for path in directories:
        if any(path == b or path.startswith(b.rstrip('/') + '/') for b in bound) and os.path.isdir(path):
            argv += ['--tmpfs', path]
    for path in files:
        if any(path.startswith(b.rstrip('/') + '/') for b in bound) and os.path.isfile(path):
            argv += ['--ro-bind', '/dev/null', path]
    argv += ['--bind', str(checkout), str(checkout), '--bind', str(temporary), str(temporary),
             '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/run',
             '--remount-ro', '/', '--chdir', str(checkout), '--']
    return argv


def snapshot(repo):
    """Hash every control entry, including plan pointers, receipts and ledger.

    Never follow control symlinks; generation contents are walked separately.
    The CLI writes logs/receipts only after each process has returned.
    """
    root = Path(repo) / '.orcexe'
    result = {}
    if root.is_symlink():
        raise StateTampered('snapshot: .orcexe')
    for folder, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(folder) / name
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
                kind = stat.S_IFMT(info.st_mode)
                if stat.S_ISLNK(info.st_mode):
                    data = os.fsencode(os.readlink(path))
                elif stat.S_ISREG(info.st_mode):
                    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
                    with os.fdopen(fd, 'rb') as handle:
                        data = handle.read()
                elif stat.S_ISDIR(info.st_mode):
                    data = b''
                else:
                    raise StateTampered('snapshot: .orcexe/' + relative)
            except OSError:
                raise StateTampered('snapshot: .orcexe/' + relative) from None
            result[relative] = (kind, stat.S_IMODE(info.st_mode), hashlib.sha256(data).hexdigest())
    return result


def verify(repo):
    if os.path.lexists(Path(repo) / '.orcexe/state-tampered'):
        raise StateTampered('marker: .orcexe/state-tampered')
    try:
        ledger.Ledger(ledger.default_path(repo)).verify()
    except (OSError, ValueError, ledger.LedgerError):
        raise StateTampered('ledger: .orcexe/ledger.jsonl') from None


class Session:
    def __init__(self, repo):
        self.repo = Path(repo)
        self.used = []
        self.tampered = False
        self.tamper_detail = None

    @property
    def mode(self):
        return 'none' if not self.used or 'none' in self.used else self.used[0]

    def poison(self, detail=None):
        self.tampered = True
        self.tamper_detail = self.tamper_detail or _short_detail(detail) or 'isolation: .orcexe'
        # T55: the marker carries the last ledger state this command trusted, for repair.
        ledger.write_marker(self.repo / '.orcexe', ledger.trusted(ledger.default_path(self.repo)))


def guarded(function):
    """Attach per-gate isolation evidence without changing gate call signatures."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        session = Session(kwargs['repo_path'])
        token = _active.set(session)
        try:
            return function(*args, **kwargs)
        except Exception:
            if session.tampered:
                raise StateTampered(session.tamper_detail) from None
            raise
        finally:
            _active.reset(token)
    return wrapped


def annotate(result):
    """Add isolation evidence before the owning gate validates/writes its receipt."""
    session = _active.get()
    if result['schema'] == 'orcexe.gate.v1':
        result['warnings'].append('isolation:' + session.mode)
    else:
        result['isolation'] = session.mode
    if session.tampered:
        if result['schema'] == 'orcexe.gate.v1':
            entry = next(c for c in result['checks'] if c['id'] == 'project_checks')
            entry.update(status='fail', detail='state_tampered')
            result['verdict'] = 'needs_fix'
        else:
            result['checks'].append(dict(id='state_tampered', status='fail', detail='state_tampered'))
            if 'verdict' in result:
                result['verdict'] = 'failed'
            if 'passed' in result:
                result['passed'] = False


def run(argv, *, cwd, env, reads=None, read_files=(), cwd_identity=None, **kwargs):
    """Run argv in the OS sandbox with cwd as its checkout.

    reads=None is the gate's profile; a list of derived toolchain prefixes (plus
    exact files in read_files) selects the read-restricted profile (executor test
    tool only).

    cwd must be a real directory, never a link, and when cwd_identity is given it
    must still be that (st_dev, st_ino). An earlier sandboxed command must not have
    replaced it and so moved this command's write grant (CwdChanged).
    """
    try:
        info = os.lstat(cwd)
    except OSError:
        raise CwdChanged() from None
    if (not stat.S_ISDIR(info.st_mode)
            or cwd_identity is not None and (info.st_dev, info.st_ino) != tuple(cwd_identity)):
        raise CwdChanged()
    session = _active.get()
    mode = backend()
    if session is not None:
        session.used.append(mode)
        try:
            verify(session.repo)
            before = snapshot(session.repo)
        except Exception as error:
            session.poison(getattr(error, 'tamper_detail', None))
            raise StateTampered(session.tamper_detail) from None
    with tempfile.TemporaryDirectory(prefix='orcexe-step-') as raw:
        temporary = Path(raw).resolve()
        environment = dict(env)
        for key, name in (('HOME', 'home'), ('USERPROFILE', 'home'),
                          ('CFFIXED_USER_HOME', 'home'),
                          ('CLANG_MODULE_CACHE_PATH', 'clang-module-cache'),
                          ('SWIFTPM_MODULECACHE_OVERRIDE', 'clang-module-cache'),
                          ('XDG_CACHE_HOME', 'cache'), ('XDG_CONFIG_HOME', 'config'),
                          ('XDG_DATA_HOME', 'data'), ('CODEX_HOME', 'codex')):
            folder = temporary / name
            folder.mkdir(exist_ok=True)
            environment[key] = str(folder)
        environment.update(TMPDIR=str(temporary), TEMP=str(temporary), TMP=str(temporary))
        environment.pop('CLAUDE_CONFIG_DIR', None)
        checkout = Path(cwd).resolve()
        command = list(argv)
        if mode == 'seatbelt':
            text = (profile(checkout, temporary) if reads is None
                    else restricted_profile(checkout, temporary, reads, read_files))
            command = ['/usr/bin/sandbox-exec', '-p', text] + command
        elif mode == 'bwrap':
            command = (_bwrap_argv(shutil.which('bwrap'), checkout, temporary) if reads is None
                       else _bwrap_restricted_argv(shutil.which('bwrap'), checkout, temporary, reads,
                                                   read_files)) + command
        try:
            result = proc.run(command, cwd=str(checkout), env=environment, **kwargs)
            if session is not None and mode == 'bwrap' and _bwrap_setup_failed(result):
                # The command never ran sandboxed: record unavailable, never bwrap.
                session.used.append('none')
            return result
        finally:
            if session is not None:
                detail = None
                try:
                    after = snapshot(session.repo)
                    key = next((key for key in sorted(set(before) | set(after))
                                if before.get(key) != after.get(key)), None)
                    same = key is None
                    if not same:
                        detail = 'snapshot: .orcexe/' + key
                    verify(session.repo)
                except Exception as error:
                    same = False
                    detail = detail or getattr(error, 'tamper_detail', None)
                if not same:
                    session.poison(detail)
                    raise StateTampered(session.tamper_detail)


def evidence(result):
    return result.get('isolation', next((w.split(':', 1)[1] for w in result.get('warnings', [])
                                         if w.startswith('isolation:')), 'none'))


def tampered(result):
    return any(c.get('detail') == 'state_tampered' for c in result.get('checks', []))
