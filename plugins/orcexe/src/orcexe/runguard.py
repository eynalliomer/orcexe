"""CLI-state observation around every external model run (P2-2, T55).

The CLI never writes the ledger or any run directory while an executor, L1
evaluator or (later) auditor runs. ``Guard.run`` therefore observes, before and
after each external call, the ledger bytes (size + sha256), the head ref and a
fingerprint of the whole ``.orcexe/runs`` tree (every dispatch), and the bytes of
``do.lock`` and ``do.reclaim`` (including their absence). Any control-file, ledger or ref
change, and any run-directory change other than the adapter's fixed artifacts in
that call's own output directory, is foreign: the guard writes the ``state-tampered``
marker carrying the last trusted ledger state and raises ``isolation.StateTampered``.
An optional named ``Sibling`` permits only its anchored ledger appends and run-tree
writes; control files and the call's own artifact restrictions remain guarded.
With ``with_main`` it also compares the main-repository snapshot the executor window
uses (config, plan, decisions, refs, status): a change is ``main_repository_changed``.
Flags are sticky, so a caller whose code swallows exceptions (L1 evaluation) still
sees them through ``check``. Decisions never re-read an adapter artifact from disk:
the L1 verdict comes from ``adapter.final_text`` captured when the run ended.
"""

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
import stat

from orcexe import isolation, ledger


# Fixed adapter artifacts relative to the call's own run_dir (base, Codex, Claude, Cursor).
ADAPTER_OUTPUTS = frozenset(('.attempt', 'brief.md', 'brief', 'brief/brief.md', 'final.md',
                             'events.jsonl', 'stderr.txt', 'result.json'))


@dataclass(frozen=True)
class Sibling:
    """The single task whose concurrent CLI writes a guard may tolerate."""

    task_id: str
    plan_id: str
    run_dir: Path
    branch_ref: str


def _ledger_state(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    except FileNotFoundError:
        return None
    digest, size = hashlib.sha256(), 0
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError('nonregular_control_state')
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def fingerprint(root):
    """``{relative: (kind, mode, sha256)}`` without following links; directory mtimes are ignored."""
    root = Path(root)
    result = {}
    if not os.path.lexists(root):
        return result
    if root.is_symlink() or not root.is_dir():
        return {'.': ('other', 0, '')}
    for folder, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(folder) / name
            info = path.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                entry = ('dir', mode, '')
            elif stat.S_ISLNK(info.st_mode):
                entry = ('link', mode, hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest())
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
                with os.fdopen(fd, 'rb') as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b''):
                        digest.update(chunk)
                entry = ('file', mode, digest.hexdigest())
            else:
                entry = ('other', mode, '')
            result[path.relative_to(root).as_posix()] = entry
    return result


MARKER = '.orcexe/' + ledger.MARKER


def check_marker(main):
    """An earlier terminal tamper is reported before any ledger verdict."""
    if os.path.lexists(Path(main) / MARKER):
        raise isolation.StateTampered('marker: ' + MARKER)


class Guard:
    """One observer for every external run (executor, L1 evaluator, later auditors).

    ``run_root`` is the main ``.orcexe/runs`` directory, so other dispatches' run
    directories are covered too. ``main_snapshot`` (optional) is the same main-repository
    observation the executor window is compared with (config, plan, decisions, refs,
    status); a change there during a guarded call is ``main_repository_changed``.
    A caller may separately exclude ``sibling.branch_ref`` in that snapshot.
    """

    def __init__(self, main, run_root, log, main_snapshot=None, *, sibling=None):
        self.main = Path(main)
        self.run_root = Path(run_root)
        self.log = log
        self.main_snapshot = main_snapshot
        self.sibling = sibling
        self.tampered = False
        self.tamper_detail = None
        self._observation_detail = 'observation: .orcexe'
        self.main_changed = False

    def observe(self, with_main=False):
        self._observation_detail = 'head: ' + ledger.HEAD_REF
        anchor = self.log._anchor()
        head = anchor.read(strict=False) if anchor is not None else None
        self._observation_detail = 'main: .'
        main = self.main_snapshot() if with_main and self.main_snapshot is not None else None
        # The CLI acquires/releases these outside guarded calls. A model must
        # neither rewrite an active lock nor create/remove a reclaim sentinel.
        controls = []
        for name in ('do.lock', 'do.reclaim'):
            self._observation_detail = 'controls: .orcexe/' + name
            controls.append(_ledger_state(self.main / '.orcexe' / name))
        self._observation_detail = 'ledger: .orcexe/ledger.jsonl'
        state = _ledger_state(self.log.path)
        self._observation_detail = 'runs: .'
        runs = fingerprint(self.run_root)
        return state, head, runs, main, tuple(controls)

    def _observation_failure(self, error):
        if self._observation_detail == 'runs: .' and isinstance(error, OSError) and error.filename:
            try:
                return 'runs: ' + Path(error.filename).relative_to(self.run_root).as_posix()
            except ValueError:
                pass
        return self._observation_detail

    def _allowed(self, before, after, own):
        """Allow own adapter artifacts and, when named, one sibling's run tree."""
        self._run_detail = None

        def denied(key):
            self._run_detail = 'runs: ' + key
            return False

        try:
            prefix = Path(own).resolve().relative_to(self.run_root.resolve()).as_posix()
        except ValueError:
            key = next((key for key in sorted(set(before) | set(after))
                        if before.get(key) != after.get(key)), None)
            return True if key is None else denied(key)
        prefix = '' if prefix == '.' else prefix + '/'
        ancestors = {''}
        parts = prefix.rstrip('/').split('/') if prefix else []
        for index in range(1, len(parts) + 1):
            ancestors.add('/'.join(parts[:index]))
        sibling_prefix, sibling_ancestors = None, set()
        if self.sibling is not None:
            # Keep the declared boundary: resolving a link planted during the
            # call could widen task-2 to its parent and admit task-3's writes.
            sibling = Path(os.path.abspath(self.sibling.run_dir)).relative_to(
                os.path.abspath(self.run_root))
            if sibling != Path('.'):
                sibling_prefix = sibling.as_posix() + '/'
                sibling_ancestors = {p.as_posix() for p in (sibling, *sibling.parents)
                                     if p != Path('.')}
                for key in sorted(sibling_ancestors):
                    if any(key in tree and tree[key][0] != 'dir' for tree in (before, after)):
                        return denied(key)
        for key in sorted(set(before) | set(after)):
            if before.get(key) == after.get(key):
                continue
            if sibling_prefix is not None and key.startswith(sibling_prefix):
                continue
            if key in sibling_ancestors and key not in before and after[key][0] == 'dir':
                continue
            if key in before and key not in after:
                return denied(key)  # The CLI's evidence never disappears during a call.
            if key in ancestors and after[key][0] == 'dir':
                continue  # The adapter may create its own (fresh) output directory.
            relative = key[len(prefix):] if key.startswith(prefix) else None
            if relative not in ADAPTER_OUTPUTS:
                return denied(key)
            if after[key][0] != ('dir' if relative == 'brief' else 'file'):
                return denied(key)
        return True

    def _sibling_appends(self, before, after):
        """Require an unchanged prefix and a chain of anchored sibling records."""
        if before[0] == after[0]:
            return before[1] == after[1]
        size = before[0][0] if before[0] is not None else 0
        if after[0] is None or after[0][0] <= size:
            return False
        fd = os.open(self.log.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            prefix, remaining = hashlib.sha256(), size
            while remaining:
                chunk = handle.read(min(remaining, 1 << 20))
                if not chunk:
                    return False
                prefix.update(chunk)
                remaining -= len(chunk)
            if before[0] is not None and prefix.hexdigest() != before[0][1]:
                return False
            handle.seek(0)
            digest, offset, tail = hashlib.sha256(), 0, None
            started = set()
            for line, record, line_digest in ledger._lines(handle):
                end = offset + len(line)
                if offset < size < end:
                    return False  # Appends must start at a record boundary.
                data = record['data']
                sibling_record = (record['task'] == self.sibling.task_id
                                  and data.get('plan_id') == self.sibling.plan_id)
                if sibling_record and record['event'] == 'attempt.started':
                    started.add(data['run_id'])
                if offset >= size and not sibling_record:
                    if not (record['event'] == 'attempt.ended'
                            and record['task'] == self.sibling.task_id
                            and 'plan_id' not in data and data.get('run_id') in started):
                        return False
                digest.update(line)
                offset, tail = end, (record['seq'], line_digest)
            return ((offset, digest.hexdigest()) == after[0]
                    and after[1] is not None and after[1][1] == tail)

    def run(self, call, own, with_main=False):
        """Return ``call()``; raise StateTampered (and stay flagged) on any foreign change."""
        try:
            before = self.observe(with_main)
        except Exception as error:
            self.flag(self._observation_failure(error))
            raise isolation.StateTampered(self.tamper_detail) from None
        try:
            return call()
        finally:
            detail = None
            try:
                after = self.observe(with_main)
                # Report the first failed check without including observed values.
                detail = 'ledger: .orcexe/ledger.jsonl' if before[0] != after[0] else 'head: ' + ledger.HEAD_REF
                ledger_clean = ((before[0] == after[0] and before[1] == after[1])
                                if self.sibling is None else self._sibling_appends(before, after))
                clean = ledger_clean
                if clean:
                    detail = next(('controls: .orcexe/' + name for index, name in enumerate(('do.lock', 'do.reclaim'))
                                   if before[4][index] != after[4][index]), None)
                    clean = detail is None
                if clean:
                    clean = self._allowed(before[2], after[2], own)
                    detail = self._run_detail
                same_main = before[3] == after[3]
            except Exception as error:
                detail = detail or self._observation_failure(error)
                clean = same_main = False
            if not clean:
                self.flag(detail)
                raise isolation.StateTampered(self.tamper_detail)
            if not same_main:
                self.main_changed = True
                raise ValueError('main_repository_changed')

    def flag(self, detail=None):
        self.tampered = True
        self.tamper_detail = self.tamper_detail or isolation._short_detail(detail) or 'observation: .orcexe'
        # The marker carries the last ledger state this command trusted, for repair.
        ledger.write_marker(self.main / '.orcexe', ledger.trusted(self.log.path))

    def check(self):
        if self.tampered:
            raise isolation.StateTampered(self.tamper_detail)
        if self.main_changed:
            raise ValueError('main_repository_changed')

    def wrap(self, adapter, with_main=False):
        return _Guarded(self, adapter, with_main)


class _Guarded:
    """An adapter whose every run is guarded; everything else is delegated."""

    def __init__(self, guard, adapter, with_main):
        self._guard, self._adapter, self._with_main = guard, adapter, with_main

    def run(self, req):
        return self._guard.run(lambda: self._adapter.run(req), req.run_dir, self._with_main)

    def __getattr__(self, name):
        return getattr(self._adapter, name)
