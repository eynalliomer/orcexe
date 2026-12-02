"""Final redaction reasons are secret-free and preserve the original bytes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import random
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'plugins' / 'orcexe' / 'src'))

from orcexe import mapping, proc, redact
from orcexe.adapters import base, claude_code, codex, cursor


# Freeze the pre-change implementation to check output compatibility independently.
def legacy_redact_final(text):
    """Redact complete JSON replies without treating their syntax as value text."""
    try:
        # mapping imports adapters; defer this import until initialization is done.
        from orcexe import mapping

        inner = text.strip()
        fenced = not inner.startswith("{")
        if fenced:
            lines = inner.split("\n")
            if lines[0] != "```json" or lines[-1] != "```":
                return redact.redact_text(text)
            inner = "\n".join(lines[1:-1])
        value = mapping.parse_strict_json_output(text)
        obj = redact.redact_obj(value)
        # Redacted keys can collide, including inside lists or nested objects.
        pending = [(value, obj)]
        while pending:
            before, after = pending.pop()
            if isinstance(before, (dict, list)):
                if type(after) is not type(before) or len(before) != len(after):
                    raise ValueError("redacted container changed shape")
                if isinstance(before, dict):
                    pending.extend(zip(before.values(), after.values()))
                else:
                    pending.extend(zip(before, after))

        # Infer separator spacing from JSON syntax, never from string contents.
        compact = True
        quoted = escaped = False
        for index, char in enumerate(inner):
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted and char in ",:" and inner[index + 1:index + 2].isspace():
                compact = False
                break
        options = {"separators": (",", ":")} if compact else {}
        out = json.dumps(obj, ensure_ascii=False, **options)
        if fenced:
            out = "```json\n" + out + "\n```"
        mapping.parse_strict_json_output(out)
        return out
    except Exception:
        return redact.redact_text(text)


class RedactFinalReasonTests(unittest.TestCase):
    def setUp(self):
        self.fixture_values = self.fixtures()

    def fixtures(self):
        canary = 'Synthetic' + 'Final97' + 'Material'
        assignment = 'pass' + 'word' + '=' + canary
        collision = {'@'.join(('first', 'example.invalid')): 'one',
                     '@'.join(('second', 'example.invalid')): 'two'}
        rubric = {'schema': 'orcexe.rubric.v1', 'criteria': [
            {'id': 'd1', 'pass': True,
             'reason': 'Checked `' + 'to' + 'ken' + '=call("sample")`.'}],
            'overall_pass': True}
        fence = '```json\n' + json.dumps(rubric) + '\n```'
        return canary, assignment, collision, fence

    def check(self, case, text, reason, warning=None):
        expected = legacy_redact_final(text)
        out, observed = base._redact_final_with_reason(text)
        warnings = []
        plain = base._redact_final(text, warnings)
        self.assertTrue(out.encode('utf-8') == expected.encode('utf-8'), 'case id %d' % case)
        self.assertTrue(plain == out and observed == reason, 'case id %d' % case)
        self.assertTrue(warnings == ([] if warning is None else [warning]),
                        'case id %d' % case)
        canary, assignment, collision, _ = self.fixture_values
        for forbidden in (canary, assignment, *collision, 'pass' + 'word', 'to' + 'ken'):
            self.assertTrue(all(forbidden not in item for item in warnings),
                            'case id %d' % case)

    def test_minimal_reasons_and_fenced_rubric(self):
        _, assignment, collision, fence = self.fixtures()
        cases = [
            ('', 'empty', None), (' \n\t', 'empty', None),
            (assignment, 'not_json_shape', None),
            ('[]', 'not_json_shape', None),
            ('{}', 'structured', None), (fence, 'structured', None),
            ('```json\n{}\n```\nx', 'prose_outside_fence',
             'final_redaction_fallback:prose_outside_fence'),
            (fence + '\n' + assignment, 'prose_outside_fence',
             'final_redaction_fallback:prose_outside_fence'),
            ('Before.\n' + fence, 'prose_outside_fence',
             'final_redaction_fallback:prose_outside_fence'),
            ('{', 'strict_parse_failed',
             'final_redaction_fallback:strict_parse_failed:ManagerOutputInvalid:invalid_json'),
            (json.dumps(collision), 'key_collision', 'final_redaction_fallback:key_collision'),
            (json.dumps({'items': [collision]}), 'key_collision',
             'final_redaction_fallback:key_collision')]
        for case, args in enumerate(cases, 1):
            self.check(case, *args)
        parser = mapping.parse_strict_json_output

        def fail_second(text):
            if text == '{}':
                raise ValueError(assignment)
            return parser(text)

        with mock.patch.object(mapping, 'parse_strict_json_output', side_effect=fail_second):
            self.check(20, '{ }', 'reparse_failed', 'final_redaction_fallback:reparse_failed')

    def test_strict_parse_diagnostics_only_include_closed_rules(self):
        canary, assignment, _, _ = self.fixtures()
        cases = [
            (mapping.ManagerOutputInvalid('output', 'too_long', 9, 8),
             'ManagerOutputInvalid:too_long'),
            (mapping.ManagerOutputInvalid('output', 'expected_string'),
             'ManagerOutputInvalid:expected_string'),
            (mapping.ManagerOutputInvalid('output', canary), 'ManagerOutputInvalid'),
            (mapping.ManagerOutputInvalid(canary, 'invalid_json'), 'ManagerOutputInvalid'),
            (mapping.ManagerOutputInvalid('output', 'invalid_json ' + assignment),
             'ManagerOutputInvalid'),
            (mapping.ManagerOutputInvalid('output', 'too_long', canary, 8),
             'ManagerOutputInvalid'),
            (ValueError(assignment), 'ValueError'),
            (RuntimeError(assignment), 'RuntimeError')]
        for case, (error, suffix) in enumerate(cases, 30):
            with mock.patch.object(mapping, 'parse_strict_json_output', side_effect=error):
                self.check(case, '{' + assignment, 'strict_parse_failed',
                           'final_redaction_fallback:strict_parse_failed:' + suffix)
        text = '{"x":"' + canary + ('a' * mapping.OUTPUT_CAP) + '"}'
        self.check(40, text, 'strict_parse_failed',
                   'final_redaction_fallback:strict_parse_failed:ManagerOutputInvalid:too_long')

    def test_late_failures_keep_fallback_bytes_and_never_exception_messages(self):
        _, assignment, _, _ = self.fixtures()
        text = json.dumps({'reason': assignment})
        for case, (owner, name, options) in enumerate([
                (base.redact, 'redact_obj', {'side_effect': RuntimeError(assignment)}),
                (base.json, 'dumps', {'side_effect': ValueError(assignment)}),
                (base.json, 'dumps', {'return_value': '{'})], 50):
            with mock.patch.object(owner, name, **options):
                self.check(case, text, 'reparse_failed', 'final_redaction_fallback:reparse_failed')

    def test_original_bytes_for_shapes_spacing_and_generated_inputs(self):
        _, assignment, collision, fence = self.fixtures()
        value = {'reason': assignment, 'items': [True, None, 3, {'reason': 'İ: a, b, "c", \\ d'}]}
        inputs = [fence + '\n' + fence, '```json\n~~~\n{}\n```',
                  '```json\n> ```\n{}\n```', '{"x":1,"x":2}', '{"x":NaN}',
                  '```\n{}\n```', '```JSON\n{}\n```', '```json\r\n{}\r\n```',
                  'Result.\n{}', '{}\nEnd.', json.dumps({'outer': {'inner': collision}})]
        for options in ({}, {'separators': (',', ':')}, {'indent': 2}):
            inner = json.dumps(value, ensure_ascii=False, **options)
            inputs.extend((inner, ' \n' + inner + '\n ', '```json\n' + inner + '\n```',
                           'Prefix.\n```json\n' + inner + '\n```'))
        rng = random.Random(97)
        for _ in range(150):
            inner = ''.join(rng.choice('{}[],:"\\ \nabc') for _ in range(rng.randrange(60)))
            inputs.extend((inner, '```json\n' + inner + '\n```'))
        for case, text in enumerate(inputs, 100):
            expected = legacy_redact_final(text)
            self.assertTrue(base._redact_final_with_reason(text)[0] == expected,
                            'case id %d' % case)
            self.assertTrue(base._redact_final(text) == expected, 'case id %d' % case)

    def test_warning_collection_is_nested_reset_and_concurrent(self):
        outer, inner, explicit = [], [], []
        warning = 'final_redaction_fallback:strict_parse_failed:ManagerOutputInvalid:invalid_json'
        with base._collect_final_redaction_warnings(outer):
            base._redact_final('{')
            with base._collect_final_redaction_warnings(inner):
                base._redact_final('{')
                base._redact_final('{', explicit)
            base._redact_final('{')
        base._redact_final('{')
        self.assertTrue(outer == [warning, warning] and inner == explicit == [warning],
                        'case id 500')
        try:
            with base._collect_final_redaction_warnings(outer):
                raise ValueError('fixture')
        except ValueError:
            pass
        base._redact_final('{')
        self.assertTrue(outer == [warning, warning], 'case id 501')
        barrier = threading.Barrier(2)

        def collect(text):
            warnings = []
            with base._collect_final_redaction_warnings(warnings):
                barrier.wait(timeout=5)
                base._redact_final(text)
            return warnings

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(collect, ('{', '{}')))
        self.assertTrue(results == [[warning], []], 'case id 502')

    def publish(self, module, text, case):
        with tempfile.TemporaryDirectory(prefix='orcexe-reason-') as directory:
            root = Path(directory).resolve()
            brief = root / 'source.md'
            brief.write_text('Review the fixture.', encoding='utf-8')
            adapter = {base: codex.CodexAdapter, claude_code: claude_code.ClaudeCodeAdapter,
                       cursor: cursor.CursorAdapter}[module](env={})
            req = base.RunRequest('reason-reply', 'T1', adapter.manifest.tool, 'fixture',
                                  'low', 'review', str(root), str(brief), str(root / 'run'))
            observed = proc.ProcResult('exited', 0, .01, 0, 0, 0, '', False, None)
            head = 'a' * 40
            with ExitStack() as stack:
                for name, value in (
                        ('toplevel', str(root)), ('main_worktree', str(root)),
                        ('head', head), ('dirty', []), ('fingerprints', {}),
                        ('changed_since', {'head': head, 'diff_files': [], 'untracked': []})):
                    stack.enter_context(mock.patch.object(base.gitutil, name, return_value=value))
                stack.enter_context(mock.patch.object(adapter, 'detect', return_value={
                    'path': '/fixture/unused', 'version': None}))
                stack.enter_context(mock.patch.object(adapter, '_ensure_brief_readable'))
                stack.enter_context(mock.patch.object(adapter, '_extract', return_value={
                    'final_text': text, 'usage': {}, 'model_actual': None}))
                stack.enter_context(mock.patch.object(adapter, '_classify',
                                                     return_value=('completed', [])))
                stack.enter_context(mock.patch.object(base.proc, 'run', return_value=observed))
                if module is cursor:
                    adapter._models = {'fixture-low': 'Fixture'}
                    stack.enter_context(mock.patch.object(adapter, '_config_path',
                                                         return_value=root / 'cli-config.json'))
                    stack.enter_context(mock.patch.object(adapter, '_snapshot_model'))
                    stack.enter_context(mock.patch.object(adapter, '_restore_model'))
                    stack.enter_context(mock.patch.object(cursor.trust, 'project_names',
                                                         return_value=set()))
                    stack.enter_context(mock.patch.object(cursor.trust, 'record'))
                result = adapter.run(req)
            out = Path(result['final_text_path']).read_bytes()
            self.assertTrue(result['status'] == 'completed', 'case id %d' % case)
            self.assertTrue(out == legacy_redact_final(text).encode('utf-8'), 'case id %d' % case)
            self.assertTrue(adapter.final_text(req.run_id).encode('utf-8') == out,
                            'case id %d' % case)
            published = json.loads((root / 'run' / 'result.json').read_text(encoding='utf-8'))
            self.assertTrue(published == result, 'case id %d' % case)
            return result['warnings']

    def test_all_adapter_results_publish_exactly_one_safe_fallback_warning(self):
        canary, assignment, collision, fence = self.fixtures()
        inputs = [('', None), (assignment, None), (fence, None),
                  (fence + '\n' + assignment, 'prose_outside_fence'),
                  ('{"reason":' + json.dumps(assignment),
                   'strict_parse_failed:ManagerOutputInvalid:invalid_json'),
                  (json.dumps(collision), 'key_collision')]
        for case, (module, (text, reason)) in enumerate(
                ((module, item) for module in (base, claude_code, cursor) for item in inputs), 600):
            warnings = self.publish(module, text, case)
            expected = [] if reason is None else ['final_redaction_fallback:' + reason]
            self.assertTrue(warnings == expected, 'case id %d' % case)
            for forbidden in (canary, assignment, *collision):
                self.assertTrue(all(forbidden not in warning for warning in warnings),
                                'case id %d' % case)

    def test_all_adapter_results_publish_reparse_warning(self):
        parser = mapping.parse_strict_json_output
        _, assignment, _, _ = self.fixture_values

        def fail_second(text):
            if text == '{}':
                raise ValueError(assignment)
            return parser(text)

        for case, module in enumerate((base, claude_code, cursor), 700):
            with mock.patch.object(mapping, 'parse_strict_json_output', side_effect=fail_second):
                warnings = self.publish(module, '{ }', case)
            self.assertTrue(warnings == ['final_redaction_fallback:reparse_failed'],
                            'case id %d' % case)


if __name__ == '__main__':
    unittest.main()

