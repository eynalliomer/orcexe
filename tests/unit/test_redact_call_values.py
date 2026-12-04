"""Simple-call regressions; failures identify cases without echoing fixtures."""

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
STRONG_NAMES = (PASSWORD_NAME, 'pass' + 'phrase', 'pass' + 'wd', TOKEN_NAME, SECRET_NAME,
                'api_' + KEY_NAME, 'access_' + TOKEN_NAME, 'creden' + 'tials')


class RedactCallValuesTests(unittest.TestCase):
    def check_case(self, text, expected, case):
        out = redact_text(text)
        self.assertTrue(out == expected, 'case id %d' % case)
        self.assertTrue(redact_text(out) == out, 'case id %d' % case)

    def test_simple_calls_are_preserved(self):
        case = 1
        values = ('make_key()', 'ctx.issue()', 'factory(owner)',
                  'factory(owner, files, holder=ctx.dispatch_id)',
                  'builders.vault.issue_record(owner, files, holder=ctx.dispatch_id)',
                  '_factory(_owner, ctx.item2, holder = ctx.Dispatch, )',
                  'Factory(item2)', 'factory(owner2, OWNER)',
                  'factory(\towner,\tfiles,\tholder\t=\tctx.dispatch_id,\t)',
                  'factory( \t )', 'fallback_getpass(prompt, stream)',
                  '_raw_input(prompt, stream, input=input)')
        for name in STRONG_NAMES:
            for separator in (' = ', '\t=\t', ' \t=\t '):
                for value in values:
                    for suffix in ('', ' \t', '\n', '\r\n', '\r \t',
                                   ' # explanation', ' // explanation\r\n'):
                        text = name + separator + value + suffix
                        self.check_case(text, text, case)
                        case += 1
        text = KEY_NAME + ' = make_key()'
        self.check_case(text, text, case)

    def test_other_value_shapes_still_redact(self):
        case = 5000
        for name in STRONG_NAMES:
            for template in ('holder.%s', '%s("literal")', "%s('literal')",
                             '%s(`literal`)', '%s(17, owner)',
                             '%s(inner(owner))', '%s([owner])',
                             '%s({owner})', '%s(owner + other)',
                             '%s(owner', '%s(owner\n)',
                             '%s(owner); next_step()', '%s(owner).value',
                             '%s(owner) + other', '%s(owner)[index]',
                             '%s(owner),', '%s(owner);',
                             '%s(owner) /* explanation */',
                             '%s(owner) unexplained', '%s(owner,, other)',
                             '%s (owner)', '%s(,)', '%s(owner holder=ctx.item)'):
                text = name + ' = ' + template % 'factory'
                out = redact_text(text)
                self.assertTrue(out != text and MARKER in out, 'case id %d' % case)
                self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                case += 1
                canary = 'CNRY' + str(case) + '0123456789'
                value = template % canary
                out = redact_text(name + ' = ' + value)
                self.assertTrue(canary not in out, 'case id %d' % case)
                self.assertTrue(MARKER in out, 'case id %d' % case)
                self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                case += 1
            for quote in ('"', "'", '`'):
                canary = 'CNRY' + str(case) + '0123456789'
                prefix = name + ' = ' + quote
                self.check_case(prefix + 'factory(' + canary + ')' + quote,
                                prefix + MARKER + quote, case)
                case += 1

    def test_non_call_values_and_assignment_separators_still_redact(self):
        case = 6000
        for name in STRONG_NAMES:
            self.check_case(name + ' = ctx.dispatch_id', name + ' = ' + MARKER, case)
            case += 1
            for separator in ('=', '= ', ' =', ': ', ' : ', ' := ', ' => '):
                canary = 'CNRY' + str(case) + '0123456789'
                prefix = name + separator
                out = redact_text(prefix + 'factory(' + canary + ')')
                self.assertTrue(canary not in out, 'case id %d' % case)
                self.assertTrue(MARKER in out, 'case id %d' % case)
                self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                case += 1
            # Lowercase identifiers prove spacing is required independently of
            # the mixed uppercase/digit guard used by the canaries above.
            for separator in ('=', '= ', ' =', ': ', ' := ', ' => '):
                prefix = name + separator
                self.check_case(prefix + 'factory(owner)', prefix + MARKER, case)
                case += 1

    def test_mixed_uppercase_digit_identifier_pieces_still_redact(self):
        case = 7000
        for template in ('%s()', 'ctx.%s()', 'factory(%s)',
                         'factory(ctx.%s)', 'factory(holder=%s)',
                         'factory(%s=owner)'):
            canary = 'CNRY' + str(case) + '0123456789'
            prefix = PASSWORD_NAME + ' = '
            out = redact_text(prefix + template % canary)
            self.assertTrue(canary not in out, 'case id %d' % case)
            self.assertTrue(out == prefix + MARKER, 'case id %d' % case)
            self.assertTrue(redact_text(out) == out, 'case id %d' % case)
            case += 1

    def test_nested_strong_keyword_values_are_scanned(self):
        case = 8000
        for outer in STRONG_NAMES:
            for inner in STRONG_NAMES:
                for separator in ('=', ' = '):
                    prefix = outer + ' = factory(owner, ' + inner + separator
                    text = prefix + 'ctx.dispatch_id)'
                    out = redact_text(text)
                    self.assertTrue(out != text and MARKER in out, 'case id %d' % case)
                    self.assertTrue('ctx.dispatch_id' not in out, 'case id %d' % case)
                    self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                    case += 1
                # The outer call itself matches even with a strong argument as
                # its first argument, so it must leave the scanner cursor alone.
                prefix = outer + ' = factory(' + inner + '='
                text = prefix + 'owner)'
                out = redact_text(text)
                self.assertTrue(out != text and MARKER in out, 'case id %d' % case)
                self.assertTrue('owner' not in out, 'case id %d' % case)
                self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                case += 1

    def test_trailing_comments_are_scanned(self):
        case = 9000
        provider = 'gh' + 'p_' + ('Ab3d' + 'E5gH' + '7jK9' + 'mN2p' + 'Q4sT' + '6vW8' + 'yZ0c' + 'D1fG' + '3hJ5')
        for comment in ('#', '//'):
            for name in STRONG_NAMES:
                prefix = name + ' = factory(owner) ' + comment + ' '
                out = redact_text(prefix + provider)
                self.assertTrue(provider not in out, 'case id %d' % case)
                self.assertTrue(out.startswith(prefix + '[REDACTED:'), 'case id %d' % case)
                self.assertTrue(redact_text(out) == out, 'case id %d' % case)
                case += 1
                canary = 'CNRY' + str(case) + '0123456789'
                prefix += SECRET_NAME + ' = '
                self.check_case(prefix + canary, prefix + MARKER, case)
                case += 1

    def test_auth_handling_and_existing_exemptions_are_preserved(self):
        case = 10000
        for name in ('Author' + 'ization', 'authenti' + 'cation', 'x-' + 'auth'):
            prefix = name + ' = '
            self.check_case(prefix + 'factory(owner)',
                            prefix + '[REDACTED:' + 'authorization]', case)
            case += 1
        for value in ('getpass("Prompt: ")', 'getpass.getpass("Prompt: ")', 'str'):
            text = PASSWORD_NAME + ' = ' + value
            self.check_case(text, text, case)
            case += 1

    def test_long_argument_and_whitespace_runs(self):
        space = ' \t' * 4096
        values = ('factory(' + space + ')',
                  'factory(owner' + space + ')',
                  'factory(owner,' + space + ')',
                  'factory(holder' + space + '=' + space + 'ctx.dispatch_id)',
                  'factory(' + 'ctx.owner, ' * 2048 + 'files)',
                  'factory(' + 'ctx.' * 2048 + 'owner)')
        for case, value in enumerate(values, 11000):
            text = TOKEN_NAME + ' = ' + value + space + '# explanation'
            self.check_case(text, text, case)
            text = TOKEN_NAME + ' = ' + value + space + 'other'
            out = redact_text(text)
            self.assertTrue(out != text and MARKER in out, 'case id %d' % case)
            self.assertTrue(redact_text(out) == out, 'case id %d' % case)


if __name__ == '__main__':
    unittest.main()
