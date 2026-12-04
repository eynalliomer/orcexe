"""Structured final replies stay parseable; diagnostics retain text redaction."""

from contextlib import ExitStack
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'plugins' / 'orcexe' / 'src'))

from orcexe import mapping, proc, redact, task_l1
from orcexe.adapters import base, claude_code, codex, cursor
from orcexe.manifest import load_manifest
from tests.contract._reference_adapter import ReferenceAdapter


class AdapterRedactionJsonTests(unittest.TestCase):
    def parsed(self, text, case, done=None):
        try:
            return (task_l1.parse_rubric(text, done) if done is not None
                    else mapping.parse_strict_json_output(text))
        except Exception:
            raise AssertionError('case id %d' % case) from None

    def test_quoted_call_assignments_preserve_rubric_decisions(self):
        names = ('pass' + 'word', 'to' + 'ken', 'api' + '_key')
        for case, name in enumerate(names, 1):
            value = {
                'schema': 'orcexe.rubric.v1',
                'criteria': [
                    {'id': 'd1', 'pass': True,
                     'reason': 'Checked `' + name + '=call("sample")`.'},
                    {'id': 'd2', 'pass': False, 'reason': 'Missing an edge case.'}],
                'overall_pass': False}
            for fenced in (False, True):
                text = json.dumps(value)
                if fenced:
                    text = '```json\n' + text + '\n```'
                out = base._redact_final(text)
                parsed = self.parsed(out, case, ['first', 'second'])
                self.assertTrue([(v['id'], v['pass']) for v in parsed['criteria']]
                                == [('d1', True), ('d2', False)], 'case id %d' % case)
                self.assertTrue(parsed['overall_pass'] is False, 'case id %d' % case)
                self.assertTrue(parsed['criteria'][0]['reason']
                                == redact.redact_text(value['criteria'][0]['reason']),
                                'case id %d' % case)

    def test_real_value_in_reason_is_masked_and_stays_json(self):
        canary = 'Synthetic93' + 'ValueMaterial'
        for case, name in enumerate(('pass' + 'word', 'to' + 'ken'), 10):
            value = {'reason': 'Observed ' + name + '="' + canary + '".',
                     'items': [{'reason': name + '=' + canary}], 'pass': True}
            for fenced in (False, True):
                text = json.dumps(value)
                if fenced:
                    text = '```json\n' + text + '\n```'
                out = base._redact_final(text)
                self.assertTrue(canary not in out, 'case id %d' % case)
                parsed = self.parsed(out, case)
                self.assertTrue(parsed == redact.redact_obj(value), 'case id %d' % case)
                self.assertTrue('[REDACTED:' in parsed['reason'], 'case id %d' % case)

    def test_non_json_and_invalid_wrappers_use_exact_text_fallback(self):
        assignment = 'pass' + 'word' + '=' + 'Synthetic93' + 'ValueMaterial'
        obj = '{"reason":' + json.dumps(assignment) + '}'
        fence = '```json\n' + obj + '\n```'
        cases = [
            '', assignment, 'diagnostic\r\n' + assignment + '\r\n',
            '{"reason":' + json.dumps(assignment), '[' + obj + ']',
            '{"reason":"one","reason":"two"}', '{"reason":NaN}',
            '```\n' + obj + '\n```', '```JSON\n' + obj + '\n```',
            '```json\r\n' + obj + '\r\n```', fence + '\n' + fence,
            '~~~json\n' + obj + '\n~~~',
            '```json\n~~~\n' + obj + '\n```',
            '```json\n> ```\n' + obj + '\n```']
        for case, text in enumerate(cases, 20):
            self.assertTrue(base._redact_final(text) == redact.redact_text(text),
                            'case id %d' % case)

    def test_surrounding_prose_uses_exact_text_fallback(self):
        assignment = 'to' + 'ken' + '=call("sample")'
        obj = json.dumps({'reason': assignment})
        fence = '```json\n' + obj + '\n```'
        cases = ['Here is the result.\n' + fence, fence + '\nEnd of result.',
                 'Result.\n' + fence + '\nEnd.', 'Result.\n' + obj, obj + '\nEnd.']
        for case, text in enumerate(cases, 40):
            self.assertTrue(base._redact_final(text) == redact.redact_text(text),
                            'case id %d' % case)

    def test_spacing_is_inferred_outside_strings_and_unicode_is_preserved(self):
        value = {'reason': 'İnceleme: a, b, "c", \\ d', 'items': [True, None, 3]}
        compact = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        cases = [(compact, True), (json.dumps(value, ensure_ascii=False), False),
                 (json.dumps(value, ensure_ascii=False, indent=2), False),
                 (compact.replace(',"items"', ',\t"items"'), False),
                 (compact.replace(':[', ':\n['), False)]
        for case, (inner, is_compact) in enumerate(cases, 50):
            options = {'separators': (',', ':')} if is_compact else {}
            expected = json.dumps(redact.redact_obj(value), ensure_ascii=False, **options)
            for fenced in (False, True):
                text = ' \n' + ('```json\n' + inner + '\n```' if fenced else inner) + '\n '
                out = base._redact_final(text)
                wanted = '```json\n' + expected + '\n```' if fenced else expected
                self.assertTrue(out == wanted, 'case id %d' % case)
                self.assertTrue(self.parsed(out, case) == value, 'case id %d' % case)

    def test_key_collisions_at_any_depth_use_text_fallback(self):
        collision = {'first' + '@' + 'example' + '.invalid': 'one',
                     'second' + '@' + 'example' + '.invalid': 'two'}
        cases = [collision, {'items': [collision]}, {'outer': {'inner': collision}}]
        for case, value in enumerate(cases, 60):
            for fenced in (False, True):
                text = json.dumps(value)
                if fenced:
                    text = '```json\n' + text + '\n```'
                self.assertTrue(base._redact_final(text) == redact.redact_text(text),
                                'case id %d' % case)

    def test_structured_failures_use_text_fallback(self):
        text = json.dumps({'reason': 'pass' + 'word' + '=call("sample")'})
        expected = redact.redact_text(text)
        with mock.patch.object(base.redact, 'redact_obj', side_effect=RuntimeError):
            self.assertTrue(base._redact_final(text) == expected, 'case id 70')
        with mock.patch.object(base.json, 'dumps', side_effect=ValueError):
            self.assertTrue(base._redact_final(text) == expected, 'case id 71')
        with mock.patch.object(base.json, 'dumps', return_value='{'):
            self.assertTrue(base._redact_final(text) == expected, 'case id 72')

    def test_adapter_publishes_structured_final_but_keeps_diagnostic_redaction(self):
        with tempfile.TemporaryDirectory(prefix='orcexe-t93-') as directory:
            root = Path(directory).resolve()
            brief = root / 'source.md'
            brief.write_text('Review the fixture.', encoding='utf-8')
            manifest = load_manifest(ROOT / 'plugins' / 'orcexe' / 'adapters' / 'codex.yaml')
            adapter = ReferenceAdapter(manifest, env={})
            req = base.RunRequest('json-reply', 'T93', manifest.tool, 'fixture', 'low',
                                  'review', str(root), str(brief), str(root / 'run'))
            reason = 'pass' + 'word' + '=call("sample")'
            final = '```json\n' + json.dumps({'reason': reason, 'pass': True}) + '\n```'
            stderr = 'pass' + 'word' + '=' + 'Synthetic93' + 'ValueMaterial'
            event = {'type': 'item.completed',
                     'item': {'type': 'agent_message', 'text': reason}}
            observed = proc.ProcResult('exited', 0, .01, 2, 0, 0, stderr, False, None)

            def run(argv, **options):
                options['on_line'](json.dumps(event))
                options['on_line'](json.dumps({'type': 'turn.completed', 'usage': {}}))
                return observed

            head = 'a' * 40
            with mock.patch.object(base.gitutil, 'toplevel', return_value=str(root)), \
                    mock.patch.object(base.gitutil, 'head', return_value=head), \
                    mock.patch.object(base.gitutil, 'dirty', return_value=[]), \
                    mock.patch.object(base.gitutil, 'fingerprints', return_value={}), \
                    mock.patch.object(base.gitutil, 'changed_since', return_value={
                        'head': head, 'diff_files': [], 'untracked': []}), \
                    mock.patch.object(adapter, 'detect', return_value={
                        'path': '/fixture/unused', 'version': None}), \
                    mock.patch.object(adapter, '_extract', return_value={
                        'final_text': final, 'usage': {}, 'model_actual': None}), \
                    mock.patch.object(base.proc, 'run', side_effect=run):
                result = adapter.run(req)

            out = Path(result['final_text_path']).read_text(encoding='utf-8')
            self.assertTrue(self.parsed(out, 80)['pass'] is True, 'case id 80')
            self.assertTrue(adapter.final_text(req.run_id) == out, 'case id 81')
            self.assertTrue(Path(result['stderr_tail_path']).read_text(encoding='utf-8')
                            == redact.redact_text(stderr), 'case id 82')
            events = Path(result['events_path']).read_text(encoding='utf-8').splitlines()
            self.assertTrue(self.parsed(events[0], 83) == redact.redact_obj(event), 'case id 83')

    def publish_final(self, module, text, case):
        with tempfile.TemporaryDirectory(prefix='orcexe-t94-') as directory:
            root = Path(directory).resolve()
            brief = root / 'source.md'
            brief.write_text('Review the fixture.', encoding='utf-8')
            adapter = (claude_code.ClaudeCodeAdapter(env={}) if module is claude_code
                       else cursor.CursorAdapter(env={}))
            req = base.RunRequest('json-reply', 'T94', adapter.manifest.tool, 'fixture',
                                  'low', 'review', str(root), str(brief), str(root / 'run'))
            assignment = 'pass' + 'word' + '=' + 'Synthetic94' + 'ValueMaterial'
            event = {'type': 'result', 'subtype': 'success', 'is_error': False,
                     'terminal_reason': 'completed', 'result': assignment}
            observed = proc.ProcResult('exited', 0, .01, 1, 0, 0,
                                       assignment, False, None)

            def run(argv, **options):
                options['on_line'](json.dumps(event))
                return observed

            head = 'a' * 40
            with ExitStack() as stack:
                for name, value in (
                        ('toplevel', str(root)), ('main_worktree', str(root)),
                        ('head', head), ('dirty', []), ('fingerprints', {}),
                        ('changed_since', {'head': head, 'diff_files': [], 'untracked': []})):
                    stack.enter_context(mock.patch.object(module.gitutil, name, return_value=value))
                stack.enter_context(mock.patch.object(adapter, 'detect', return_value={
                    'path': '/fixture/unused', 'version': None}))
                stack.enter_context(mock.patch.object(adapter, '_ensure_brief_readable'))
                stack.enter_context(mock.patch.object(adapter, '_extract', return_value={
                    'final_text': text, 'usage': {}, 'model_actual': None}))
                stack.enter_context(mock.patch.object(module.proc, 'run', side_effect=run))
                if module is cursor:
                    adapter._models = {'fixture': 'Fixture'}
                    stack.enter_context(mock.patch.object(adapter, '_config_path',
                                                         return_value=root / 'cli-config.json'))
                    stack.enter_context(mock.patch.object(adapter, '_snapshot_model'))
                    stack.enter_context(mock.patch.object(adapter, '_restore_model'))
                    stack.enter_context(mock.patch.object(cursor.trust, 'project_names',
                                                         return_value=set()))
                    stack.enter_context(mock.patch.object(cursor.trust, 'record'))
                result = adapter.run(req)

            out = Path(result['final_text_path']).read_text(encoding='utf-8')
            self.assertTrue(result['status'] == 'completed', 'case id %d' % case)
            self.assertTrue(adapter.final_text(req.run_id) == out, 'case id %d' % case)
            self.assertTrue(Path(result['stderr_tail_path']).read_text(encoding='utf-8')
                            == redact.redact_text(assignment), 'case id %d' % case)
            events = Path(result['events_path']).read_text(encoding='utf-8').splitlines()
            self.assertTrue(len(events) == 1, 'case id %d' % case)
            self.assertTrue(self.parsed(events[0], case) == redact.redact_obj(event),
                            'case id %d' % case)
            return out

    def test_claude_and_cursor_share_base_final_redaction(self):
        for case, module in enumerate((claude_code, cursor), 100):
            self.assertTrue(getattr(module, '_redact_final', None) is base._redact_final,
                            'case id %d' % case)

    def test_claude_and_cursor_preserve_fenced_decisions_with_call_assignments(self):
        names = ('pass' + 'word', 'to' + 'ken', 'api' + '_key')
        case = 110
        for module in (claude_code, cursor):
            for name in names:
                reason = 'Checked `' + name + '=call("sample")`.'
                values = [
                    {'schema': 'orcexe.audit.v1', 'verdict': 'pass',
                     'findings': [{'reason': reason}]},
                    {'schema': 'orcexe.rubric.v1', 'criteria': [
                        {'id': 'd1', 'pass': True, 'reason': reason}], 'overall_pass': True}]
                for value in values:
                    text = '```json\n' + json.dumps(value) + '\n```'
                    out = self.publish_final(module, text, case)
                    self.assertTrue(self.parsed(out, case) == redact.redact_obj(value),
                                    'case id %d' % case)
                    case += 1

    def test_claude_and_cursor_mask_json_values_and_keep_exact_text_fallback(self):
        canary = 'Synthetic94' + 'ValueMaterial'
        assignment = 'pass' + 'word' + '="' + canary + '"'
        value = {'reason': 'Observed ' + assignment + '.', 'pass': True}
        for case, module in enumerate((claude_code, cursor), 130):
            for fenced in (False, True):
                text = json.dumps(value)
                if fenced:
                    text = '```json\n' + text + '\n```'
                out = self.publish_final(module, text, case)
                self.assertTrue(canary not in out, 'case id %d' % case)
                self.assertTrue(self.parsed(out, case) == redact.redact_obj(value),
                                'case id %d' % case)
            text = 'Diagnostic\n' + assignment + '\n'
            out = self.publish_final(module, text, case)
            self.assertTrue(canary not in out, 'case id %d' % case)
            self.assertTrue(out == redact.redact_text(text), 'case id %d' % case)

    def test_codex_review_delegates_to_base_run(self):
        with tempfile.TemporaryDirectory(prefix='orcexe-t94-') as directory:
            root = Path(directory).resolve()
            brief = root / 'source.md'
            brief.write_text('Review the fixture.', encoding='utf-8')
            adapter = codex.CodexAdapter(env={})
            req = base.RunRequest('json-reply', 'T94', adapter.manifest.tool, 'fixture',
                                  'low', 'review', str(root), str(brief), str(root / 'run'))
            expected = {'warnings': []}
            with mock.patch.object(base.Adapter, 'run', return_value=expected) as run:
                result = adapter.run(req)
            self.assertTrue(result is expected, 'case id 140')
            self.assertTrue(run.call_args_list == [mock.call(req)], 'case id 141')

    def test_changelog_starts_unreleased_with_t94_above_t93_and_t90(self):
        text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        self.assertTrue(text.startswith('## Unreleased\n'), 'case id 90')
        unreleased = text.split('## 0.3.0', 1)[0]
        entries = re.findall(r'^### (T\d+) — .+$', unreleased, re.M)
        numbers = [int(entry[1:]) for entry in entries]
        self.assertTrue(all(left > right for left, right in zip(numbers, numbers[1:])),
                        'case id 90')
        required = ['T94', 'T93', 'T90']
        self.assertTrue(all(entry in entries for entry in required), 'case id 90')
        indices = [entries.index(entry) for entry in required]
        self.assertTrue(all(left < right for left, right in zip(indices, indices[1:])),
                        'case id 90')

    def test_changelog_t96_and_t95_headings_and_behavior_bullets(self):
        text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        unreleased = text.split('## 0.3.0', 1)[0]
        entries = re.findall(r'^### (T\d+) — .+$', unreleased, re.M)
        self.assertTrue(entries[entries.index('T96'):entries.index('T96') + 3]
                        == ['T96', 'T95', 'T94'], 'case id 91')
        headings = (
            '### T96 — Show load_probe_unavailable in plan status.',
            '### T95 — Stop redacting unquoted strong-name assignments whose value is code (brackets).',
        )
        for case, heading in enumerate(headings, 92):
            self.assertTrue(heading + '\n\n' in unreleased, 'case id %d' % case)
            body = unreleased.split(heading + '\n\n', 1)[1].split('### ', 1)[0]
            lines = body.rstrip('\n').splitlines()
            self.assertTrue(body.endswith('\n\n') and 1 <= len(lines) <= 2,
                            'case id %d' % case)
            self.assertTrue(all(line.startswith('- ') and '=' not in line for line in lines),
                            'case id %d' % case)

    def test_changelog_t104_through_t97_order_behavior_and_bullet_format(self):
        text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        self.assertTrue(text.startswith('## Unreleased\n\n'), 'case id 150')
        unreleased = text.split('## 0.3.0', 1)[0]
        entries = re.findall(r'^### (T\d+) — .+$', unreleased, re.M)
        self.assertTrue(entries[entries.index('T104'):entries.index('T104') + 9] == ['T%d' % n for n in range(104, 95, -1)],
                        'case id 150')
        headings = (
            'T104 — Run paired task executors concurrently.',
            'T103 — Record task pairing decisions with --parallel.',
            'T102 — Allow explicitly named sibling task activity in run guards.',
            'T101 — Limit the strong-name bracket skip to code-like values.',
            'T100 — Report final-redaction fallback reasons.',
            'T99 — Split task runs into preparation, execution and judging phases.',
            'T98 — Pin the shared adapter lifecycle with contract tests.',
            'T97 — Support exact and descendant head_policy contracts.',
        )
        first = unreleased.index('### T104')
        sections = unreleased[first:].split('### ')[1:9]
        for case, (section, heading) in enumerate(zip(sections, headings), 151):
            self.assertTrue(section.startswith(heading + '\n\n'), 'case id %d' % case)
            body = section.split('\n\n', 1)[1]
            lines = body.rstrip('\n').splitlines()
            self.assertTrue(body.endswith('\n\n') and 1 <= len(lines) <= 3,
                            'case id %d' % case)
            self.assertTrue(all(line.startswith('- ') and '=' not in line for line in lines),
                            'case id %d' % case)
            self.assertTrue(redact.redact_text(section) == section, 'case id %d' % case)


if __name__ == '__main__':
    unittest.main()
