"""One orcexe-owned test tool for the Claude Code executor (decision 038).

The Claude write profile keeps Bash denied: the executor process has no OS
sandbox (decision 032), and an exact ``Bash(<command>)`` grant was measured not
to stop ``<command> && echo ...`` or Claude Code's auto-allowed read-only
commands. Instead Claude Code starts this module as a stdio MCP server
(``--mcp-config`` with ``--strict-mcp-config``) and may call exactly one tool,
``run_tests`` (``--allowedTools mcp__orcexe__run_tests``):

- What runs is fixed before the executor starts. ``prepare`` reads the gate's
  test commands from the base commit (and the main worktree's commands.yaml
  override, as the gate does), the declared Python and the limits, and writes
  them to a fresh directory in orcexe's state directory, outside the checkout
  and the brief grant. The server gets that path and the config's SHA-256 in
  its argv, which exists only in the Claude process; a changed config is refused.
- The tool takes no arguments; a call with any argument runs nothing.
- Each call copies the checkout's tracked and untracked, non-ignored files into a
  disposable directory and runs the commands there through ``isolation.run``
  (Seatbelt or bwrap: no network, writes only to the copy and fresh scratch) with
  ``child_env``, the gate's interpreter handling and its per-command and total
  limits. Without a sandbox backend nothing runs.
- Output is redacted, then tailed and bounded. At most MAX_CALLS calls run.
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
_LINE_BYTES = 1024 * 1024
_PROTOCOLS = ('2024-11-05', '2025-03-26', '2025-06-18')
TOOL_SPEC = dict(
    name=TOOL,
    description=('Run the project test commands that the orcexe gate selected from the task base '
                 'commit, on a copy of the current checkout inside orcexe\'s OS sandbox (no network; '
                 'writes only to the copy). Takes no arguments. Advisory only: the gate reruns the '
                 'checks itself and decides acceptance. Limited to {} calls per run.').format(MAX_CALLS),
    inputSchema=dict(type='object', properties={}, additionalProperties=False))
# Module attribute so the live probe can break the server on purpose.
python = sys.executable
_BOOT = ('import sys; sys.path.insert(0, sys.argv[1]); from orcexe import executor_tests; '
         'sys.exit(executor_tests.serve(sys.argv[2], sys.argv[3]))')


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


def prepare(workdir, run_dir, state_dir=None):
    """Write the fixed config outside every executor-writable place; return the MCP config."""
    checkout = Path(workdir).resolve()
    root = state_root(state_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=str(root))).resolve()
    try:
        # The executor may write its checkout and the brief grant: never place the config there.
        for writable in (checkout, Path(run_dir) / 'brief'):
            if _inside(directory, writable):
                raise ValueError('test_tool_state_inside_executor_writable_path')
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


def _copy(checkout, main, target, deadline):
    """Tracked and untracked, non-ignored files of the checkout; never .git, never outside it."""
    if not gate_lite._registered_gitfile(main, checkout, deadline):
        raise ValueError('worktree_git_metadata_changed')
    _, listing = gate_lite._git_bytes(checkout, 'ls-files', '-z', '-c', '-o', '--exclude-standard',
                                      deadline=deadline)
    target.mkdir(mode=0o700)
    total = 0
    for raw in sorted(set(listing.split(b'\0')) - {b''}):
        name = os.fsdecode(raw)
        if (not gate_lite._path(name) or any(p.casefold() == '.git' for p in Path(name).parts)):
            continue
        source, destination = checkout / name, target / name
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue  # a tracked file the executor deleted
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            continue
        parent = str(Path(name).parent)
        if parent != '.' and not gate_lite._inside_copy(checkout, parent):
            continue  # a parent directory is a link out of the checkout
        destination.parent.mkdir(parents=True, exist_ok=True)
        if stat.S_ISLNK(info.st_mode):
            os.symlink(os.readlink(source), destination)
            continue
        total += info.st_size
        if total > COPY_BYTES:
            raise ValueError('checkout_too_large')
        # Never block on a file swapped for a FIFO, never read past the size seen.
        fd = os.open(source, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                continue
            data = handle.read(info.st_size + 1)
        if len(data) > info.st_size:
            raise ValueError('checkout_changed_during_copy')
        safe_write_bytes(destination, data, mode=0o755 if info.st_mode & 0o111 else 0o644)
        if time.monotonic() >= deadline:
            raise ValueError('total_timeout')
    dependencies = main / 'node_modules'
    if dependencies.is_dir() and not os.path.lexists(target / 'node_modules'):
        # The gate links the user's dependencies the same way; the sandbox denies writes there.
        (target / 'node_modules').symlink_to(dependencies, target_is_directory=True)
    return target


def _run_command(command, copy, env, interpreter, config, deadline, cancel):
    """(status line, redacted output tail) for one command, as the gate would observe it."""
    argv = command['argv']
    unavailable = gate_lite.python_unavailable(argv, interpreter)
    if unavailable:
        return 'not_seen (' + unavailable + ')', ''
    argv = gate_lite.python_argv(argv, interpreter)
    if not shutil.which(argv[0], path=env.get('PATH', os.defpath)):
        return 'not_seen (binary_missing)', ''
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 'not_run (total_timeout)', ''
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
                                        config['command_timeout_s']), remaining)
    result = isolation.run(argv, cwd=str(copy), env=env, timeout_s=limit, stall_s=None,
                           on_line=capture, on_stderr_line=capture, cancel_event=cancel,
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
    head.append('sandbox: {}; base: {}; call {} of {}'.format(
        isolation.backend(), config['base_commit'][:12], call, config['max_calls']))
    blocks, failed, results = [], False, {}
    with tempfile.TemporaryDirectory(prefix='copy-', dir=str(directory)) as raw:
        try:
            copy = _copy(checkout, main, Path(raw).resolve() / 'checkout', deadline)
        except Exception as error:
            reason = str(error) if isinstance(error, ValueError) else 'checkout_copy_failed'
            return '\n'.join(head + ['not run: ' + redact_text(reason)[:100]]), True, {}
        env = child_env()[0]
        python = config['python']
        interpreter = (gate_lite.resolve_python(python['declared'], python['source'], copy, env,
                                                config['command_timeout_s'], deadline, probe_path=False)
                       if python['declared'] else None)
        tail = max(500, min(COMMAND_TAIL_CHARS, (OUTPUT_CHARS - 1000) // len(commands)))
        for command in commands:
            if cancel is not None and cancel.is_set():
                blocks.append('== {} ==\nresult: not_run (cancelled)'.format(command['id']))
                results[command['id']] = 'not_run (cancelled)'
                failed = True
                continue
            status, output = _run_command(command, copy, env, interpreter, config, deadline, cancel)
            results[command['id']] = status
            failed = failed or status != 'exit 0'
            shown = output[-tail:]
            note = '' if len(shown) == len(output) else ' (last {} of {} characters)'.format(len(shown), len(output))
            blocks.append('== {}: {} ==\nresult: {}\n--- output, redacted{} ---\n{}'.format(
                command['id'], ' '.join(command['argv']), status, note, shown))
    text = '\n'.join(head) + '\n' + '\n'.join(blocks)
    if len(text) > OUTPUT_CHARS:
        text = text[:OUTPUT_CHARS - 40] + '\n[orcexe: output cut at the limit]'
    return text, failed, results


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
        data = json.dumps(message, ensure_ascii=False).encode('utf-8') + b'\n'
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
                    message = json.loads(line.decode('utf-8'))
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
