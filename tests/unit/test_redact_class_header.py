"""Declaration-header regressions without echoing sensitive fixtures."""

from pathlib import Path
import sys
import unittest

SOURCE = Path(__file__).resolve().parents[2] / 'plugins' / 'orcexe' / 'src'
sys.path.insert(0, str(SOURCE))

from orcexe.redact import redact_text


MARKER = '[REDACTED:' + 'assignment]'
PASSWORD_NAME = 'pass' + 'word'
CANARY = 'CNRY' + 'Ab3dE5gH7jK9mN2p'


class RedactClassHeaderTests(unittest.TestCase):
    def check_case(self, text, expected, case):
        out = redact_text(text)
        self.assertTrue(out == expected, 'case id %d' % case)
        self.assertTrue(redact_text(out) == out, 'case id %d' % case)

    def test_full_isolation_session_block_is_preserved(self):
        source = (SOURCE / 'orcexe' / 'isolation.py').read_text(encoding='utf-8')
        start = source.index('class Session:')
        end = source.index('\n\n\ndef guarded(', start)
        text = source[start:end]
        self.assertTrue('def poison(' in text and 'ledger.write_marker(' in text)
        self.check_case(text, text, 1)

    def test_unquoted_declaration_headers_preserve_indented_bodies(self):
        case = 100
        for declaration in ('class', 'def'):
            for indent in ('', '    ', '\t', ' \t'):
                for gap in (' ', '\t', ' \t'):
                    for name in ('Session', PASSWORD_NAME.capitalize()):
                        text = (indent + declaration + gap + name + ':\n'
                                + indent + '    @property\n'
                                + indent + '    def mode(self):\n'
                                + indent + '        return self.used\n')
                        self.check_case(text, text, case)
                        case += 1

    def test_plain_session_colon_header_still_redacts(self):
        for case, indent in enumerate(('', '    ', '\t'), 200):
            prefix = indent + 'Session:\n'
            self.check_case(prefix + indent + '    ' + CANARY + '\n',
                            prefix + MARKER + '\n', case)

    def test_ordinary_assignments_and_existing_markers_still_work(self):
        self.check_case(PASSWORD_NAME + ': ' + CANARY,
                        PASSWORD_NAME + ': ' + MARKER, 300)
        self.check_case(PASSWORD_NAME + ': ' + MARKER,
                        PASSWORD_NAME + ': ' + MARKER, 301)
        self.check_case('session = ' + CANARY, 'session = ' + MARKER, 302)

    def test_declaration_exemption_requires_exact_unquoted_colon_prefix(self):
        case = 400
        for declaration in ('class', 'def'):
            for quote in ('"', "'", '`'):
                prefix = declaration + ' ' + quote + PASSWORD_NAME + quote + ': '
                self.check_case(prefix + CANARY, prefix + MARKER, case)
                case += 1
            for separator in (' = ', ' := ', ' => '):
                prefix = declaration + ' ' + PASSWORD_NAME + separator
                self.check_case(prefix + CANARY, prefix + MARKER, case)
                case += 1
        for prefix in ('subclass ', '# class ', 'text def ', 'classical ', 'define '):
            prefix += PASSWORD_NAME + ': '
            self.check_case(prefix + CANARY, prefix + MARKER, case)
            case += 1

    def test_sensitive_assignments_inside_declarations_are_still_scanned(self):
        for case, declaration in enumerate(('class', 'def'), 500):
            prefix = declaration + ' Session:\n    ' + PASSWORD_NAME + ' = '
            self.check_case(prefix + CANARY + '\n', prefix + MARKER + '\n', case)


if __name__ == '__main__':
    unittest.main()
