"""URL value regressions; assertion failures identify cases, never input values."""

from pathlib import Path
import re
import unittest

from orcexe import redact as redact_module
from orcexe.redact import redact_text


ROOT = Path(__file__).resolve().parents[2]


class QueryAtTests(unittest.TestCase):
    def test_percent_encoded_at_values_keep_url_structure(self):
        for case, (path, separator, suffix) in enumerate(
                (path, separator, suffix) for path in ('', '/p')
                for separator in ('?', '#') for suffix in ('', '&other=x')):
            prefix = 'https:' + '//h' + path + separator + 'next='
            value = ('a' + chr(64) + 'b.tld').replace(chr(64), '%40')
            output = redact_text(prefix + value + suffix)
            self.assertTrue(value not in output, 'encoded value leak case id %d' % case)
            self.assertTrue(output == prefix + '[REDACTED:pii]' + suffix,
                            'encoded URL structure case id %d' % case)
            self.assertTrue(redact_text(output) == output,
                            'encoded URL stability case id %d' % case)

    def test_percent_encoded_at_detector_yields_whole_original_value_once(self):
        for case, value in enumerate(('a%40b.tld', 'folder/(a%40b.tld)',
                                      'a%40b.tld,b%40c.tld')):
            prefix = 'before "https:' + '//h/p?next='
            text = prefix + value + '&other=x" after'
            expected = [(len(prefix), len(prefix) + len(value), 'email')]
            self.assertTrue(list(redact_module._url_emails(text)) == expected,
                            'encoded value offset case id %d' % case)
            self.assertTrue(redact_text(text) == prefix + '[REDACTED:pii]&other=x" after',
                            'encoded value boundary case id %d' % case)

    def test_percent_encoded_at_requires_domain_and_decodes_nothing_else(self):
        for case, (separator, value) in enumerate(
                (separator, value) for separator in ('?', '#')
                for value in ('100%40', 'a%40b', 'a%40b%2Etld', 'a%2540b.tld')):
            text = 'https:' + '//h/p' + separator + 'x=' + value
            self.assertTrue(redact_text(text) == text,
                            'encoded value exclusion case id %d' % case)

    def test_query_and_fragment_values_keep_url_structure(self):
        for case, (path, separator) in enumerate((('/p', '?'), ('', '?'),
                                                ('/p', '#'), ('', '#'))):
            prefix = 'https:' + '//h' + path + separator + 'next='
            value = 'a' + chr(64) + 'b.tld'
            output = redact_text(prefix + value)
            self.assertTrue(value not in output, 'URL value leak case id %d' % case)
            self.assertTrue(output == prefix + '[REDACTED:pii]',
                            'URL structure case id %d' % case)
            self.assertTrue(redact_text(output) == output, 'URL stability case id %d' % case)

    def test_all_values_in_multiple_parameters_are_redacted(self):
        for case, (path, separator, joiner) in enumerate(
                (path, separator, joiner) for path in ('', '/p')
                for separator in ('?', '#') for joiner in ('&', ';', '=')):
            prefix = 'https:' + '//h' + path + separator
            values = ['a' + chr(64) + 'b.tld', 'second+tag' + chr(64) + 'sub.b.tld']
            text = prefix + 'next=' + values[0] + joiner + 'other=' + values[1]
            output = redact_text(text)
            for value in values:
                self.assertTrue(value not in output, 'multi-value leak case id %d' % case)
            expected = prefix + 'next=[REDACTED:pii]' + joiner + 'other=[REDACTED:pii]'
            self.assertTrue(output == expected, 'multi-value structure case id %d' % case)

    def test_colonless_userinfo_cannot_consume_url_values(self):
        for case, separator in enumerate(('?', '#')):
            text = 'scheme:' + '//h' + separator + 'next=Fixture9' + chr(64) + 'b.tld'
            self.assertTrue(not any(kind == 'url_userinfo'
                                    for _, _, kind in redact_module._carriers(text)),
                            'colonless userinfo case id %d' % case)

    def test_colonless_userinfo_is_still_redacted_before_url_values(self):
        for case, (path, separator, userinfo) in enumerate(
                (path, separator, userinfo) for path in ('', '/p')
                for separator in ('?', '#') for userinfo in ('Fixture9Value', 'tiny')):
            value = 'a' + chr(64) + 'b.tld'
            suffix = chr(64) + 'host.invalid' + path + separator + 'next='
            text = 'https:' + '//' + userinfo + suffix + value
            output = redact_text(text)
            expected_userinfo = '[REDACTED:url_userinfo]' if userinfo != 'tiny' else userinfo
            expected = 'https:' + '//' + expected_userinfo + suffix + '[REDACTED:pii]'
            self.assertTrue(value not in output, 'userinfo value leak case id %d' % case)
            if userinfo != 'tiny':
                self.assertTrue(userinfo not in output, 'userinfo leak case id %d' % case)
                start = len('https:' + '//')
                self.assertTrue((start, start + len(userinfo), 'url_userinfo')
                                in list(redact_module._carriers(text)),
                                'userinfo carrier case id %d' % case)
            self.assertTrue(output == expected, 'userinfo structure case id %d' % case)

    def test_colon_passwords_keep_query_and_fragment_punctuation(self):
        for case, (userinfo, host) in enumerate((('admin:pw#', 'db.host/x'), ('u:p?q', 'h'),
                                                ('user:password#Fixture9Tail', 'host.invalid/path'),
                                                ('u:p?q', 'db.example.com'))):
            text = 'scheme:' + '//' + userinfo + chr(64) + host
            expected = ('scheme:' + '//' + userinfo.split(':', 1)[0]
                        + ':[REDACTED:url_userinfo]' + chr(64) + host)
            self.assertTrue(redact_text(text) == expected, 'colon password case id %d' % case)

    def test_ordinary_email_keeps_existing_marker(self):
        text = 'test.user+tag' + chr(64) + 'example.invalid'
        self.assertTrue(redact_text(text) == '[REDACTED:email]', 'ordinary marker case id 0')

    def test_value_detector_offsets_and_domain_rules(self):
        for case, value in enumerate(('a' + chr(64) + 'b.tld',
                                      'test.user+tag' + chr(64) + 'sub.domain.tld')):
            prefix = 'before "https:' + '//h/p?next=('
            text = prefix + value + ')" after'
            span = (len(prefix), len(prefix) + len(value), 'email')
            self.assertTrue(span in list(redact_module._detect(text)),
                            'value offset case id %d' % case)
            self.assertTrue((span[0], span[1], 'email') in list(redact_module._url_emails(text)),
                            'email detector offset case id %d' % case)
            self.assertTrue(redact_text(text) == prefix + '[REDACTED:pii])" after',
                            'value boundary case id %d' % case)
        for case, domain in enumerate(('b', '-b.tld', 'b-.tld', 'b.tld-x', 'b.tld:~/path')):
            text = 'https:' + '//h/p?next=a' + chr(64) + domain
            self.assertTrue(redact_text(text) == text, 'domain exclusion case id %d' % case)

    def test_url_value_email_has_no_path_lookbehind(self):
        for case, leading in enumerate(('/', 'folder/', '(')):
            prefix = 'https:' + '//h/p?next=' + leading
            value = 'a' + chr(64) + 'b.tld'
            output = redact_text(prefix + value)
            self.assertTrue(value not in output, 'value lookbehind leak case id %d' % case)
            self.assertTrue(output == prefix + '[REDACTED:pii]',
                            'value lookbehind structure case id %d' % case)

    def test_authority_and_path_exemptions_remain(self):
        for case, text in enumerate(('https:' + '//user' + chr(64) + 'host.invalid/p',
                                     'https:' + '//h/fixture' + chr(64) + 'example.invalid')):
            self.assertTrue(redact_text(text) == text, 'URL exemption case id %d' % case)


class QueryAtDocumentationTests(unittest.TestCase):
    def test_unreleased_entries_and_known_gap(self):
        changelog = (ROOT / 'CHANGELOG.md').read_text()
        headings = re.findall(r'^## (.+)$', changelog, re.M)
        self.assertTrue(headings[0] == 'Unreleased' and headings[1].startswith('0.5.0')
                        and headings[2].startswith('0.3.0'),
                        'release order case id 0')
        unreleased = changelog.split('## 0.3.0', 1)[0]
        entries = re.findall(r'^### (T\d+) — .+$', unreleased, re.M)
        required = ['T88', 'T87', 'T86', 'T85', 'T84', 'T83', 'T82', 'T81', 'T80', 'T79']
        for case, entry in enumerate(required):
            self.assertTrue(entry in entries, 'task entry presence case id %d' % case)
        indices = [entries.index(entry) for entry in required]
        self.assertTrue(all(left < right for left, right in zip(indices, indices[1:])),
                        'task entry order case id 0')
        numbers = [int(entry[1:]) for entry in entries]
        self.assertTrue(all(left > right for left, right in zip(numbers, numbers[1:])),
                        'descending task numbers case id 0')
        source = (ROOT / 'plugins/orcexe/src/orcexe/redact.py').read_text()
        self.assertTrue(not any('%40' in line and 'gap' in line.lower()
                                for line in source.splitlines() if line.lstrip().startswith('#')),
                        'encoded at gap case id 0')

    def test_t88_and_t87_unreleased_headings_are_present(self):
        changelog = (ROOT / 'CHANGELOG.md').read_text()
        unreleased = changelog.split('\n## 0.5.0', 1)[1].split('\n## ', 1)[0]
        headings = re.findall(r'^### .+$', unreleased, re.M)
        required = (
            '### T88 — Redact percent-encoded at signs in URL query/fragment email values.',
            '### T87 — Claude executor Bash allowlist reverted: '
            "executor processes run outside orcexe's OS sandbox",
        )
        for case, heading in enumerate(required):
            self.assertTrue(heading in headings, 'task heading presence case id %d' % case)

    def test_reason_details_load_defaults_and_skill_size(self):
        for case, name in enumerate(('README.md', 'plugins/orcexe/skills/orcexe/SKILL.md')):
            text = (ROOT / name).read_text()
            self.assertTrue('`red_first_missing`' in text and '`tests_only`' in text,
                            'test-only detail case id %d' % case)
            timeout = re.search(r'^\| `timeout` \| 1 \| (.+) \|$', text, re.M)
            self.assertTrue(timeout is not None and 'project-check' in timeout[1]
                            and '--resume' in timeout[1] and 'environmental' in timeout[1],
                            'gate timeout row case id %d' % case)
        readme = (ROOT / 'README.md').read_text()
        self.assertTrue('on by default' in readme and 'ORCEXE_LOAD_MAX=0' in readme
                        and '--load-max 0' in readme and 'threshold 5' in readme,
                        'load wait defaults case id 0')
        skill = (ROOT / 'plugins/orcexe/skills/orcexe/SKILL.md').read_text()
        self.assertTrue(len(skill.splitlines()) <= 160, 'skill size case id 0')
