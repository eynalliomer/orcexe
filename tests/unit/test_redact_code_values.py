"""Code-value regressions; failures identify cases without echoing fixtures."""

from pathlib import Path
import sys
import unittest

SOURCE = Path(__file__).resolve().parents[2] / 'plugins' / 'orcexe' / 'src'
sys.path.insert(0, str(SOURCE))

from orcexe.redact import redact_text


MARKER = '[REDACTED:' + 'assignment]'
PASSWORD_NAME = 'pass' + 'word'
TOKEN_NAME = 'to' + 'ken'
SECRET_NAME = 'sec' + 'ret'
KEY_NAME = 'k' + 'ey'


class RedactCodeValuesTests(unittest.TestCase):
    def test_code_values_are_unchanged_and_idempotent(self):
        cases = [
            KEY_NAME + ' = ' + MARKER + ', plan_id, phase)',
            KEY_NAME + ' = ' + '{a: 1}',
            SECRET_NAME + ' = ' + MARKER + ', b]',
        ]
        for name in (PASSWORD_NAME, 'pass' + 'phrase', TOKEN_NAME, SECRET_NAME, 'api_' + KEY_NAME):
            for separator in ('=', ':', ':=', '=>'):
                for value in ('(a, b)', '[a, b]', '{a: 1}'):
                    cases.append(name + ' ' + separator + ' \t' + value)
        for case, text in enumerate(cases, 1):
            out = redact_text(text)
            self.assertTrue(out == text, 'preservation case id %d' % case)
            self.assertTrue(redact_text(out) == out, 'idempotence case id %d' % case)

    def test_quoted_and_bare_values_still_redact(self):
        for case, name in enumerate((PASSWORD_NAME, TOKEN_NAME, SECRET_NAME, 'api_' + KEY_NAME, KEY_NAME), 100):
            canary = 'CNRY' + str(case) + '0123456789'
            for quote in ('', '"', "'", '`'):
                values = [canary]
                if quote:
                    values.extend(opener + canary for opener in ('(', '[', '{'))
                for value in values:
                    prefix = name + ' = ' + quote
                    out = redact_text(prefix + value + quote)
                    self.assertTrue(canary not in out, 'value leak case id %d' % case)
                    self.assertTrue(out == prefix + MARKER + quote,
                                    'value marker case id %d' % case)

    def test_skipped_values_do_not_consume_nested_assignments(self):
        for case, (opener, closer) in enumerate((('(', ')'), ('[', ']'), ('{', '}')), 200):
            canary = 'CNRY' + str(case) + '0123456789'
            for outer in (PASSWORD_NAME, TOKEN_NAME, SECRET_NAME, 'api_' + KEY_NAME, KEY_NAME):
                for inner in (PASSWORD_NAME, TOKEN_NAME, SECRET_NAME, KEY_NAME):
                    prefix = outer + ' = ' + opener + 'a, ' + inner + '='
                    out = redact_text(prefix + canary + closer)
                    self.assertTrue(canary not in out, 'nested leak case id %d' % case)
                    self.assertTrue(out.startswith(prefix + MARKER),
                                    'nested marker case id %d' % case)
            # No comma may end the outer span before the inner header.
            prefix = PASSWORD_NAME + ' = ' + opener + SECRET_NAME + '='
            out = redact_text(prefix + canary + closer)
            self.assertTrue(canary not in out, 'cursor leak case id %d' % case)
            self.assertTrue(out.startswith(prefix + MARKER), 'cursor marker case id %d' % case)
        canary = 'CNRY' + '203' + '0123456789'
        prefix = SECRET_NAME + ' = ' + MARKER + ' {' + SECRET_NAME + ' = '
        out = redact_text(prefix + canary + '}')
        self.assertTrue(canary not in out, 'protected prefix leak case id 203')
        self.assertTrue(out == prefix + MARKER, 'protected prefix marker case id 203')
        self.assertTrue(redact_text(out) == out, 'nested idempotence case id 203')

    def test_auth_and_weak_values_next_to_code_values(self):
        code = SECRET_NAME + ' = ' + '{a: 1}'
        for case, name in enumerate(('Author' + 'ization', 'x-' + 'auth', 'au' + 'th', KEY_NAME), 300):
            canary = 'CNRY' + str(case) + '0123456789'
            kind = 'authorization' if case < 302 else 'assignment'
            prefix = name + ': '
            # Bracket values on auth and weak names retain their existing handling.
            for value in (canary, '[' + canary + ']'):
                out = redact_text(code + '\n' + prefix + value)
                self.assertTrue(canary not in out, 'adjacent leak case id %d' % case)
                self.assertTrue(out == code + '\n' + prefix + '[REDACTED:' + kind + ']',
                                'adjacent marker case id %d' % case)
        text = code + '\n' + KEY_NAME + ' = short77'
        self.assertTrue(redact_text(text) == text, 'weak preservation case id 304')

    def test_yaml_and_url_carriers_still_redact(self):
        for case, name in enumerate((PASSWORD_NAME, SECRET_NAME, KEY_NAME, 'Author' + 'ization'), 400):
            canary = 'CNRY' + str(case) + '0123456789'
            kind = 'authorization' if case == 403 else 'assignment'
            for block in ('', '|', '>'):
                prefix = name + ': ' + block + '\n'
                out = redact_text(prefix + '  [' + canary + ']\nstatus: ok')
                self.assertTrue(canary not in out, 'YAML leak case id %d' % case)
                self.assertTrue(out == prefix + '[REDACTED:' + kind + ']\nstatus: ok',
                                'YAML marker case id %d' % case)
        for case, separator in enumerate(('?', '#', '&'), 410):
            canary = 'CNRY' + str(case) + '0123456789'
            prefix = 'https:' + '//host.invalid/p' + separator + SECRET_NAME + '='
            out = redact_text(prefix + '[' + canary + ']')
            self.assertTrue(canary not in out, 'query leak case id %d' % case)
            self.assertTrue(out == prefix + MARKER, 'query marker case id %d' % case)
        canary = 'CNRY' + '413' + '0123456789'
        prefix = 'https:' + '//user:'
        suffix = '@' + 'host.invalid/p'
        out = redact_text(prefix + '[' + canary + ']' + suffix)
        self.assertTrue(canary not in out, 'userinfo leak case id 413')
        self.assertTrue(out == prefix + '[REDACTED:url_userinfo]' + suffix,
                        'userinfo marker case id 413')

    def test_provider_tokens_inside_skipped_values_still_redact(self):
        canary = 'gh' + 'p_' + ('Ab3d' + 'E5gH' + '7jK9' + 'mN2p' + 'Q4sT' + '6vW8' + 'yZ0c' + 'D1fG' + '3hJ5')
        for case, (opener, closer) in enumerate((('(', ')'), ('[', ']'), ('{', '}')), 500):
            prefix = SECRET_NAME + ' = ' + opener
            out = redact_text(prefix + canary + closer)
            self.assertTrue(canary not in out, 'provider leak case id %d' % case)
            self.assertTrue(out.startswith(prefix + '[REDACTED:'),
                            'provider marker case id %d' % case)

    def test_single_bracketed_tokens_redact_and_are_idempotent(self):
        case = 600
        for name in (PASSWORD_NAME, 'pass' + 'phrase', TOKEN_NAME, SECRET_NAME, 'api_' + KEY_NAME):
            for separator in ('=', ':', ':=', '=>'):
                for opener, closer in (('(', ')'), ('[', ']'), ('{', '}')):
                    for suffix in ('', ' ', '\t', '\n', '\r\n', ',', ';', '\u00a0'):
                        canary = 'CNRY' + str(case) + '0123456789'
                        prefix = name + ' ' + separator + ' \t' + opener
                        out = redact_text(prefix + canary + closer + suffix)
                        self.assertTrue(canary not in out, 'case id %d' % case)
                        self.assertTrue(out == prefix + MARKER + closer + suffix, 'case id %d' % case)
                        self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                        case += 1

    def test_code_like_bracket_values_remain_unchanged(self):
        case = 2000
        for name in (PASSWORD_NAME, 'pass' + 'phrase', TOKEN_NAME, SECRET_NAME, 'api_' + KEY_NAME):
            for separator in ('=', ':', ':=', '=>'):
                prefix = name + ' ' + separator + ' '
                for opener, closer in (('(', ')'), ('[', ']'), ('{', '}')):
                    inners = ('', 'a' + ',' + 'b', 'a' + ';' + 'b',
                              'a' + ' ' + 'b', 'a' + '\t' + 'b', 'a' + '\n' + 'b',
                              'a' + '\r' + 'b', 'a' + '\u00a0' + 'b',
                              'x' + '=' + 'y', 'x' + ':' + 'y',
                              'a' + '(' + 'b' + ')', 'a' + '[' + 'b' + ']',
                              'a' + '{' + 'b' + '}', MARKER)
                    values = [opener + inner + closer for inner in inners]
                    values.extend(opener + quote + 'a' + quote + closer for quote in ('"', "'", '`'))
                    values.extend((opener + 'a', opener + 'a' + '\n' + closer,
                                   opener + 'a' + '\r' + closer))
                    values.extend(opener + 'a' + other for other in (')', ']', '}') if other != closer)
                    values.extend(opener + 'a' + closer + tail
                                  for tail in ('(' + 'b' + ')', '.' + 'b', '[' + 'b' + ']', 'b', '=' + 'b'))
                    for value in values:
                        text = prefix + value
                        out = redact_text(text)
                        self.assertTrue(out == text, 'case id %d' % case)
                        self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                        case += 1

    def test_bracketed_guarded_tokens_and_existing_markers_are_preserved(self):
        case = 4000
        for separator in ('=', ':', ':=', '=>'):
            prefix = SECRET_NAME + ' ' + separator + ' '
            values = [MARKER, MARKER + ',' + ' b' + ']']
            for opener, closer in (('(', ')'), ('[', ']'), ('{', '}')):
                values.extend(opener + inner + closer
                              for inner in ('12' + '34', 'tr' + 'ue', 'no' + 'ne', 'x' + 'xx'))
            for value in values:
                text = prefix + value
                out = redact_text(text)
                self.assertTrue(out == text, 'case id %d' % case)
                self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                case += 1

    def test_other_bracket_value_paths_are_unchanged(self):
        case = 5000
        for separator in ('=', ':', ':=', '=>'):
            for opener, closer in (('(', ')'), ('[', ']'), ('{', '}')):
                canary = 'CNRY' + str(case) + '0123456789'
                value = opener + canary + closer
                for quote in ('"', "'", '`'):
                    prefix = SECRET_NAME + ' ' + separator + ' ' + quote
                    out = redact_text(prefix + value + quote)
                    self.assertTrue(out == prefix + MARKER + quote, 'case id %d' % case)
                    self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                    case += 1
                for name, kind in ((KEY_NAME, 'assignment'), ('Author' + 'ization', 'authorization')):
                    prefix = name + ' ' + separator + ' '
                    out = redact_text(prefix + value)
                    self.assertTrue(out == prefix + '[REDACTED:' + kind + ']', 'case id %d' % case)
                    self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                    case += 1
                for block in ('', '|', '>'):
                    prefix = SECRET_NAME + ': ' + block + '\n'
                    out = redact_text(prefix + '  ' + value + '\nstatus: ok')
                    self.assertTrue(out == prefix + MARKER + '\nstatus: ok', 'case id %d' % case)
                    self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                    case += 1


if __name__ == '__main__':
    unittest.main()
