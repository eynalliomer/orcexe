"""Brief format acceptance and renderer round-trip checks, with no I/O."""

import unittest

from orcexe.brief import render_brief, validate_brief


VALID = '''## Problem

Teams need a bounded brief.

## Users

Project owners.

## Done criteria

- The brief can be validated.

## Constraints

Pure strings only.

## Out of scope

Command integration.

## Assumptions

Input is Markdown.
'''


class ValidateBriefTests(unittest.TestCase):
    def test_one_through_five_done_bullets(self):
        for count in range(1, 6):
            for marker in ('- ', '* '):
                text = VALID.replace('- The brief can be validated.',
                                     '\n'.join(marker + 'Criterion ' + str(i) for i in range(count)))
                with self.subTest(count=count, marker=marker):
                    self.assertEqual(validate_brief(text), [])

    def test_each_missing_heading_has_its_own_problem_code(self):
        for title in ('Problem', 'Users', 'Done criteria', 'Constraints',
                      'Out of scope', 'Assumptions'):
            with self.subTest(title=title):
                self.assertEqual(validate_brief(VALID.replace('## ' + title, '### ' + title)),
                                 ['missing_heading'])

    def test_wrong_order_is_distinct_from_missing(self):
        text = VALID.replace('## Problem', '## Users').replace(
            '## Users\n\nProject owners.', '## Problem\n\nProject owners.')
        self.assertEqual(validate_brief(text), ['heading_order'])

    def test_duplicate_heading_is_rejected(self):
        self.assertEqual(validate_brief(VALID + '\n## Users\n'), ['heading_order'])

    def test_zero_done_bullets(self):
        text = VALID.replace('- The brief can be validated.', 'The brief can be validated.')
        self.assertEqual(validate_brief(text), ['done_empty'])

    def test_six_done_bullets(self):
        text = VALID.replace('- The brief can be validated.', '\n'.join(['- Criterion'] * 6))
        self.assertEqual(validate_brief(text), ['done_too_many'])

    def test_done_item_length_excludes_marker_and_counts_characters(self):
        for length, expected in ((199, []), (200, ['done_item_too_long']),
                                 (201, ['done_item_too_long'])):
            with self.subTest(length=length):
                text = VALID.replace('- The brief can be validated.', '* ' + 'ş' * length)
                self.assertEqual(validate_brief(text), expected)

    def test_total_length_boundary_counts_characters(self):
        text = VALID + 'ş' * (8000 - len(VALID))
        self.assertEqual(validate_brief(text), [])
        self.assertEqual(validate_brief(text + 'ş'), ['too_long'])

    def test_bullets_only_count_inside_done_section(self):
        text = VALID.replace('Project owners.', '\n'.join(['- User'] * 6)).replace(
            'Pure strings only.', '* ' + 'x' * 200)
        self.assertEqual(validate_brief(text), [])
        self.assertEqual(validate_brief(text.replace('- The brief can be validated.', '1. Criterion')),
                         ['done_empty'])

    def test_other_heading_ends_done_section(self):
        for heading in ('## Details', '# Details'):
            with self.subTest(heading=heading):
                text = VALID.replace('- The brief can be validated.', heading + '\n- Elsewhere')
                self.assertEqual(validate_brief(text), ['done_empty'])

    def test_markdown_heading_whitespace_closing_hashes_and_crlf(self):
        text = VALID.replace('## ', '  ##\t').replace('Problem\n', 'Problem ##  \n')
        self.assertEqual(validate_brief(text.replace('\n', '\r\n')), [])

    def test_reports_multiple_problems_once_in_stable_order(self):
        text = VALID.replace('## Users', '### Users').replace(
            '- The brief can be validated.', '\n'.join(['- ' + 'x' * 200] * 6))
        text += 'x' * 8000
        self.assertEqual(validate_brief(text),
                         ['missing_heading', 'done_too_many', 'done_item_too_long', 'too_long'])


class RenderBriefTests(unittest.TestCase):
    def fields(self):
        # Reverse mapping order deliberately: output follows the brief format.
        return {'Assumptions': 'Input is Markdown.', 'Out of scope': 'Command integration.',
                'Constraints': 'Pure strings only.', 'Done criteria': ['The brief can be validated.'],
                'Users': 'Project owners.', 'Problem': 'Teams need a bounded brief.'}

    def test_renders_six_sections_in_order_and_round_trips(self):
        fields = self.fields()
        self.assertEqual(render_brief(fields), VALID)
        self.assertEqual(validate_brief(render_brief(fields)), [])
        self.assertEqual(fields, self.fields())

    def test_round_trip_with_five_bullets_and_multiline_sections(self):
        fields = self.fields()
        fields['Done criteria'] = ['Criterion ' + str(i) for i in range(5)]
        fields['Problem'] = 'First paragraph.\n\nSecond paragraph.'
        fields['Assumptions'] = ''
        text = render_brief(fields)
        self.assertEqual(validate_brief(text), [])
        self.assertIn('First paragraph.\n\nSecond paragraph.', text)
        self.assertIn('- Criterion 4\n', text)

    def test_rejects_invalid_content_instead_of_rendering_invalid_brief(self):
        for items, expected in (([], 'done_empty'), (['Criterion'] * 6, 'done_too_many'),
                                (['x' * 200], 'done_item_too_long')):
            fields = self.fields()
            fields['Done criteria'] = items
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, expected):
                render_brief(fields)
        fields = self.fields()
        fields['Problem'] = 'x' * 8000
        with self.assertRaisesRegex(ValueError, 'too_long'):
            render_brief(fields)

    def test_missing_section_and_wrong_field_types(self):
        fields = self.fields()
        del fields['Users']
        with self.assertRaises(KeyError):
            render_brief(fields)
        for section, value in (('Done criteria', 'Criterion'), ('Done criteria', [1]),
                               ('Problem', ['Problem'])):
            fields = self.fields()
            fields[section] = value
            with self.subTest(section=section, value=value), self.assertRaises(TypeError):
                render_brief(fields)
