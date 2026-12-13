"""Decision 044: reports label routes as the shipped role-table prior."""

import unittest
from unittest import mock

from orcexe import doctor, route


class PriorNoteTests(unittest.TestCase):
    def test_note_names_as_of_and_evidence_from_the_shipped_table(self):
        roles = route.load_roles()
        note = route.prior_note()
        self.assertIn(roles.as_of, note)
        self.assertIn(roles.evidence, note)
        self.assertIn('starting estimate', note)

    def test_unloadable_table_still_gives_a_label(self):
        with mock.patch.object(route, 'load_roles', side_effect=ValueError('bad')):
            self.assertIn('starting estimate', route.prior_note())

    def test_doctor_human_report_carries_the_label(self):
        data = dict(checks=[], summary={s: 0 for s in doctor.STATUSES})
        self.assertIn('Role table: Routes are a starting estimate', doctor.human_report(data))


if __name__ == '__main__':
    unittest.main()
