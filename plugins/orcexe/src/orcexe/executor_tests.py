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
  limits. Unlike the gate, which returns only pass/fail, this tool returns output
  to the model, so it uses the read-restricted profile (security review P1): reads
  only of system and derived toolchain prefixes, the copy and scratch; no home
  directory, never credential locations; no other process's information, signals
  or arguments; no network; writes only to the copy and scratch. Without a sandbox
  backend nothing runs, and nothing ever falls back to a more open profile.
- On macOS, sandboxed processes that escape the process group (setsid, double
  fork) are found by their sandbox policy (``sandbox_check``: sandboxed and allowed
  to write this call's copy) and killed at the end of the call. A watchdog in its
  own session does the same if the server dies or the call's hard deadline
  passes. On Linux, bwrap's private PID namespace ends with the sandbox.
- Output is redacted, then tailed and bounded. At most MAX_CALLS calls run.
- The result is advisory. The gate's own independent run decides acceptance.

If the server cannot start, Claude Code has no tool: Bash stays denied and
nothing else gains permission (measured, eval/claude_test_tool_probe.py).
"""

from dataclasses import dataclass
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from orcexe import gate_lite, gitutil, isolation, worktree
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
COMMAND_TAIL_CHARS = 6000
OUTPUT_CHARS = 20000
COPY_BYTES = 1024 * 1024 * 1024
STALE_S = 48 * 3600
WATCH_MARGIN_S = 60
_LINE_BYTES = 1024 * 1024
_CHUNK = 1024 * 1024
_PROTOCOLS = ('2024-11-05', '2025-03-26', '2025-06-18')
TOOL_SPEC = dict(
    name=TOOL,
    description=('Run the project test commands that the orcexe gate selected from the task base '
                 'commit, on a copy of the current checkout inside orcexe\'s OS sandbox (no network; '
                 'writes only to the copy; reads only the copy and the toolchain). Takes no arguments. '
                 'Advisory only: the gate reruns the checks itself and decides acceptance. Limited to '
                 '{} calls per run.').format(MAX_CALLS),
    inputSchema=dict(type='object', properties={}, additionalProperties=False))
# Module attribute so the live probe can break the server on purpose.
python = sys.executable
_BOOT = ('import sys; sys.path.insert(0, sys.argv[1]); from orcexe import executor_tests; '
         'sys.exit(executor_tests.serve(sys.argv[2], sys.argv[3]))')
_WATCH = ('import sys; sys.path.insert(0, sys.argv[1]); from orcexe import executor_tests; '
          'sys.exit(executor_tests.watch(sys.argv[2], float(sys.argv[3]), sys.argv[4], int(sys.argv[5])))')
_PYTHON_PATHS = ('import json, sys\n'
                 'print(json.dumps([sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]'
                 ' + [p for p in sys.path if p]))')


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


def _config(checkout):
    """Everything a call may use, read from trusted Git metadata before the executor starts."""
    config = dict(schema=SCHEMA, checkout=str(checkout), main=None, base_commit=None, commands=[],
                  python=dict(declared=None, source='PATH'), command_timeout_s=COMMAND_TIMEOUT_S,
                  total_timeout_s=TOTAL_TIMEOUT_S, max_calls=MAX_CALLS, error=None)
    try:
        main = Path(gitutil.main_worktree(checkout)).resolve()
        config['main'] = str(main)
        # The gate's base is the managed worktree's creation receipt; an unmanaged
        # worktree (manual `orcexe run`) uses HEAD as observed before the executor starts.
        base = next((w.base_commit for w in worktree.list_managed(main)
                     if Path(w.path).resolve() == checkout), None) or gitutil.head(checkout)
        if not base:
            raise ValueError('unborn')
        config['base_commit'] = base
    except Exception:
        config['error'] = 'base_unavailable'
        return config
    from orcexe import task_l0
    try:
        selected = task_l0.test_commands(gate_lite._commands(gate_lite.detect_commands(main, base)))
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


def _python_paths(executable, env, deadline):
    """sys.prefix/base/exec prefixes and sys.path of an interpreter, observed in the gate sandbox.

    Runs no project code: a fixed -c program in an empty scratch directory.
    """
    lines = []
    with tempfile.TemporaryDirectory(prefix='orcexe-python-') as raw:
        result = isolation.run([executable, '-c', _PYTHON_PATHS], cwd=raw, env=env, on_line=lines.append,
                               stall_s=None, timeout_s=max(.001, min(30, deadline - time.monotonic())))
    if result.status != 'exited' or result.returncode != 0 or len(lines) != 1:
        return None
    try:
        paths = json.loads(lines[0])
    except ValueError:
        return None
    return [p for p in paths if isinstance(p, str) and os.path.isabs(p)]


def _toolchain(commands, env, interpreter, deadline):
    """(read prefixes, {command id: reason it cannot run read-restricted})."""
    search = env.get('PATH', os.defpath)
    reads, refused = set(), {}
    node = shutil.which('node', path=search)
    for command in commands:
        argv = gate_lite.python_argv(command['argv'], interpreter)
        found = shutil.which(argv[0], path=search)
        if not found:
            continue  # reported as binary_missing, as the gate does
        wanted = [str(_prefix(found))]
        name = Path(argv[0]).name
        if name.startswith('python'):
            paths = _python_paths(found, env, deadline)
            if paths is None:
                refused[command['id']] = 'interpreter paths could not be observed'
                continue
            wanted += paths
        if name in ('npm', 'npx', 'yarn', 'pnpm', 'bun', 'node') and node:
            wanted.append(str(_prefix(node)))
        toolchain = wanted[0]
        if not _allowed_read(toolchain):
            refused[command['id']] = 'toolchain prefix is a home directory or above it: ' + toolchain
            continue
        reads.update(p for p in wanted if _allowed_read(p))
    return sorted(reads), refused


# -- leftover sandboxed processes (macOS) -------------------------------------------------------

def _libsystem():
    if sys.platform != 'darwin':
        return None
    try:
        library = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
        library.sandbox_check.restype = ctypes.c_int
        library.proc_listallpids.restype = ctypes.c_int
        return library
    except (OSError, AttributeError):
        return None


def _all_pids(library):
    count = library.proc_listallpids(None, 0)
    if count <= 0:
        return []
    buffer = (ctypes.c_int * (count + 256))()
    count = library.proc_listallpids(buffer, ctypes.sizeof(buffer))
    return list(buffer[:max(0, count)])


def _sandbox_allows(library, pid, operation, path):
    """sandbox_check(pid, op, SANDBOX_FILTER_PATH | NO_REPORT, path) == 0 (allowed).

    sandbox_check is variadic; on Apple arm64 a variadic argument is read from the
    stack, so five padding words fill the remaining argument registers first.
    """
    flags = ctypes.c_int(1 | 0x40000000)
    arguments = [ctypes.c_int(pid), ctypes.c_char_p(operation), flags]
    if platform.machine() == 'arm64':
        arguments += [ctypes.c_long(0)] * 5
    return library.sandbox_check(*arguments, ctypes.c_char_p(os.fsencode(path))) == 0


def ours(library, pid, copy):
    """A process in this call's sandbox: sandboxed, allowed to write the random copy
    directory and denied writing its parent. Other sandboxes that allow broad write
    areas (a home or temp tree) allow both, and other orcexe sandboxes allow neither."""
    return (library.sandbox_check(ctypes.c_int(pid), None, ctypes.c_int(0)) == 1
            and _sandbox_allows(library, pid, b'file-write-data', copy)
            and not _sandbox_allows(library, pid, b'file-write-data', os.path.dirname(copy)))


def find(copy):
    """Process ids in this call's sandbox (macOS; empty elsewhere)."""
    library = _libsystem()
    if library is None or not os.path.isdir(copy) or not os.path.isdir(os.path.dirname(copy)):
        return []
    return [pid for pid in _all_pids(library) if pid not in (0, 1, os.getpid()) and ours(library, pid, copy)]


def reap(copy, rounds=20):
    """SIGKILL every process sandboxed for this copy, until none is left; return how many."""
    killed = set()
    for _ in range(rounds):
        found = find(copy)
        if not found:
            break
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
                killed.add(pid)
            except OSError:
                pass
        time.sleep(0.05)
    return len(killed)


def _start_watchdog(copy, deadline_epoch, done):
    """A reaper in its own session; it outlives the server and Claude's process group."""
    if _libsystem() is None:
        return None
    try:
        return subprocess.Popen(
            [python, '-I', '-c', _WATCH, str(Path(__file__).resolve().parents[1]), str(copy),
             repr(deadline_epoch), str(done), str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True, env=child_env()[0], cwd='/')
    except OSError:
        return None


def watch(copy, deadline_epoch, done, server_pid):
    """Reap when the call ends, the hard deadline passes, or the server is gone."""
    while True:
        if os.path.exists(done) or not os.path.isdir(copy):
            reap(copy)
            return 0
        server_gone = os.getppid() != server_pid
        if server_gone or time.time() > deadline_epoch:
            reap(copy)
            if server_gone:
                # Nobody will clean the copy up: remove it, then stop.
                parent = Path(copy).parent
                if parent.name.startswith('copy-'):
                    shutil.rmtree(parent, ignore_errors=True)
                return 0
        time.sleep(0.5)


# -- one call -----------------------------------------------------------------------------------

def _run_command(command, copy, env, interpreter, config, deadline, cancel, reads):
    """(status line, redacted output) for one command, as the gate would observe it."""
    argv = command['argv']
    unavailable = gate_lite.python_unavailable(argv, interpreter)
    if unavailable:
        return 'not_seen (' + unavailable + ')', ''
    argv = gate_lite.python_argv(argv, interpreter)
    if not shutil.which(argv[0], path=env.get('PATH', os.defpath)):
        return 'not_seen (binary_missing)', ''
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 'not run (total_timeout)', ''
    if Path(argv[0]).name.startswith('python'):
        # The interpreter must start under the restricted profile; never retry it more openly.
        check = isolation.run([argv[0], '-c', 'pass'], cwd=str(copy), env=env, reads=reads,
                              timeout_s=min(30, remaining), stall_s=None, cancel_event=cancel, kill_grace_s=0.1)
        if check.status != 'exited' or check.returncode != 0:
            return 'not run (the interpreter cannot start in the read-restricted sandbox: {})'.format(
                'exit ' + str(check.returncode) if check.status == 'exited' else check.status), ''
    lines, size, overflow = [], 0, False

    def capture(line):
        nonlocal size, overflow
        if overflow:
            return
        size += len(line.encode('utf-8')) + 1
        if size > CAPTURE_BYTES:
            overflow = True
            lines.clear()
        else:
            lines.append(line + '\n')

    limit = min(gate_lite.command_limit(gate_lite.Command(command['id'], argv, None, command['timeout_s']),
                                        config['command_timeout_s']), deadline - time.monotonic())
    result = isolation.run(argv, cwd=str(copy), env=env, reads=reads, timeout_s=max(.001, limit),
                           stall_s=None, on_line=capture, on_stderr_line=capture, cancel_event=cancel,
                           kill_grace_s=0.1, max_line_bytes=CAPTURE_BYTES)
    if overflow or result.truncated_lines:
        return 'not_seen (output over 1 MiB; not shown)', ''
    if result.status == 'exited':
        status = 'exit ' + str(result.returncode) + (' (pipes held)' if result.pipes_held else '')
    elif result.status == 'timeout':
        status = 'timeout ({:g}s)'.format(round(limit, 3))
    else:
        status = result.status
    return status, redact_text(''.join(lines))


def run_tests(config, directory, call, cancel=None):
    """(text, is_error, {command id: status}). Never runs anything without an OS sandbox backend."""
    head = ['orcexe run_tests (advisory: the orcexe gate reruns these checks itself and decides acceptance)']
    if config.get('error'):
        return '\n'.join(head + ['not run: ' + config['error']]), True, {}
    if isolation.backend() == 'none':
        return '\n'.join(head + ['not run: no OS sandbox backend (' + isolation.unavailable_reason()
                                 + '); orcexe never runs project code outside its sandbox']), True, {}
    commands = config['commands']
    if not commands:
        return '\n'.join(head + ['not run: the base commit defines no test command the gate would run']), True, {}
    checkout, main = Path(config['checkout']), Path(config['main'])
    deadline = time.monotonic() + config['total_timeout_s']
    head.append('sandbox: {} (read-restricted); base: {}; call {} of {}'.format(
        isolation.backend(), config['base_commit'][:12], call, config['max_calls']))
    blocks, failed, results = [], False, {}
    with tempfile.TemporaryDirectory(prefix='copy-', dir=str(directory)) as raw:
        try:
            copy, notes = _copy(checkout, main, Path(raw).resolve() / 'checkout', deadline)
        except Exception as error:
            reason = str(error) if isinstance(error, ValueError) else 'checkout_copy_failed'
            return '\n'.join(head + ['not run: ' + redact_text(reason)[:100]]), True, {}
        head.extend('copy: ' + note for note in notes)
        env = child_env()[0]
        python_config = config['python']
        interpreter = (gate_lite.resolve_python(python_config['declared'], python_config['source'], copy, env,
                                                config['command_timeout_s'], deadline, probe_path=False)
                       if python_config['declared'] else None)
        reads, refused = _toolchain(commands, env, interpreter, deadline)
        true = '/usr/bin/true' if os.path.exists('/usr/bin/true') else '/bin/true'
        check = isolation.run([true], cwd=str(copy), env=env, reads=reads, timeout_s=30, stall_s=None)
        if check.status != 'exited' or check.returncode != 0:
            return '\n'.join(head + ['not run: the read-restricted sandbox cannot start here ({})'.format(
                'exit ' + str(check.returncode) if check.status == 'exited' else check.status)]), True, {}
        done = Path(raw) / 'done'
        watchdog = _start_watchdog(copy, time.time() + config['total_timeout_s'] + WATCH_MARGIN_S, done)
        killed = 0
        try:
            tail = max(500, min(COMMAND_TAIL_CHARS, (OUTPUT_CHARS - 1000) // len(commands)))
            for command in commands:
                if cancel is not None and cancel.is_set():
                    status, output = 'not run (cancelled)', ''
                elif command['id'] in refused:
                    status, output = 'not run (' + refused[command['id']] + ')', ''
                else:
                    status, output = _run_command(command, copy, env, interpreter, config, deadline,
                                                  cancel, reads)
                results[command['id']] = status
                failed = failed or status != 'exit 0'
                shown = output[-tail:]
                note = '' if len(shown) == len(output) else ' (last {} of {} characters)'.format(
                    len(shown), len(output))
                blocks.append('== {}: {} ==\nresult: {}\n--- output, redacted{} ---\n{}'.format(
                    command['id'], ' '.join(command['argv']), status, note, shown))
        finally:
            killed = reap(copy)
            try:
                done.write_text('done')
            except OSError:
                pass
            if watchdog is not None:
                try:
                    watchdog.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    watchdog.kill()
                    watchdog.wait()
        if killed:
            head.append('stopped {} sandboxed process(es) left running after the commands'.format(killed))
    text = '\n'.join(head) + '\n' + '\n'.join(blocks)
    if len(text) > OUTPUT_CHARS:
        text = text[:OUTPUT_CHARS - 40] + '\n[orcexe: output cut at the limit]'
    return text, failed, results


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
                text, failed, results = 'not run: internal error ({})'.format(type(error).__name__), True, {}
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


def serve(config_path, digest, incoming=None, outgoing=None):
    server = _Server(config_path, digest, incoming or sys.stdin.buffer, outgoing or sys.stdout.buffer)

    def stop(*_):
        server.cancel.set()
        raise SystemExit(0)

    if threading.current_thread() is threading.main_thread():
        for name in ('SIGTERM', 'SIGHUP'):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), stop)
    return server.loop()
