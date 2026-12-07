"""Quoted-subscript call regressions without echoing sensitive fixtures."""

from pathlib import Path
import sys
import unittest

SOURCE = Path(__file__).resolve().parents[2] / 'plugins' / 'orcexe' / 'src'
sys.path.insert(0, str(SOURCE))

from orcexe.redact import redact_text


MARKER = '[REDACTED:' + 'assignment]'
CANARY = 'CNRY' + 'Ab3d' + 'E5gH' + '7jK9'
NAMES = ('session', 'cookie')


class RedactSubscriptArgTests(unittest.TestCase):
    def check_case(self, text, expected, case):
        out = redact_text(text)
        self.assertTrue(out == expected, 'case id %d' % case)
        self.assertTrue(redact_text(out) == out, 'case id %d' % case)

    def test_short_quoted_subscripts_are_preserved(self):
        case = 1
        for name in NAMES:
            for quote in ("'", '"'):
                for index in ('a', 'repo_path', 'item2', 'OWNER', '7', '_' * 40):
                    for padding in ('', ' \t'):
                        item = 'ctx.config[' + padding + quote + index + quote + padding + ']'
                        for value in ('factory(' + item + ')',
                                      'factory(' + item + ', owner)',
                                      'factory(owner, ' + item + ',)',
                                      'builders.issue(owner, holder = ' + item + ')'):
                            for separator in (' = ', '\t=\t'):
                                for suffix in ('', '\n', '\r\n', ' # explanation',
                                               ' // explanation\r\n'):
                                    text = name + separator + value + suffix
                                    self.check_case(text, text, case)
                                    case += 1

    def test_multiple_subscripts_and_argument_quote_styles_are_preserved(self):
        values = ("factory(cfg['repo_path'][\"name\"])",
                  "factory(cfg['repo_path'], cfg[\"name\"])",
                  "factory(cfg[\"repo_path\"], holder=cfg['name'])",
                  "factory(cfg['repo_path']['name'], holder=ctx.config[\"other\"])")
        for case, value in enumerate(values, 5000):
            for name in NAMES:
                text = name + ' = ' + value
                self.check_case(text, text, case)

    def test_sensitive_index_redacts_the_entire_call(self):
        case = 6000
        for name in NAMES:
            for quote in ("'", '"'):
                for template in ('factory(cfg[%s])',
                                 'getpass(cfg[%s])', 'getpass.getpass(cfg[%s])',
                                 'factory(cfg[%s], owner)',
                                 'factory(owner, holder=ctx.config[%s],)',
                                 'factory(cfg["repo_path"][%s])'):
                    value = template % (quote + CANARY + quote)
                    for suffix in ('', '\n', ' # explanation', ' // explanation\r\n'):
                        prefix = name + ' = '
                        self.check_case(prefix + value + suffix, prefix + MARKER + suffix, case)
                        case += 1

    def test_mixed_uppercase_digit_guard_covers_all_call_identifiers(self):
        for case, template in enumerate(('%s(cfg["repo_path"])',
                                         'ctx.%s(cfg["repo_path"])',
                                         'factory(%s["repo_path"])',
                                         'factory(cfg["repo_path"], holder=%s)',
                                         'factory(cfg["repo_path"], %s=owner)'), 7000):
            for name in NAMES:
                prefix = name + ' = '
                self.check_case(prefix + template % CANARY, prefix + MARKER, case)

    def test_plain_weak_sensitive_values_still_redact(self):
        for case, quote in enumerate(('', "'", '"', '`'), 8000):
            prefix = 'session = ' + quote
            self.check_case(prefix + CANARY + quote, prefix + MARKER + quote, case)

    def test_subscript_grammar_stays_narrow(self):
        values = ("factory(cfg[''])", "factory(cfg['" + 'a' * 41 + "'])",
                  "factory(cfg['repo-path'])", "factory(cfg['repo.path'])",
                  "factory(cfg['repo path'])", "factory(cfg[`repo_path`])",
                  "factory(cfg['repo_path\"])", "factory(cfg[repo_path])",
                  "factory(cfg ['repo_path'])", "factory(cfg['repo_path'].name)",
                  "factory(cfg[\n'repo_path'])", "factory(cfg['repo_path','name'])")
        for case, value in enumerate(values, 9000):
            text = 'cookie = ' + value
            out = redact_text(text)
            self.assertTrue(out != text and MARKER in out, 'case id %d' % case)
            self.assertTrue(redact_text(out) == out, 'case id %d' % case)

    def test_inner_assignments_and_trailing_comments_are_still_scanned(self):
        for case, name in enumerate(NAMES, 10000):
            prefix = name + " = factory(cfg['repo_path'], " + 'pass' + 'word='
            out = redact_text(prefix + 'owner)')
            self.assertTrue('owner' not in out and MARKER in out, 'case id %d' % case)
            self.assertTrue(redact_text(out) == out, 'case id %d' % case)
            for comment in ('#', '//'):
                prefix = name + " = factory(cfg['repo_path']) " + comment + ' session = '
                self.check_case(prefix + CANARY, prefix + MARKER, case)


if __name__ == '__main__':
    unittest.main()
