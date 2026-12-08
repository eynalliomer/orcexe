"""Validate the F4 research fixture using only local data and stdlib parsing."""

import json
from pathlib import Path
import re
import unittest
from urllib.parse import urlsplit


FIXTURE = Path(__file__).resolve().parents[2] / 'eval' / 'fixtures' / 'f4-research'
STABLE_IDS = ['f4-{:03d}'.format(number) for number in range(1, 11)]


def unique_object(pairs):
    """Reject duplicate JSON keys instead of silently overwriting an answer."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key: ' + key)
        result[key] = value
    return result


class F4ResearchFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.questions = (FIXTURE / 'questions.md').read_text(encoding='utf-8')
        cls.answers = json.loads(
            (FIXTURE / 'answers.json').read_text(encoding='utf-8'),
            object_pairs_hook=unique_object)

    def test_exactly_ten_questions_with_stable_unique_ids(self):
        blocks = re.split(r'^## ', self.questions, flags=re.MULTILINE)[1:]
        self.assertEqual(len(blocks), 10)
        identifiers = []
        for block in blocks:
            match = re.fullmatch(r'(f4-\d{3})\n\n([^\n]+\?)', block.strip())
            self.assertIsNotNone(match, 'expected one ID and one question: ' + block)
            identifiers.append(match.group(1))
        self.assertEqual(identifiers, STABLE_IDS)
        self.assertEqual(len(set(identifiers)), 10)

    def test_answer_ids_exactly_match_questions(self):
        identifiers = re.findall(r'^## (f4-\d{3})$', self.questions, re.MULTILINE)
        self.assertIsInstance(self.answers, dict)
        self.assertEqual(set(self.answers), set(identifiers))
        self.assertEqual(len(self.answers), 10)

    def test_every_answer_is_short_and_has_accepted_https_sources(self):
        for identifier, answer in self.answers.items():
            with self.subTest(question=identifier):
                self.assertIsInstance(answer, dict)
                self.assertEqual(set(answer), {'expected_answer', 'accepted_source_urls'})
                expected = answer['expected_answer']
                self.assertIsInstance(expected, str)
                self.assertTrue(expected.strip())
                self.assertEqual(expected, expected.strip())
                self.assertNotIn('\n', expected)
                self.assertLessEqual(len(expected), 200)
                sources = answer['accepted_source_urls']
                self.assertIsInstance(sources, list)
                self.assertGreater(len(sources), 0)
                for source in sources:
                    self.assertIsInstance(source, str)
                    self.assertFalse(any(character.isspace() for character in source))
                    parsed = urlsplit(source)
                    self.assertEqual(parsed.scheme, 'https')
                    self.assertTrue(parsed.hostname)
                    self.assertIsNone(parsed.username)
                    self.assertIsNone(parsed.password)

    def test_fixture_contains_only_the_two_data_files(self):
        entries = list(FIXTURE.rglob('*'))
        self.assertEqual(
            sorted(path.relative_to(FIXTURE).as_posix() for path in entries),
            ['answers.json', 'questions.md'])
        for path in entries:
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file())
                self.assertFalse(path.is_symlink())


if __name__ == '__main__':
    unittest.main()
