"""``orcexe intake --verify``: run the project's own checks once, sandboxed (0.6c).

Decision 025 took ``--verify`` out of onboarding because filtering arguments never
made running project code safe; it may come back only behind OS-level isolation.
Decision 036 (Q3) and 043 bring it back on macOS only:

- Which checks: exactly the commands the gate would run for a task on HEAD
  (``gate_lite.detect_commands``: the base commit's definitions plus the main
  worktree's ``.orcexe/commands.yaml``), lint and type checks included, with the
  gate's per-command and total limits and its declared Python.
- Where: a fresh raw-blob checkout of HEAD made by the gate's own ``_checkout``
  (no filters, hooks or working-tree changes; the user's ``node_modules`` linked
  as in the gate, read only when it is a real directory), under the executor test
  tool's read-restricted Seatbelt profile: reads only of system and toolchain
  prefixes, the copy and scratch; no home or credential reads; no outbound
  network; writes only inside the copy and scratch. Programs come only from
  absolute PATH entries outside the repository (review 5, P1-1): interpreter
  probes run under the gate's own profile, so a repository file must never be
  probed.
- What comes back: one word per command (``passed``, ``failed``, ``not run`` with a
  reason orcexe chose before the command started), never its output. The record
  is ``.orcexe/intake/verify.json``.
- Anywhere else (Linux, Windows): ``unsupported`` and nothing runs.
- Advisory: every task's gate run still decides acceptance.

Processes a check leaves behind (setsid, double fork) are not killed: orcexe never
signals a process it did not start (decision 038). They stay in their sandbox
without network or writes outside the removed copy.
"""

import json
from pathlib import Path
import sys
import tempfile

from orcexe import exitcodes, fsio, gate_lite, gitutil, intake
from orcexe import executor_tests

SCHEMA = 'orcexe.verify.v1'
PLATFORMS = ('darwin',)


def _report(head=None, **fields):
    report = dict(schema=SCHEMA, head=head, platform=sys.platform, sandbox=None,
                  status='not_run', reason=None, checks=[], notes=[])
    report.update(fields)
    return report


def supported(platform=None):
    return (sys.platform if platform is None else platform) in PLATFORMS


def unsupported_report():
    return _report(status='unsupported',
                   reason='macos_only: --verify needs the read-restricted Seatbelt sandbox; '
                          'nothing was run')


def _status(results):
    values = list(results.values())
    if values and all(value == 'passed' for value in values):
        return 'passed'
    if any(value == 'failed' for value in values):
        return 'failed'
    return 'incomplete'


def check_head(repo, platform=None):
    """(main worktree or None, report) for repo's HEAD. Runs project code only inside the OS sandbox.

    On an unsupported platform nothing is inspected or run, and main is None (no record).
    """
    if not supported(platform):
        return None, unsupported_report()
    root = intake.repository_root(repo)
    main = Path(gitutil.main_worktree(root)).resolve()
    base = gitutil.head(root)
    if not base:
        return main, _report(reason='no_commit')
    config = executor_tests.gate_config(executor_tests.empty_config(max_calls=1), main, base,
                                        lambda commands: commands)
    if config['error']:
        return main, _report(head=base, reason=config['error'])
    if not config['commands']:
        return main, _report(head=base, reason='no_checks: HEAD defines no command the gate would run')

    def copier(scratch, deadline):
        try:
            return gate_lite._checkout(main, base, scratch, {}, deadline), []
        except gate_lite._ObservationError as error:
            raise ValueError(str(error)) from None

    root_state = executor_tests.state_root()
    root_state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='verify-', dir=str(root_state)) as directory:
        error, backend, notes, results = executor_tests.check(config, Path(directory).resolve(), copier)
    report = _report(head=base, sandbox=None if backend is None else backend + ' (read-restricted)',
                     notes=notes, checks=[dict(id=key, status=value) for key, value in results.items()])
    if error is not None:
        report['reason'] = error
    else:
        report['status'] = _status(results)
    return main, report


def write(main, report):
    intake.require_output_root(main)
    directory = main / '.orcexe' / 'intake'
    if directory.is_symlink():
        raise intake.IntakeError('output_symlink')
    (main / '.orcexe').mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    fsio.atomic_write_json(directory / 'verify.json', report, mode=0o600)


def exit_code(report):
    return {'passed': exitcodes.OK, 'unsupported': exitcodes.UNSUPPORTED}.get(report['status'], exitcodes.FAIL)


def _printable(value):
    return ''.join(character if character.isprintable() else '?' for character in value)


def text(report):
    """Human summary; never command output (there is none to show)."""
    if report['status'] == 'unsupported':
        return [_printable('Verify: unsupported on this platform (macOS only); nothing was run.')]
    lines = ['Verify at HEAD {} ({}; no network, no home reads; command output is never kept):'.format(
        (report['head'] or 'none')[:12], report['sandbox'] or 'no sandbox')]
    lines.extend('  copy: ' + note for note in report['notes'])
    lines.extend('  {}: {}'.format(check['id'], check['status']) for check in report['checks'])
    if report['reason']:
        lines.append('  not run: ' + report['reason'])
    if report['status'] in ('failed', 'incomplete'):
        lines.append('The gate runs these same checks on every task: one that fails at HEAD fails there '
                     'too unless the task fixes it. Run it yourself to see why.')
    return [_printable(line) for line in lines]
