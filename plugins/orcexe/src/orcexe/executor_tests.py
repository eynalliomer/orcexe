"""One orcexe-owned test tool for the Claude Code executor (decision 038).

The Claude write profile keeps Bash denied: the executor process has no OS
sandbox (decision 032), and an exact ``Bash(<command>)`` grant was measured not
to stop ``<command> && echo ...`` or Claude Code's auto-allowed read-only
commands. Instead Claude Code starts this module as a stdio MCP server
(``--mcp-config`` with ``--strict-mcp-config``) and may call exactly one tool,
``run_tests`` (``--allowedTools mcp__orcexe__run_tests``):

- The command list is fixed before the executor starts. ``prepare`` reads the
  gate's test commands from the base commit (and the main worktree's
  commands.yaml override, as the gate does), the declared Python and the limits,
  and writes them to a fresh directory in orcexe's state directory, outside the
  checkout and the brief grant. The server gets that path and the config's
  SHA-256 in its argv, which exists only in the Claude process; a changed config
  is refused. As in the gate, the scripts and configuration those commands load
  (tests, conftest.py, package.json scripts) come from the executor's checkout.
- The tool takes no arguments; a call with any argument runs nothing.
- Each call copies the checkout's tracked and untracked, non-ignored files into a
  disposable directory and runs the commands there through ``isolation.run`` with
  ``child_env``, the gate's interpreter handling and its per-command and total
  limits. It runs under the read-restricted profile (security review P1): reads
  only of system and derived toolchain prefixes (narrowed to specific files and
  library directories under a home), the copy and scratch; never credential
  locations, terminals or shared memory; no other process's information, signals
  or arguments; no network; writes only inside the copy and scratch, whose roots
  cannot be removed or replaced. Without a sandbox backend nothing runs, and
  nothing ever falls back to a more open profile.
- The tool returns no command output, only one word per command: ``passed``,
  ``failed`` or ``not run`` with a reason orcexe chose before the command ran
  (decision 038, final form). A command's exit code, timeout, output or a copy it
  replaced all read as ``failed``. Code under test can therefore signal only a few
  states per command and call back to the model (an earlier command can also turn
  a later one into an interpreter or total-budget ``not run``): about two bits per
  command, MAX_CALLS calls. That bounds what a gate run's full-read tests could pass
  along (re-review 3, P1-B); review 4 verified such hand-over channels exist on
  macOS (POSIX semaphores, flock on a shared readable file, TCP port binding), so
  the bound is the output, not the profile.
- Nothing kills processes outside the call. Commands that escape the process
  group (setsid, double fork) stay in their read-restricted, network-free sandbox,
  with no output channel; a removed scratch directory leaves them nothing to
  write. orcexe never signals a process it did not start itself (re-review 3,
  P1-A: an earlier reaper's identification matched foreign processes).
- At most MAX_CALLS calls run.
- The result is advisory. The gate's own independent run decides acceptance.

If the server cannot start, Claude Code has no tool: Bash stays denied and
nothing else gains permission (measured, eval/claude_test_tool_probe.py).
"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from orcexe import gate_lite, gitutil, isolation, proc, worktree
from orcexe.adapters.base import safe_write_bytes
from orcexe.envfilter import child_env
from orcexe.redact import redact_text


SERVER = 'orcexe'
TOOL = 'run_tests'
ALLOWED_TOOL = 'mcp__' + SERVER + '__' + TOOL
SCHEMA = 'orcexe.test_tool.v1'
# An MCP config that starts no server: the fail-closed value when prepare fails.
NO_SERVERS = '{"mcpServers": {}}'
MAX_CALLS = 5
COMMAND_TIMEOUT_S = 600   # the gate's default per-command limit
TOTAL_TIMEOUT_S = 1800    # the gate's default total limit, raised by total_budget
CAPTURE_BYTES = 1024 * 1024
OUTPUT_CHARS = 4000
COPY_BYTES = 1024 * 1024 * 1024
STALE_S = 48 * 3600
_LINE_BYTES = 1024 * 1024
_CHUNK = 1024 * 1024
_PROTOCOLS = ('2024-11-05', '2025-03-26', '2025-06-18')
TOOL_SPEC = dict(
    name=TOOL,
    description=('Run the project test commands that the orcexe gate selected from the task base '
                 'commit, on a copy of the current checkout inside orcexe\'s OS sandbox (no network; '
                 'writes only to the copy; reads only the copy and the toolchain). Takes no arguments. '
                 'Returns only passed, failed or not run for each command, never its output. '
                 'Advisory only: the gate reruns the checks itself and decides acceptance. Limited to '
                 '{} calls per run.').format(MAX_CALLS),
    inputSchema=dict(type='object', properties={}, additionalProperties=False))
# Module attribute so the live probe can break the server on purpose.
python = sys.executable
_BOOT = ('import sys; sys.path.insert(0, sys.argv[1]); from orcexe import executor_tests; '
         'sys.exit(executor_tests.serve(sys.argv[2], sys.argv[3]))')
_PYTHON_PATHS = '''import json, os, site, sys
prefixes = [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
site_prefixes = [sys.prefix, sys.exec_prefix]
venv = os.path.dirname(os.path.dirname(sys.executable))
cfg = os.path.join(venv, 'pyvenv.cfg')
if os.path.isfile(cfg):
    prefixes[0] = prefixes[2] = venv
    site_prefixes = [venv]
    with open(cfg, encoding='utf-8') as handle:
        for line in handle:
            key, sep, value = line.partition('=')
            if sep and key.strip().lower() == 'include-system-site-packages':
                if value.strip().lower() == 'true':
                    site_prefixes += [sys.base_prefix, sys.base_exec_prefix]
print(json.dumps(prefixes + [p for p in sys.path if p] + site.getsitepackages(site_prefixes)))
'''


@dataclass(frozen=True)
class Prepared:
    directory: Path
    config_path: Path
    digest: str
    mcp_config: str


def state_root(state_dir=None):
    base = state_dir or os.environ.get('ORCEXE_STATE_DIR') or str(Path.home() / '.cache' / 'orcexe')
    return Path(base) / 'test-tool'


def _inside(path, root):
    path, root = Path(path).resolve(), Path(root).resolve()
    return path == root or root in path.parents


def empty_config(checkout=None, max_calls=MAX_CALLS):
    return dict(schema=SCHEMA, checkout=None if checkout is None else str(checkout), main=None,
                base_commit=None, commands=[], python=dict(declared=None, source='PATH'),
                command_timeout_s=COMMAND_TIMEOUT_S, total_timeout_s=TOTAL_TIMEOUT_S,
                max_calls=max_calls, error=None)


def gate_config(config, main, base, select):
    """Fill config with the gate's commands for base (``select`` narrows them), its limits and Python."""
    config.update(main=str(main), base_commit=base)
    if os.path.islink(os.path.join(str(main), '.orcexe', 'commands.yaml')):
        # Parsing would follow the link and a config error names a key of its target (P3-1).
        config['error'] = 'commands_invalid: commands.yaml is a link'
        return config
    try:
        try:
            commands = gate_lite.detect_commands(main, base)
        except gate_lite._ConfigError as error:
            reason = str(error)
            # Match complete diagnostics: an item named "yaml.id" also has the
            # commands.yaml. prefix, but is still an unknown entry.
            known = {'version', 'commands', 'commands.id', 'commands.argv',
                     'commands.timeout_s', 'commands.yaml', 'commands.yaml is a link',
                     'commands.yaml.python (interpreter: expected "major.minor")'}
            if reason.startswith('commands.') and reason not in known:
                raise gate_lite._ConfigError('unknown key') from None
            raise
        selected = select(gate_lite._commands(commands))
    except gate_lite._ConfigError as error:
        config['error'] = 'commands_invalid: ' + redact_text(str(error))[:100]
        return config
    except Exception:
        config['error'] = 'commands_unavailable'
        return config
    config['commands'] = [dict(id=c.id, argv=list(c.argv), timeout_s=c.timeout_s) for c in selected]
    config['total_timeout_s'] = gate_lite.total_budget(selected, TOTAL_TIMEOUT_S)
    if selected:
        try:
            declared, source = gate_lite.declared_python(main, base)
            config['python'] = dict(declared=declared, source=source)
        except Exception:
            config['error'] = 'python_declaration_unavailable'
    return config


def _config(checkout):
    """Everything a call may use, read from trusted Git metadata before the executor starts."""
    config = empty_config(checkout)
    try:
        main = Path(gitutil.main_worktree(checkout)).resolve()
        config['main'] = str(main)
        # The gate's base is the managed worktree's creation receipt; an unmanaged
        # worktree (manual `orcexe run`) uses HEAD as observed before the executor starts.
        base = next((w.base_commit for w in worktree.list_managed(main)
                     if Path(w.path).resolve() == checkout), None) or gitutil.head(checkout)
        if not base:
            raise ValueError('unborn')
    except Exception:
        config['error'] = 'base_unavailable'
        return config
    from orcexe import task_l0
    return gate_config(config, main, base, task_l0.test_commands)


def _sweep(root):
    """Remove run directories left by a crashed orcexe after STALE_S (never a link)."""
    cutoff = time.time() - STALE_S
    for entry in root.glob('run-*'):
        try:
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def prepare(workdir, run_dir, state_dir=None):
    """Write the fixed config outside every executor-writable place; return the MCP config."""
    checkout = Path(workdir).resolve()
    root = state_root(state_dir)
    # The executor may write its checkout and the brief grant: never place the config
    # there. Checked before anything is created.
    for writable in (checkout, Path(run_dir) / 'brief'):
        if _inside(root, writable):
            raise ValueError('test_tool_state_inside_executor_writable_path')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sweep(root)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=str(root))).resolve()
    try:
        data = json.dumps(_config(checkout), sort_keys=True).encode('utf-8')
        path = directory / 'config.json'
        safe_write_bytes(path, data, mode=0o600)
        digest = hashlib.sha256(data).hexdigest()
        source = str(Path(__file__).resolve().parents[1])
        server = dict(type='stdio', command=python,
                      args=['-I', '-c', _BOOT, source, str(path), digest])
        return Prepared(directory, path, digest, json.dumps(dict(mcpServers={SERVER: server})))
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def discard(prepared):
    if prepared is not None:
        shutil.rmtree(prepared.directory, ignore_errors=True)


def load_config(config_path, digest):
    """The verified config, or None when the file is missing or no longer matches."""
    try:
        fd = os.open(config_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'rb') as handle:
            data = handle.read(CAPTURE_BYTES + 1)
        if hashlib.sha256(data).hexdigest() != digest:
            return None
        config = json.loads(data.decode('utf-8'))
        return config if isinstance(config, dict) and config.get('schema') == SCHEMA else None
    except (OSError, ValueError, UnicodeError):
        return None


# -- the disposable copy ------------------------------------------------------------------------

def _make_parent(root, name):
    """Create the parent directories of root/name one by one, refusing any link."""
    current = root
    for part in Path(name).parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            os.mkdir(current, 0o700)
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('unsafe_copy_parent')
    return root / name


def _copy_file(source, destination, info, budget):
    """Stream one regular file; never block on a FIFO, never follow a link, never grow."""
    fd = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            return 0
        out = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0),
                      0o755 if info.st_mode & 0o111 else 0o644)
        written = 0
        with os.fdopen(out, 'wb') as target:
            while True:
                chunk = handle.read(min(_CHUNK, info.st_size + 1 - written))
                if not chunk:
                    break
                written += len(chunk)
                if written > info.st_size or written > budget:
                    raise ValueError('checkout_changed_during_copy' if written > info.st_size
                                     else 'checkout_too_large')
                target.write(chunk)
        return written


def _copy(checkout, main, target, deadline):
    """Tracked and untracked, non-ignored files of the checkout: (copy, notes).

    Never .git, never a path through a link, never a hard-linked file; links whose
    target leaves the copy are skipped, as the gate refuses them in its own copies.
    """
    if not gate_lite._registered_gitfile(main, checkout, deadline):
        raise ValueError('worktree_git_metadata_changed')
    _, listing = gate_lite._git_bytes(checkout, 'ls-files', '-z', '-c', '-o', '--exclude-standard',
                                      deadline=deadline)
    target.mkdir(mode=0o700)
    total, links, skipped = 0, [], dict(links=0, hardlinks=0, special=0)
    for raw in sorted(set(listing.split(b'\0')) - {b''}):
        name = os.fsdecode(raw)
        if not gate_lite._path(name) or any(p.casefold() == '.git' for p in Path(name).parts):
            continue
        parent = str(Path(name).parent)
        if parent != '.' and not gate_lite._inside_copy(checkout, parent):
            skipped['links'] += 1
            continue  # a parent directory is a link out of the checkout
        source = checkout / name
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue  # a tracked file the executor deleted
        if stat.S_ISLNK(info.st_mode):
            links.append((name, os.readlink(source)))
            continue
        if not stat.S_ISREG(info.st_mode):
            skipped['special'] += 1
            continue
        if info.st_nlink > 1:
            # The same inode may live outside the checkout.
            skipped['hardlinks'] += 1
            continue
        total += _copy_file(source, _make_parent(target, name), info, COPY_BYTES - total)
        if time.monotonic() >= deadline:
            raise ValueError('total_timeout')
    blocked = {target / 'node_modules'}
    for name, destination in links:
        path = _make_parent(target, name)
        os.symlink(destination, path)
        if not gate_lite._inside_copy(target, name, blocked):
            os.unlink(path)
            skipped['links'] += 1
    dependencies = main / 'node_modules'
    if dependencies.is_dir() and not os.path.lexists(target / 'node_modules'):
        # The gate links the user's dependencies the same way; the sandbox denies writes there.
        (target / 'node_modules').symlink_to(dependencies, target_is_directory=True)
    notes = ['skipped {} {}'.format(count, label) for label, count in (
        ('link(s) leaving the checkout', skipped['links']), ('hard-linked file(s)', skipped['hardlinks']),
        ('special file(s)', skipped['special'])) if count]
    return target, notes


# -- read-restricted toolchain ------------------------------------------------------------------

def _prefix(executable):
    real = Path(os.path.realpath(executable))
    return real.parent.parent if real.parent.name == 'bin' else real.parent


def _home_of(path):
    path = str(path)
    return next((home for home in isolation.homes() if path == home or path.startswith(home.rstrip('/') + '/')),
                None)


def _allowed_read(path):
    """A derived read must not be the root, a home directory or above one, or a credential path."""
    path = str(Path(path).resolve())
    if path == '/':
        return False
    for home in isolation.homes():
        if home == path or home.startswith(path.rstrip('/') + '/'):
            return False
    directories, files = isolation.credential_paths()
    return not any(_inside(path, d) for d in directories) and path not in files


def _project_root(path):
    """Why a derived read is a project checkout (.git or .env inside), or None (review 4, P3-d)."""
    for name in ('.git', '.env'):
        if os.path.lexists(Path(path) / name):
            return 'project root with ' + name + ': ' + str(path)
    return None


def _home_entry_problem(path):
    """Why a derived directory under a home is too broad to read, or None (re-review P2).

    Under a home only library directories deep enough to be specific are allowed:
    never a bare home subdirectory (~/.local) and never a project root (.git or .env).
    """
    resolved = Path(path).resolve()
    home = _home_of(resolved)
    if home is None:
        return _project_root(resolved) if _allowed_read(resolved) else 'not an allowed read: ' + str(resolved)
    if not _allowed_read(resolved):
        return 'credential or home location: ' + str(resolved)
    if len(resolved.relative_to(home).parts) < 2:
        return 'bare home subdirectory: ' + str(resolved)
    return _project_root(resolved)


def _python_paths(executable, env, deadline):
    """sys.prefix/base/exec prefixes and sys.path of an interpreter, observed in the gate sandbox.

    Runs no project code: a fixed -c program in an empty scratch directory.
    """
    lines = []
    with tempfile.TemporaryDirectory(prefix='orcexe-python-') as raw:
        result = isolation.run([executable, '-I', '-S', '-c', _PYTHON_PATHS], cwd=raw, env=env, on_line=lines.append,
                               stall_s=None, timeout_s=max(.001, min(30, deadline - time.monotonic())))
    if result.status != 'exited' or result.returncode != 0 or len(lines) != 1:
        return None
    try:
        paths = json.loads(lines[0])
    except ValueError:
        return None
    return [p for p in paths if isinstance(p, str) and os.path.isabs(p)]


def _links(path, depth=40):
    """Every symlink met while resolving path, in order (each component, chains included).

    A venv's bin/python3 -> python3.12 -> /opt/.../python3.12, or a uv directory link,
    needs each link readable for exec to resolve it under the read-restricted profile.
    """
    found, pending = [], os.path.abspath(path)
    for _ in range(depth):
        current, parts = '/', Path(pending).parts[1:]
        for index, part in enumerate(parts):
            candidate = os.path.join(current, part)
            if os.path.islink(candidate):
                found.append(candidate)
                target = os.readlink(candidate)
                base = target if os.path.isabs(target) else os.path.join(current, target)
                pending = os.path.normpath(os.path.join(base, *parts[index + 1:]))
                break
            current = candidate
        else:
            return found
    return found


def _checkout_problem(path, checkouts):
    """Check lexical names as well as targets: resolving alone hides links out of a checkout."""
    paths = [os.path.abspath(path), *_links(path), os.path.realpath(path)]
    for checkout in checkouts:
        roots = {Path(os.path.abspath(checkout)), Path(os.path.realpath(checkout))}
        for candidate in paths:
            candidate = Path(os.path.abspath(candidate))
            if any(candidate == root or root in candidate.parents for root in roots):
                return 'inside a checkout'
    return None


def _search_path(value, main):
    """PATH for lookups and commands: absolute entries outside the repository only.

    An empty or relative entry resolves in orcexe's own cwd (often the repository), and
    an entry inside the repository (direnv's PATH_add) names repository files; either
    would let a repository file be probed as an interpreter outside the read-restricted
    profile (review 5, P1-1).
    """
    repository = os.path.realpath(str(main))
    entries = [p for p in (value or '').split(os.pathsep)
               if p and os.path.isabs(p) and not _inside(os.path.realpath(p), repository)]
    return os.pathsep.join(entries) if entries else os.defpath


def _in_copy(program):
    """A relative path with a separator names a file inside the command's cwd (the copy)."""
    separators = [os.sep] + ([os.altsep] if os.altsep else [])
    return not os.path.isabs(program) and any(sep in program for sep in separators)


def _foreign(path):
    """True when the program, the link naming it or its folder belongs to neither us nor root."""
    if not hasattr(os, 'getuid'):
        return False   # no POSIX owners (Windows): the sandbox is unavailable there anyway
    mine = (0, os.getuid())
    try:
        owners = [os.lstat(path).st_uid, os.stat(path).st_uid,
                  os.stat(os.path.dirname(os.path.abspath(path))).st_uid]
    except OSError:
        return True
    return any(owner not in mine for owner in owners)


# getconf DARWIN_USER_TEMP_DIR always lies under it: /var/folders/<xx>/<hash>/T.
_DARWIN_TEMP_ROOT = '/private/var/folders/'
_DARWIN_TEMP_DIR = None


def _darwin_temp_dir():
    """The OS-reported xcrun cache folder, or ''; cache even failures per process."""
    global _DARWIN_TEMP_DIR
    if sys.platform != 'darwin':
        return ''
    if _DARWIN_TEMP_DIR is None:
        _DARWIN_TEMP_DIR = ''
        lines = []
        try:
            result = proc.run(['/usr/bin/getconf', 'DARWIN_USER_TEMP_DIR'], cwd='/', env={},
                              timeout_s=2, stall_s=None, on_line=lines.append,
                              max_line_bytes=4096)
        except OSError:
            return ''
        if (result.status == 'exited' and result.returncode == 0
                and not result.truncated_lines and not result.pipes_held and len(lines) == 1):
            folder = lines[0].strip()
            if os.path.isabs(folder) and '\0' not in folder:
                _DARWIN_TEMP_DIR = folder
    return _DARWIN_TEMP_DIR


def _xcrun_cache(folder=None):
    """macOS: the per-user xcrun cache file, or None.

    /usr/bin/git, clang and make are xcrun shims. Without this one file readable each call
    starts xcodebuild to find its tool (about 1.5 s instead of 0.07 s per git call), which
    timed out orcexe's own suite in the read-restricted sandbox. It lists developer tool
    paths only; it is read, never written, and only when it is our own regular file.
    """
    if not hasattr(os, 'getuid'):
        return None
    folder = _darwin_temp_dir() if folder is None else folder
    if not folder or not os.path.isabs(folder):
        return None
    real = os.path.realpath(folder)
    if not real.startswith(_DARWIN_TEMP_ROOT):
        return None   # a TMPDIR moved elsewhere (a project's .tmp) is not where xcrun looks
    path = os.path.join(real, 'xcrun_db')
    try:
        info = os.lstat(path)
    except OSError:
        return None
    # The grant is by path: a hard link there would expose its other name's content
    # (review 6, P3), so only a singly linked regular file of ours.
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or _foreign(path)):
        return None
    # This path grant still relies on no outside writer swapping the parent folder
    # between this check and construction of the sandbox profile.
    return path


def _real_directory(path):
    """A directory that is not a link and whose parent chain does not move it."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode)
            and os.path.realpath(path) == os.path.join(os.path.realpath(os.path.dirname(path)),
                                                      os.path.basename(path)))


def _toolchain(commands, env, interpreter, deadline, main=None, checkouts=None):
    """(read directories, exact read files, {command id: reason it cannot run read-restricted}).

    Outside a home, a binary's prefix is read. Under a home only the binary itself (and
    the link that names it), a venv's pyvenv.cfg, and specific library directories
    (Python's sys.path, node's lib/node_modules) are read; see _home_entry_problem.
    On macOS the xcrun cache file is read too (_xcrun_cache).
    """
    search = env.get('PATH', os.defpath)
    reads, files, refused = set(), set(), {}
    checkouts = ([main] if main is not None else []) if checkouts is None else checkouts

    def binary(found, wanted):
        real = os.path.realpath(found)
        if _checkout_problem(found, checkouts):
            return 'binary inside a checkout'
        if _foreign(found):
            # A binary (or its link or folder) another user could have planted: probing
            # runs it under the gate profile (review 5, P2-1).
            return 'binary owned by another user'
        if _home_of(real) is None:
            prefix = str(_prefix(found))
            if not _allowed_read(prefix):
                return 'toolchain prefix is a home directory or above it: ' + prefix
            problem = _project_root(prefix)
            if problem:
                return 'toolchain prefix ' + problem
            wanted.add(prefix)
        else:
            files.add(real)
        # The links that name the binary (a venv's chain, a uv directory link); reading a
        # link reveals only its target, and credential paths stay denied after every allow.
        files.update(_links(found))
        return None

    for command in commands:
        argv = gate_lite.python_argv(command['argv'], interpreter)
        if _in_copy(argv[0]):
            # A program inside the copy (./gradlew, node_modules/.bin/jest): the copy is
            # already readable. Never resolved against orcexe's own cwd, never probed.
            continue
        found = shutil.which(argv[0], path=search)
        if not found:
            continue  # reported as binary_missing, as the gate does
        wanted = set()
        problem = binary(found, wanted)
        name = Path(argv[0]).name
        if problem is None and name.startswith('python'):
            paths = _python_paths(found, env, deadline)
            if paths is None:
                problem = 'interpreter paths could not be observed'
            elif any(_checkout_problem(path, checkouts) for path in paths):
                problem = 'interpreter path inside a checkout'
            else:
                for prefix in paths[:4]:
                    if _home_of(prefix) is None:
                        if _allowed_read(prefix) and _project_root(prefix) is None:
                            wanted.add(prefix)
                    elif os.path.isfile(os.path.join(prefix, 'pyvenv.cfg')):
                        files.add(os.path.join(prefix, 'pyvenv.cfg'))
                for entry in paths[4:]:
                    if not os.path.exists(entry):
                        continue
                    problem = _home_entry_problem(entry)
                    if problem:
                        problem = 'interpreter path ' + problem
                        break
                    wanted.add(entry)
        if problem is None and name in ('npm', 'npx', 'yarn', 'pnpm', 'bun', 'node'):
            node = shutil.which('node', path=search)
            if node:
                problem = binary(node, wanted)
                library = _prefix(node) / 'lib' / 'node_modules'
                if problem is None and _home_of(os.path.realpath(node)) is not None and library.is_dir():
                    problem = _home_entry_problem(library)
                    if problem is None:
                        wanted.add(str(library))
        if problem:
            refused[command['id']] = problem
            continue
        reads.update(wanted)
    modules = os.path.join(str(main), 'node_modules') if main is not None else None
    if modules and _real_directory(modules):
        # Exactly the dependency tree the copy links to; never a link's target (P2-3).
        if _home_entry_problem(modules) is None:
            reads.add(os.path.realpath(modules))
    folder = env.get('TMPDIR', '')
    darwin_folder = _darwin_temp_dir()
    if folder and os.path.isabs(folder) and darwin_folder:
        real = os.path.realpath(folder)
        if real == os.path.realpath(darwin_folder):
            cache = _xcrun_cache(real)
            if cache:
                files.add(cache)
    return sorted(reads), sorted(files), refused


# -- one call -----------------------------------------------------------------------------------

def _run_command(command, copy, env, interpreter, config, deadline, cancel, sandbox):
    """'passed', 'failed', or 'not run (<orcexe reason>)' for one command; never its output.

    Every 'not run' reason is decided by orcexe before the command starts. Anything
    the command itself controls (exit code, timeout, output size) reads as 'failed'.
    """
    argv = command['argv']
    unavailable = gate_lite.python_unavailable(argv, interpreter)
    if unavailable:
        return 'not run (' + unavailable + ')'
    argv = gate_lite.python_argv(argv, interpreter)
    if _in_copy(argv[0]):
        if not os.path.isfile(os.path.join(str(copy), argv[0])):
            return 'not run (binary_missing)'
    elif not shutil.which(argv[0], path=env.get('PATH', os.defpath)):
        return 'not run (binary_missing)'
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 'not run (total_timeout)'
    if Path(argv[0]).name.startswith('python'):
        # The interpreter must start under the restricted profile; never retry it more openly.
        check = isolation.run([argv[0], '-c', 'pass'], cwd=str(copy), env=env, **sandbox,
                              timeout_s=min(30, remaining), stall_s=None, cancel_event=cancel, kill_grace_s=0.1)
        if check.status != 'exited' or check.returncode != 0:
            return 'not run (the interpreter cannot start in the read-restricted sandbox)'
    limit = min(gate_lite.command_limit(gate_lite.Command(command['id'], argv, None, command['timeout_s']),
                                        config['command_timeout_s']), deadline - time.monotonic())
    # No on_line callback: the output is read and discarded, never kept or returned.
    result = isolation.run(argv, cwd=str(copy), env=env, **sandbox, timeout_s=max(.001, limit),
                           stall_s=None, cancel_event=cancel, kill_grace_s=0.1, max_line_bytes=CAPTURE_BYTES)
    return ('passed' if result.status == 'exited' and result.returncode == 0
            and not result.pipes_held and result.truncated_lines == 0 else 'failed')


def _remove(path):
    """Best-effort removal of a call's scratch; never raises.

    The commands may have left a mode-0 directory, an ACL or a user flag in the copy;
    reset those first (never following links), then remove what can be removed.
    """
    steps = [['/bin/chmod', '-R', 'u+rwx', str(path)]]
    if sys.platform == 'darwin':
        steps += [['/usr/bin/chflags', '-R', 'nouchg', str(path)], ['/bin/chmod', '-R', '-N', str(path)]]
    for argv in steps:
        try:
            subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=60, check=False, env=child_env()[0])
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def check(config, directory, copier=None, cancel=None):
    """(error, backend, notes, {command id: result}); never runs anything without an OS sandbox backend.

    copier(scratch, deadline) returns (copy directory, notes); the default copies the
    executor's checkout. ``orcexe intake --verify`` passes the gate's raw-blob base
    checkout instead. error is None when every command got a result.
    """
    if config.get('error'):
        return config['error'], None, [], {}
    backend = isolation.backend()
    if backend == 'none':
        return ('no OS sandbox backend (' + isolation.unavailable_reason()
                + '); orcexe never runs project code outside its sandbox'), None, [], {}
    commands = config['commands']
    if not commands:
        return 'the base commit defines no test command the gate would run', None, [], {}
    main = Path(config['main'])
    if copier is None:
        checkout = Path(config['checkout'])

        def copier(scratch, deadline):
            return _copy(checkout, main, scratch / 'checkout', deadline)
    deadline = time.monotonic() + config['total_timeout_s']
    results, notes = {}, []
    scratch = Path(tempfile.mkdtemp(prefix='copy-', dir=str(directory))).resolve()
    try:
        try:
            copy, notes = copier(scratch, deadline)
        except Exception as error:
            reason = str(error) if isinstance(error, ValueError) else 'checkout_copy_failed'
            return redact_text(reason)[:100], backend, [], {}
        identity = isolation.identity(copy)
        env = child_env()[0]
        env['PATH'] = _search_path(env.get('PATH'), main)
        python_config = config['python']
        interpreter = None
        try:
            checkouts = gitutil.worktrees(main)
        except gitutil.GitError:
            checkouts = None
        refused = {c['id']: 'checkouts could not be listed' for c in commands
                   if checkouts is None and Path(c['argv'][0]).name.startswith('python')}
        if python_config['declared'] and checkouts is not None:
            # Probe in an empty directory, never in the executor-controlled copy.
            with tempfile.TemporaryDirectory(prefix='orcexe-python-') as empty:
                interpreter = gate_lite.resolve_python(python_config['declared'], python_config['source'],
                                                       Path(empty).resolve(), env, config['command_timeout_s'],
                                                       deadline, probe_path=False, checkouts=checkouts)
        reads, files, toolchain_refused = _toolchain(
            [c for c in commands if c['id'] not in refused], env, interpreter, deadline, main,
            checkouts=checkouts)
        refused.update(toolchain_refused)
        sandbox = dict(reads=reads, read_files=files, cwd_identity=identity)
        true = '/usr/bin/true' if os.path.exists('/usr/bin/true') else '/bin/true'
        probe = isolation.run([true], cwd=str(copy), env=env, **sandbox, timeout_s=30, stall_s=None)
        if probe.status != 'exited' or probe.returncode != 0:
            return 'the read-restricted sandbox cannot start here', backend, notes, {}
        for command in commands:
            if cancel is not None and cancel.is_set():
                status = 'not run (cancelled)'
            elif command['id'] in refused:
                # The category only: a path in the reason comes from the interpreter's
                # own report (sys.path), which code it loads at startup could choose.
                status = 'not run (' + refused[command['id']].split(':')[0] + ')'
            else:
                try:
                    status = _run_command(command, copy, env, interpreter, config, deadline, cancel, sandbox)
                except isolation.CwdChanged:
                    status = 'failed'   # an earlier command replaced the copy
            results[command['id']] = status
    finally:
        # The commands may leave ACLs, flags or modes (or a process still writing)
        # that make removal fail; that never replaces the per-command results (review 4, P3-a).
        _remove(scratch)
    return None, backend, notes, results


def run_tests(config, directory, call, cancel=None):
    """(text, is_error, {command id: result}). Never runs anything without an OS sandbox backend."""
    lines = ['orcexe run_tests (advisory: the orcexe gate reruns these checks itself and decides acceptance;',
             'only passed/failed is shown, never command output)']
    error, backend, notes, results = check(config, directory, cancel=cancel)
    if backend is not None:
        lines.append('sandbox: {} (read-restricted); base: {}; call {} of {}'.format(
            backend, config['base_commit'][:12], call, config['max_calls']))
    lines.extend('copy: ' + note for note in notes)
    if error is not None:
        return '\n'.join(lines + ['not run: ' + error]), True, {}
    lines.extend('{}: {}'.format(key, value) for key, value in results.items())
    text = '\n'.join(lines)
    if len(text) > OUTPUT_CHARS:
        text = text[:OUTPUT_CHARS - 40] + '\n[orcexe: output cut at the limit]'
    return text, any(value != 'passed' for value in results.values()), results


# -- MCP server ---------------------------------------------------------------------------------

def _valid_id(value):
    """JSON-RPC ids this server echoes: an int (not bool) or a UTF-8-encodable string."""
    if type(value) is int:
        return True
    if type(value) is str:
        try:
            value.encode('utf-8')
            return True
        except UnicodeError:
            return False
    return False


def _no_constants(name):
    raise ValueError('non-finite number: ' + name)


class _Server:
    """Newline-delimited JSON-RPC 2.0 over stdio with one tool and one worker."""

    def __init__(self, config_path, digest, incoming, outgoing):
        self.config = load_config(config_path, digest)
        self.directory = Path(config_path).parent
        self.calls_path = self.directory / 'calls.jsonl'
        self.incoming, self.outgoing = incoming, outgoing
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.worker = None
        self.active = None
        try:
            with open(self.calls_path, encoding='utf-8') as handle:
                # Count earlier runs too, so a restarted server keeps the cap.
                self.runs = sum(1 for line in handle if '"outcome": "started"' in line)
        except OSError:
            self.runs = 0

    def send(self, message):
        try:
            data = json.dumps(message, ensure_ascii=True, allow_nan=False).encode('ascii') + b'\n'
        except (ValueError, TypeError, UnicodeError):
            data = (json.dumps(dict(jsonrpc='2.0', id=None, error=dict(code=-32603, message='internal error')))
                    .encode('ascii') + b'\n')
        with self.lock:
            self.outgoing.write(data)
            self.outgoing.flush()

    def log(self, outcome, **extra):
        try:
            with open(self.calls_path, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(dict(at=time.time(), outcome=outcome, **extra), sort_keys=True) + '\n')
        except OSError:
            pass

    def reply(self, ident, text, is_error):
        self.send(dict(jsonrpc='2.0', id=ident, result=dict(
            content=[dict(type='text', text=text)], isError=bool(is_error))))

    def call(self, ident, params):
        if not isinstance(params, dict) or params.get('name') != TOOL:
            return self.send(dict(jsonrpc='2.0', id=ident, error=dict(code=-32602, message='unknown tool')))
        arguments = params.get('arguments')
        if arguments not in (None, {}):
            self.log('refused_arguments')
            return self.reply(ident, 'refused: run_tests takes no arguments; nothing ran.', True)
        if self.config is None:
            self.log('config_changed')
            return self.reply(ident, 'not run: the orcexe test configuration is missing or changed.', True)
        if self.worker is not None and self.worker.is_alive():
            self.log('busy')
            return self.reply(ident, 'not run: a run_tests call is already running.', True)
        if self.runs >= self.config['max_calls']:
            self.log('call_limit')
            return self.reply(ident, 'not run: run_tests already ran {} times in this run (the limit).'.format(
                self.config['max_calls']), True)
        self.runs += 1
        number = self.runs
        self.log('started', call=number)
        self.cancel.clear()

        def work():
            try:
                text, failed, results = run_tests(self.config, self.directory, number, self.cancel)
            except Exception as error:
                # A fixed text: an exception type could be chosen by the commands (review 4, P3-a).
                text, failed, results = 'not run: internal error', True, {}
            self.log('finished', call=number, failed=failed, results=results)
            self.active = None
            self.reply(ident, text, failed)

        self.active = ident
        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def handle(self, message):
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
            return self.send(dict(jsonrpc='2.0', id=None, error=dict(code=-32600, message='invalid request')))
        method, ident, params = message.get('method'), message.get('id'), message.get('params')
        if 'id' not in message or not isinstance(method, str):
            if (method == 'notifications/cancelled' and isinstance(params, dict)
                    and self.active is not None and params.get('requestId') == self.active):
                self.cancel.set()
            return None
        if not _valid_id(ident):
            return self.send(dict(jsonrpc='2.0', id=None, error=dict(code=-32600, message='invalid id')))
        if method == 'initialize':
            requested = params.get('protocolVersion') if isinstance(params, dict) else None
            return self.send(dict(jsonrpc='2.0', id=ident, result=dict(
                protocolVersion=requested if requested in _PROTOCOLS else _PROTOCOLS[-1],
                capabilities=dict(tools=dict(listChanged=False)),
                serverInfo=dict(name=SERVER, version='1'))))
        if method == 'ping':
            return self.send(dict(jsonrpc='2.0', id=ident, result={}))
        if method == 'tools/list':
            return self.send(dict(jsonrpc='2.0', id=ident, result=dict(tools=[TOOL_SPEC])))
        if method == 'tools/call':
            return self.call(ident, params)
        return self.send(dict(jsonrpc='2.0', id=ident, error=dict(code=-32601, message='method not found')))

    def loop(self):
        try:
            while True:
                line = self.incoming.readline(_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > _LINE_BYTES:
                    # Drop the rest of an oversized line; never buffer it.
                    while line and not line.endswith(b'\n'):
                        line = self.incoming.readline(_LINE_BYTES)
                    self.send(dict(jsonrpc='2.0', id=None, error=dict(code=-32700, message='line too long')))
                    continue
                if not line.strip():
                    continue
                try:
                    message = json.loads(line.decode('utf-8'), parse_constant=_no_constants)
                except (ValueError, UnicodeError, RecursionError):
                    self.send(dict(jsonrpc='2.0', id=None, error=dict(code=-32700, message='parse error')))
                    continue
                self.handle(message)
        finally:
            # Claude Code closed stdin or stopped the server: stop any running tests.
            self.cancel.set()
            if self.worker is not None:
                self.worker.join(timeout=10)
        return 0


def _absolute_path_only(environ):
    """Drop empty and relative PATH entries: Claude Code starts this server in the checkout,
    so such an entry would find a binary the executor wrote (review 4, P2)."""
    entries = [p for p in environ.get('PATH', '').split(os.pathsep) if p and os.path.isabs(p)]
    environ['PATH'] = os.pathsep.join(entries) if entries else os.defpath


def serve(config_path, digest, incoming=None, outgoing=None):
    _absolute_path_only(os.environ)
    try:
        os.chdir('/')   # never resolve a relative lookup against the executor's checkout
    except OSError:
        pass
    server = _Server(config_path, digest, incoming or sys.stdin.buffer, outgoing or sys.stdout.buffer)

    def stop(*_):
        server.cancel.set()
        raise SystemExit(0)

    if threading.current_thread() is threading.main_thread():
        for name in ('SIGTERM', 'SIGHUP'):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), stop)
    return server.loop()
