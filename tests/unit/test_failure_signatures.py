"""Failure signatures are report hints only (decision 040), validated closed."""

import ast
import contextlib
import io
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock

from orcexe import doctor, failure_signatures, run, task


SOURCE = Path(failure_signatures.__file__).resolve().parent
DATA = Path(failure_signatures.__file__).resolve().parents[2] / 'data/experience/failure-signatures.yaml'
GOOD = ('version: 1\nas_of: 2026-12-13\nevidence: "test fixture"\nsignatures:\n'
        '  - id: a\n    match: {command: task, state: exhausted, reason: exhausted}\n'
        '    meaning: m\n    hint: h\n    evidence: e\n')


def _write(directory, text):
    path = Path(directory) / 'failure-signatures.yaml'
    path.write_text(text, encoding='utf-8')
    return path


def _entry(identifier, match, meaning='m', hint='h'):
    return ('  - id: {}\n    match: {}\n    meaning: {}\n    hint: {}\n    evidence: e\n'
            .format(identifier, match, meaning, hint))


class SchemaTests(unittest.TestCase):

    def test_shipped_file_loads_with_unique_ids(self):
        signatures = failure_signatures.load()
        self.assertTrue(signatures)
        self.assertEqual(len({s['id'] for s in signatures}), len(signatures))
        self.assertEqual(DATA.name, 'failure-signatures.yaml')

    def test_bad_shapes_are_refused(self):
        long_text = 'x' * 141
        bad = {
            'unknown top key': GOOD.replace('version: 1\n', 'version: 1\nextra: 1\n'),
            'unknown entry key': GOOD.replace('    evidence: e\n', '    evidence: e\n    route: x\n'),
            'unknown match key': GOOD.replace('reason: exhausted}', 'reason: exhausted, warning: w}'),
            'missing required match key': GOOD.replace(', reason: exhausted', ''),
            'unknown command': GOOD.replace('command: task', 'command: plan'),
            'unknown tool': GOOD.replace('{command: task, state: exhausted, reason: exhausted}',
                                         '{command: run, tool: other, warning: w}'),
            'code with spaces': GOOD.replace('state: exhausted', 'state: "a b"'),
            'duplicate id': GOOD + _entry('a', '{command: task, reason: same_failure}'),
            'duplicate match': GOOD + _entry('b', '{command: task, state: exhausted, reason: exhausted}'),
            'bad id': GOOD.replace('id: a', 'id: A_1'),
            'multiline meaning': GOOD.replace('meaning: m', 'meaning: "one\\ntwo"'),
            'tab in hint': GOOD.replace('hint: h', 'hint: "a\\tb"'),
            'non-ascii hint': GOOD.replace('hint: h', 'hint: "caf\\u00e9"'),
            'over-long hint': GOOD.replace('hint: h', 'hint: ' + long_text),
            'over-long meaning': GOOD.replace('meaning: m', 'meaning: ' + 'y' * 121),
            'empty hint': GOOD.replace('hint: h', 'hint: ""'),
            'missing evidence': GOOD.replace('    evidence: e\n', ''),
            'version 2': GOOD.replace('version: 1', 'version: 2'),
            'bad date': GOOD.replace('2026-12-13', '2026-13-40'),
            'empty list': GOOD.split('signatures:')[0] + 'signatures: []\n',
            'not yaml': 'version: 1\n  - broken: [\n',
        }
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(failure_signatures.load(_write(directory, GOOD))[0]['id'], 'a')
            for name, text in bad.items():
                with self.subTest(name):
                    with self.assertRaises(ValueError):
                        failure_signatures.load(_write(directory, text))

    def test_entry_count_is_bounded(self):
        many = GOOD + ''.join(_entry('e{}'.format(n), '{{command: task, reason: r{}}}'.format(n))
                              for n in range(failure_signatures.MAX_SIGNATURES))
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                failure_signatures.load(_write(directory, many))


def _literals(path):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    return {node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)}


class ShippedCodesExistTests(unittest.TestCase):
    """Every shipped signature names a code orcexe really produces today."""

    ADAPTERS = {'codex': 'codex.py', 'claude-code': 'claude_code.py',
                'cursor': 'cursor.py', 'gemini': 'gemini.py'}

    def test_every_match_value_is_emitted_by_the_source(self):
        everywhere = set()
        for path in SOURCE.rglob('*.py'):
            everywhere |= _literals(path)
        task_literals = _literals(SOURCE / 'task.py')
        for signature in failure_signatures.load():
            rule = signature['match']
            with self.subTest(signature['id']):
                if rule['command'] == 'run':
                    if 'tool' in rule:
                        # The warning must come from that tool's own adapter (or the shared base).
                        adapter = (_literals(SOURCE / 'adapters' / self.ADAPTERS[rule['tool']])
                                   | _literals(SOURCE / 'adapters/base.py') | _literals(SOURCE / 'run.py'))
                        self.assertIn(rule['warning'], adapter)
                    else:
                        self.assertIn(rule['warning'], everywhere)
                    if 'status' in rule:
                        self.assertIn(rule['status'], everywhere)
                elif rule['command'] == 'task':
                    self.assertIn(rule['reason'], task.EXIT_REASONS)
                    self.assertIn(rule['reason'], task_literals)
                    if 'state' in rule:
                        self.assertIn(rule['state'], task_literals)
                else:
                    tool, _, effect = rule['check'].partition('.')
                    self.assertTrue(rule['check'] in everywhere
                                    or tool in doctor.TOOLS and effect in doctor._EFFECTS, rule['check'])


class MatchTests(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        text = (GOOD
                + _entry('run-denied', '{command: run, tool: gemini, warning: permission_denied}')
                + _entry('run-any', '{command: run, status: failed, warning: output_capped}')
                + _entry('doc-e1', '{command: doctor, check: codex.E1, status: warn}')
                + _entry('t2', '{command: task, reason: exhausted}', meaning='m2', hint='h2')
                + _entry('t3', '{command: task, reason: exhausted, state: other}'))
        self.path = _write(self.directory.name, text)
        self.signatures = failure_signatures.load(self.path)

    def test_run_matches_exact_codes_only(self):
        found = failure_signatures.match
        result = dict(tool='gemini', status='failed', warnings=['permission_denied', 'output_capped'])
        self.assertEqual(found('run', result, self.signatures), ['run-denied', 'run-any'])
        self.assertEqual(found('run', dict(result, tool='codex'), self.signatures), ['run-any'])
        self.assertEqual(found('run', dict(result, status='completed'), self.signatures), ['run-denied'])
        # No substring or prefix matching, and no other field is consulted.
        self.assertEqual(found('run', dict(result, warnings=['permission_denied:x', 'denied'],
                                           final_text='permission_denied'), self.signatures), [])

    def test_task_and_doctor(self):
        found = failure_signatures.match
        self.assertEqual(found('task', dict(state='exhausted', reason='exhausted'), self.signatures), ['a', 't2'])
        self.assertEqual(found('task', dict(state='rejected', reason='exhausted'), self.signatures), ['t2'])
        checks = [dict(id='codex.E1', status='warn', message='m', fix=None)]
        self.assertEqual(found('doctor', dict(checks=checks), self.signatures), ['doc-e1'])
        self.assertEqual(found('doctor', dict(checks=[dict(checks[0], status='info')]), self.signatures), [])
        for observed in (None, [], dict(checks='x'), dict(warnings='x')):
            self.assertEqual(found('doctor', observed, self.signatures), [])
            self.assertEqual(found('run', observed, self.signatures), [])
        with self.assertRaises(ValueError):
            found('plan', {}, self.signatures)

    def test_hint_lines_are_bounded_deduplicated_ascii(self):
        ids, lines = failure_signatures.hints('task', dict(state='exhausted', reason='exhausted'), self.path)
        self.assertEqual(ids, ['a', 't2'])
        self.assertEqual(lines, ['Hint: m -- h', 'Hint: m2 -- h2'])
        crowded = GOOD + ''.join(_entry('d{}'.format(n), '{{command: task, reason: exhausted, state: s{}}}'.format(n))
                                 for n in range(5)) + _entry('z', '{command: task, reason: exhausted}')
        path = _write(self.directory.name, crowded)
        ids, lines = failure_signatures.hints('task', dict(state='exhausted', reason='exhausted'), path)
        self.assertEqual(ids, ['a', 'z'])
        self.assertEqual(lines, ['Hint: m -- h'])  # identical text is printed once
        bulk = (GOOD.replace('{command: task, state: exhausted, reason: exhausted}', '{command: run, warning: w0}')
                + ''.join(_entry('w{}'.format(n), '{{command: run, warning: w{}}}'.format(n), meaning='m{}'.format(n))
                          for n in range(1, 6)))
        path = _write(self.directory.name, bulk)
        ids, lines = failure_signatures.hints('run', dict(warnings=['w0', 'w1', 'w2', 'w3', 'w4', 'w5']), path)
        self.assertEqual(len(ids), failure_signatures.MAX_HINTS)
        self.assertEqual(len(lines), failure_signatures.MAX_HINTS)
        for line in lines:
            self.assertTrue(line.isascii() and line.isprintable() and line.startswith('Hint: '))

    def test_malformed_file_is_a_visible_warning_not_a_crash(self):
        bad = _write(self.directory.name, GOOD.replace('version: 1', 'version: 9'))
        ids, lines = failure_signatures.hints('task', dict(state='exhausted', reason='exhausted'), bad)
        self.assertEqual(ids, [])
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('Warning: failure signatures not loaded ('))
        self.assertTrue(lines[0].isascii() and lines[0].isprintable())
        ids, lines = failure_signatures.hints('task', {}, Path(self.directory.name) / 'absent.yaml')
        self.assertEqual((ids, lines), ([], ['Warning: failure signatures not loaded (FileNotFoundError)']))


class ReportRenderingTests(unittest.TestCase):

    def _patched(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return mock.patch.object(failure_signatures, '_DEFAULT_PATH', _write(directory.name, text))

    def test_run_human_report_carries_the_hint(self):
        with tempfile.TemporaryDirectory() as directory:
            result = dict(status='failed', model_requested='m', model_actual=None, duration_ms=1,
                          diff_files=[], warnings=['permission_denied'], self_report={},
                          tool='gemini', final_text_path=str(Path(directory) / 'final.md'))
            text = run._human(result)
        self.assertIn('Hint: agy auto-denied a tool call in headless mode', text)
        self.assertNotIn('Hint:', run._human(dict(result, tool='codex')))
        with self._patched('version: 3\n'):
            self.assertIn('Warning: failure signatures not loaded', run._human(result))

    def test_doctor_human_report_carries_the_hint(self):
        data = dict(checks=[dict(id='codex.E1', status='warn', message='x', fix=None)],
                    summary={status: 0 for status in doctor.STATUSES})
        self.assertNotIn('Hint:', doctor.human_report(data))
        with self._patched(GOOD + _entry('e1', '{command: doctor, check: codex.E1}', meaning='trust', hint='list')):
            self.assertTrue(doctor.human_report(data).endswith('\nHint: trust -- list'))

    def _task(self, summary, json_mode):
        args = types.SimpleNamespace(approve_contract=None, plan='p', task='t', repo=None, timeout_min=1,
                                     constraint=None, load_max=None, json=json_mode)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(task, 'run_task', return_value=dict(summary)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = task.task_command(args)
        return code, out.getvalue(), err.getvalue()

    SUMMARY = dict(schema='orcexe.task.v1', task_id='t', plan_id='p', state='exhausted', reason='exhausted',
                   escalation=None, l1=None, land=None, exit_code=1)

    def test_task_report_human_and_json(self):
        code, out, _ = self._task(self.SUMMARY, False)
        self.assertEqual(code, 1)
        self.assertIn('\nHint: every attempt in the contract budget failed the gate -- ', out)
        code, out, _ = self._task(self.SUMMARY, True)
        self.assertEqual(json.loads(out)['hints'], ['attempts-exhausted'])
        _, out, _ = self._task(dict(self.SUMMARY, state='accepted', reason=None, exit_code=0), True)
        self.assertNotIn('hints', json.loads(out))
        with self._patched('version: 3\n'):
            code, out, err = self._task(self.SUMMARY, True)
            self.assertNotIn('hints', json.loads(out))
            self.assertIn('Warning: failure signatures not loaded', err)
            code, out, _ = self._task(self.SUMMARY, False)
            self.assertEqual(code, 1)
            self.assertIn('Warning: failure signatures not loaded', out)


class NoRoutingInfluenceTests(unittest.TestCase):
    """Decision 040: routing, candidate order, attempts and acceptance never read signatures."""

    NAMES = ('failure_signatures', 'failure-signatures')

    def test_routing_modules_neither_import_nor_read_it(self):
        for name in ('route.py', 'risky.py', 'task_l1.py', 'planning.py'):
            text = (SOURCE / name).read_text(encoding='utf-8')
            with self.subTest(name):
                for needle in self.NAMES:
                    self.assertNotIn(needle, text)

    def test_reporters_use_it_only_inside_their_report_functions(self):
        allowed = {'run.py': {'_human'}, 'doctor.py': {'human_report'}, 'task.py': {'task_command'}}
        for path in sorted(SOURCE.rglob('*.py')):
            if path.name == 'failure_signatures.py':
                continue
            text = path.read_text(encoding='utf-8')
            if not any(needle in text for needle in self.NAMES):
                continue
            with self.subTest(path.name):
                self.assertIn(path.name, allowed)
                tree = ast.parse(text)
                users = set()
                for function in ast.walk(tree):
                    if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if any(isinstance(node, (ast.Name, ast.alias)) and
                               'failure_signatures' in (getattr(node, 'id', None) or getattr(node, 'name', ''))
                               for node in ast.walk(function)):
                            users.add(function.name)
                self.assertEqual(users, allowed[path.name])
                # No module-level import: the reporters load it lazily at print time only.
                for node in tree.body:
                    self.assertFalse(isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                        'failure_signatures' in alias.name for alias in node.names))

    def test_the_module_imports_nothing_that_routes(self):
        tree = ast.parse((SOURCE / 'failure_signatures.py').read_text(encoding='utf-8'))
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in node.names}
        self.assertEqual(imported, {'date', 'Path', 're', 'miniyaml'})


if __name__ == '__main__':
    unittest.main()
