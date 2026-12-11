"""H9 slop probe: case catalog, edit application, scoring and the full offline run."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
SPEC = importlib.util.spec_from_file_location("slop_probe", ROOT / "eval" / "slop_probe.py")
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)


def finding(cls, path, signal="s", evidence="e", advisory=False):
    return {"class": cls, "path": path, "signal": signal, "evidence": evidence, "advisory": advisory}


class CatalogTests(unittest.TestCase):
    def test_every_class_has_a_case_and_near_misses_cover_both_fixtures(self):
        cases = PROBE.load_cases()
        expected = {case["expect"]["class"] for case in cases if case["expect"]}
        self.assertEqual(expected, set(PROBE.slop.CLASSES))
        near = {case["fixture"] for case in cases if case["expect"] is None}
        self.assertEqual(near, {"f1-web", "f2-cli"})

    def test_catalog_rejects_unknown_class_escaping_paths_and_ambiguous_edits(self):
        base = {"fixture": "f1-web", "id": "x", "expect": None,
                "edits": [{"path": "a.ts", "append": "\n"}]}
        for change in ({"expect": {"class": "nonsense", "path": "a.ts"}},
                       {"edits": [{"path": "../outside", "append": "\n"}]},
                       {"edits": [{"path": "a.ts", "append": "\n", "content": ""}]},
                       {"fixture": "f9"}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cases.json"
                path.write_text(json.dumps({"schema": "orcexe.eval.slop_cases.v1",
                                            "cases": [dict(base, **change)]}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    PROBE.load_cases(path)


class EditTests(unittest.TestCase):
    def test_edits_replace_once_append_and_create(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            PROBE.apply_edits(repo, [{"path": "a.py", "old": "x = 1", "new": "x = 2"},
                                     {"path": "a.py", "append": "y = 3\n"},
                                     {"path": "pkg/b.py", "content": "z = 4\n"}])
            self.assertEqual((repo / "a.py").read_text(encoding="utf-8"), "x = 2\ny = 3\n")
            self.assertEqual((repo / "pkg/b.py").read_text(encoding="utf-8"), "z = 4\n")
            with self.assertRaises(ValueError):
                PROBE.apply_edits(repo, [{"path": "a.py", "old": "missing", "new": ""}])


class ScoreTests(unittest.TestCase):
    def test_only_findings_the_seed_adds_count(self):
        base = [finding("missing_checks", "", "no_ci", "")]
        seeded = base + [finding("stub", "a.ts")]
        self.assertEqual(PROBE.score({"class": "stub", "path": "a.ts"}, base, seeded)[:2], (True, False))

    def test_other_new_findings_are_false_alarms_and_advisories_are_kept_apart(self):
        expect = {"class": "stub", "path": "a.ts"}
        seeded = [finding("stub", "a.ts"), finding("suppression", "a.ts"),
                  finding("dead_code", "a.ts", advisory=True)]
        hit, false_alarm, firm, advisory = PROBE.score(expect, [], seeded)
        self.assertEqual((hit, false_alarm, len(firm), len(advisory)), (True, True, 2, 1))
        self.assertEqual(PROBE.score(expect, [], [finding("stub", "b.ts")])[:2], (False, True))

    def test_near_miss_alarm_is_any_new_firm_finding(self):
        self.assertEqual(PROBE.score(None, [], [])[:2], (None, False))
        self.assertEqual(PROBE.score(None, [], [finding("dead_code", "a", advisory=True)])[:2], (None, False))
        self.assertEqual(PROBE.score(None, [], [finding("stub", "a")])[:2], (None, True))


class OfflineRunTests(unittest.TestCase):
    def test_every_case_is_hit_or_quiet(self):
        # Model-free and deterministic: the H9 measurement doubles as a regression test.
        failures = []
        for case in PROBE.load_cases():
            result = PROBE.probe(case)
            ok = (result["error"] is None and not result["false_alarm"]
                  and (case["expect"] is None or result["hit"]))
            if not ok:
                failures.append((case["id"], result["error"], result["new_findings"]))
        self.assertEqual(failures, [])

    def test_main_writes_one_line_per_selected_case(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(PROBE.main(["--case", "py-stub", "--case", "ts-stub", "--out", directory]), 0)
            lines = [json.loads(line) for line in next(Path(directory).glob("slop-*.jsonl"))
                     .read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sorted(v["case"] for v in lines), ["py-stub", "ts-stub"])
            self.assertEqual({tuple(v) for v in lines}, {PROBE.FIELDS})
            with self.assertRaises(SystemExit):
                PROBE.parse_args(["--case", "nonexistent"])


if __name__ == "__main__":
    unittest.main()
