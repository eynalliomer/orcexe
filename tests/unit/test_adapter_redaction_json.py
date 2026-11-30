"""Structured final replies stay parseable; diagnostics retain text redaction."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'plugins' / 'orcexe' / 'src'))

from orcexe import mapping, proc, redact, task_l1
from orcexe.adapters import base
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

    def test_changelog_starts_unreleased_with_t93_above_t90(self):
        text = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        prefix = ('## Unreleased\n\n### T93 — Redact structured model replies field by field '
                  'so quoted secret-like names cannot break JSON parsing.\n\n'
                  '### T90 — File-set leases in the ledger (groundwork for two parallel writers).')
        self.assertTrue(text.startswith(prefix), 'case id 90')


if __name__ == '__main__':
    unittest.main()
