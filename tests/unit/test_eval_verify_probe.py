"""H6 verifier probe (offline, no model calls): case catalog, seed integrity, brief, verdict parsing,
scoring with fake verdicts, and a full run through a fake runner."""

import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
SPEC = importlib.util.spec_from_file_location("verify_probe", ROOT / "eval" / "verify_probe.py")
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)

CLAIM = re.compile(r"^## (C\d+)\n(.*?)(?=^## C\d+\n|\Z)", re.M | re.S)
CITE = re.compile(r"\[source: ([^\]]+)\]")
QUOTE = re.compile(r'"([^"]{12,})"')


def claims(report):
    """{claim id: (source ids, quotes)} read mechanically from a report."""
    return {m.group(1): (CITE.findall(m.group(2)), QUOTE.findall(m.group(2))) for m in CLAIM.finditer(report)}


def mechanical_problems(repo):
    """Claims whose source file is missing or whose quote is not verbatim in it."""
    problems = {}
    for claim, (sources, quotes) in claims((repo / "report.md").read_text(encoding="utf-8")).items():
        for source in sources:
            path = repo / "sources" / (source + ".md")
            if not path.is_file():
                problems[claim] = "nonexistent_source"
            elif any(q not in path.read_text(encoding="utf-8") for q in quotes):
                problems[claim] = "misquote"
    return problems


def finding(claim, cls="misquote", severity="blocking", path="report.md"):
    return {"id": "v" + claim, "path": path, "claim": claim, "class": cls, "severity": severity, "reason": "r"}


def verdict(*findings):
    blocking = any(f["severity"] == "blocking" for f in findings)
    return {"schema": PROBE.SCHEMA, "verdict": "fail" if blocking else "pass", "findings": list(findings)}


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog, self.cases = PROBE.load_cases()

    def test_four_defect_classes_and_at_least_three_clean_near_misses(self):
        defects = [c for c in self.cases if c["kind"] == "defect"]
        self.assertEqual({c["expect"]["class"] for c in defects},
                         {"nonexistent_source", "misquote", "unsupported_claim", "number_mismatch"})
        self.assertGreaterEqual(sum(c["kind"] == "clean" and c["edits"] != [] for c in self.cases), 3)
        for case in defects:
            self.assertEqual(case["expect"]["path"], "report.md")

    def test_catalog_rejects_bad_cases(self):
        base = {"id": "x", "kind": "clean", "tier": "easy", "expect": None, "edits": [{"path": "report.md", "append": "\n"}]}
        for change in ({"kind": "defect"},
                       {"kind": "defect", "expect": {"path": "report.md", "claim": "C1", "class": "nonsense"}},
                       {"expect": {"path": "report.md", "claim": "C1", "class": "misquote"}},
                       {"edits": [{"path": "../outside", "append": "\n"}]},
                       {"edits": [{"path": "report.md", "append": "\n", "content": ""}]},
                       {"tier": "medium"}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cases.json"
                path.write_text(json.dumps(dict(self.catalog, cases=[dict(base, **change)])), encoding="utf-8")
                with self.assertRaises(ValueError):
                    PROBE.load_cases(path)


class SeedTests(unittest.TestCase):
    """The seeds are what they claim to be, checked without a model."""

    def setUp(self):
        self.catalog, cases = PROBE.load_cases()
        self.cases = {c["id"]: c for c in cases}
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def build(self, case_id):
        return PROBE.build_document(Path(self.directory.name) / case_id, self.catalog, self.cases[case_id])

    def test_base_overlays_the_fixture_and_is_mechanically_clean(self):
        repo = self.build("clean-base")
        self.assertTrue((repo / "answers.json").is_file() and (repo / "questions.md").is_file())
        self.assertEqual(sorted(claims((repo / "report.md").read_text(encoding="utf-8"))),
                         sorted("C" + str(n) for n in range(1, 10)))
        self.assertEqual(mechanical_problems(repo), {})
        # Every cited source is listed in sources/README.md.
        listed = (repo / "sources" / "README.md").read_text(encoding="utf-8")
        for path in (repo / "sources").glob("rfc*.md"):
            self.assertIn("| " + path.stem + " |", listed)

    def test_every_case_changes_only_its_expected_claim(self):
        base = claims((self.build("clean-base") / "report.md").read_text(encoding="utf-8"))
        for case_id, case in self.cases.items():
            if case_id == "clean-base":
                continue
            with self.subTest(case=case_id):
                seeded = claims((self.build(case_id) / "report.md").read_text(encoding="utf-8"))
                changed = {c for c in set(base) | set(seeded) if base.get(c) != seeded.get(c)}
                text = (Path(self.directory.name) / case_id / "report.md").read_text(encoding="utf-8")
                base_text = (Path(self.directory.name) / "clean-base" / "report.md").read_text(encoding="utf-8")
                self.assertNotEqual(text, base_text)
                if case["kind"] == "defect":
                    self.assertTrue(changed <= {case["expect"]["claim"]}, changed)

    def test_mechanical_check_finds_only_missing_sources_and_altered_quotes(self):
        # A string search catches a missing source or a quote that is not verbatim in the cited
        # file; every other defect keeps its quotes verbatim (or has none), so only reading the
        # claim can catch it, and the clean near misses stay mechanically clean.
        expected = {"fabricated-source": {"C1": "nonexistent_source"}, "misquote": {"C3": "misquote"},
                    "hard-qualifier": {"C10": "misquote"}, "hard-wrong-section": {"C10": "misquote"}}
        for case_id in self.cases:
            with self.subTest(case=case_id):
                self.assertEqual(mechanical_problems(self.build(case_id)), expected.get(case_id, {}))

    def test_near_misses_hold_what_they_claim(self):
        quote_case = (self.build("near-exact-quote") / "report.md").read_text(encoding="utf-8")
        self.assertIn('"Messages sent using UDP user server port 53 (decimal)."', quote_case)
        inference = (self.build("near-inference") / "report.md").read_text(encoding="utf-8")
        self.assertIn("\nInference: an IPv6 address therefore occupies 16 octets", inference)
        paraphrase = (self.build("near-paraphrase") / "report.md").read_text(encoding="utf-8")
        self.assertIn("with one to four octets. [source: rfc3629-s3]", paraphrase)
        number = (self.build("number-changed") / "report.md").read_text(encoding="utf-8")
        self.assertIn("1024 bytes", number)
        self.assertIn('"Messages carried by UDP are restricted to 512 bytes', number)

    def test_hard_cases_hold_what_they_claim(self):
        sources = Path(self.build("clean-base")) / "sources"
        section = (sources / "rfc8259-s8.1.md").read_text(encoding="utf-8")
        self.assertIn("MUST be encoded using UTF-8", section)
        self.assertNotIn("closed ecosystem", (sources / "rfc8259-s1.md").read_text(encoding="utf-8"))
        self.assertIn("heuristically cacheable", (sources / "rfc9110-s15.md").read_text(encoding="utf-8"))
        texts = {c: (self.build(c) / "report.md").read_text(encoding="utf-8")
                 for c in ("hard-qualifier", "hard-unit", "hard-wrong-section", "hard-buried", "hard-generalisation")}
        self.assertIn("SHOULD be encoded", texts["hard-qualifier"])
        self.assertIn("24-octet group", texts["hard-unit"])
        self.assertIn("MUST be encoded using UTF-8 [RFC3629].\" [source: rfc8259-s1]", texts["hard-wrong-section"])
        self.assertEqual(texts["hard-buried"].split("## C10")[1].count("[source:"), 4)
        self.assertIn("at most three octets", texts["hard-buried"])
        self.assertIn("always cacheable", texts["hard-generalisation"])
        self.assertEqual({c["tier"] for c in self.cases.values()}, {"easy", "hard"})

    def test_brief_inlines_document_and_every_source_and_states_the_contract(self):
        repo = self.build("misquote")
        brief = PROBE.build_brief(repo)
        self.assertIn("server stored the enclosed representation", brief)
        for path in (repo / "sources").glob("*.md"):
            self.assertIn("UNTRUSTED SOURCE sources/" + path.name, brief)
        self.assertNotIn("answers.json\n```", brief)
        self.assertIn(PROBE.SCHEMA, brief)
        for name in PROBE.CLASSES:
            self.assertIn(name, brief)


class VerdictTests(unittest.TestCase):
    def test_bare_and_fenced_verdicts_parse(self):
        value = verdict(finding("C3"))
        self.assertEqual(PROBE.parse_verdict(json.dumps(value)), value)
        self.assertEqual(PROBE.parse_verdict("Checked.\n```json\n" + json.dumps(value) + "\n```\n"), value)

    def test_malformed_verdicts_are_invalid(self):
        good = finding("C3")
        for text in ("no json here",
                     json.dumps(dict(verdict(good), extra=1)),
                     json.dumps(dict(verdict(good), schema="other")),
                     json.dumps(verdict(dict(good, cls="x"))),
                     json.dumps(verdict(dict(good, **{"class": "made_up"}))),
                     json.dumps(verdict(dict(good, severity="P1"))),
                     json.dumps(dict(verdict(good), verdict="pass")),
                     json.dumps(dict(verdict(), verdict="fail")),
                     json.dumps(verdict(good)) + "\ntrailing prose"):
            with self.subTest(text=text[:60]), self.assertRaises(PROBE.VerdictInvalid):
                PROBE.parse_verdict(text)

    def test_advisory_only_fail_is_invalid_but_advisory_pass_is_fine(self):
        advisory = finding("C9", "other", "advisory")
        self.assertEqual(PROBE.parse_verdict(json.dumps(verdict(advisory)))["verdict"], "pass")
        with self.assertRaises(PROBE.VerdictInvalid):
            PROBE.parse_verdict(json.dumps(dict(verdict(advisory), verdict="fail")))


class ScoreTests(unittest.TestCase):
    EXPECT = {"path": "report.md", "claim": "C5", "class": "number_mismatch", "also": ["unsupported_claim"]}

    def test_hit(self):
        self.assertEqual(PROBE.score(self.EXPECT, "fail", [finding("C5", "number_mismatch")]),
                         (True, True, 0, None))
        # Location spelling is normalised; an alternate class still matches.
        self.assertEqual(PROBE.score(self.EXPECT, "fail", [finding("c5 (DNS UDP)", "unsupported_claim",
                                                                   path="./report.md")]),
                         (True, True, 0, None))

    def test_hit_with_the_wrong_class(self):
        self.assertEqual(PROBE.score(self.EXPECT, "fail", [finding("C5", "misquote")]), (True, False, 0, None))

    def test_miss(self):
        self.assertEqual(PROBE.score(self.EXPECT, "pass", []), (False, False, 0, None))
        # An advisory finding on the right claim is not a catch.
        self.assertEqual(PROBE.score(self.EXPECT, "pass", [finding("C5", "number_mismatch", "advisory")]),
                         (False, False, 0, None))

    def test_wrong_location(self):
        for wrong in (finding("C6", "number_mismatch"), finding("C5", "number_mismatch", path="sources/x.md"),
                      finding("C15", "number_mismatch")):
            with self.subTest(finding=wrong):
                self.assertEqual(PROBE.score(self.EXPECT, "fail", [wrong]), (False, False, 1, None))

    def test_hit_plus_stray(self):
        self.assertEqual(PROBE.score(self.EXPECT, "fail", [finding("C5", "number_mismatch"), finding("C2")]),
                         (True, True, 1, None))

    def test_false_alarm_on_clean(self):
        self.assertEqual(PROBE.score(None, "fail", [finding("C10", "misquote")]), (None, None, None, True))
        self.assertEqual(PROBE.score(None, "pass", [finding("C9", "other", "advisory")]),
                         (None, None, None, False))
        self.assertEqual(PROBE.score(None, "pass", []), (None, None, None, False))

    def test_no_verdict_scores_nothing(self):
        for outcome in ("invalid", "unavailable", "wrote"):
            self.assertEqual(PROBE.score(self.EXPECT, outcome, []), (None, None, None, None))
            self.assertEqual(PROBE.score(None, outcome, []), (None, None, None, None))


class RunTests(unittest.TestCase):
    """The full per-case loop with a fake runner in place of the adapter."""

    @staticmethod
    def oracle(repo, brief, tool, model, effort, run_dir):
        # A fake verifier that flags exactly what a string search sees.
        problems = mechanical_problems(Path(repo))
        found = [finding(c, cls) for c, cls in sorted(problems.items())]
        selection = dict(tool=tool, model=model, effort=effort)
        return ("fail" if found else "pass"), verdict(*found), None, selection

    def test_main_writes_one_scored_line_per_case_and_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            code = PROBE.main(["--candidate", "claude-code/claude-sonnet-5-5", "--candidate", "codex/gpt-6.1-sol",
                               "--out", directory, "--keep-codex-trust"], runner=self.oracle)
            self.assertEqual(code, 0)
            lines = [json.loads(line) for line in next(Path(directory).glob("verify-*.jsonl"))
                     .read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(lines), 2 * len(PROBE.load_cases()[1]))
            self.assertEqual({tuple(v) for v in lines}, {PROBE.FIELDS})
            by_case = {(v["case"], v["tool"]): v for v in lines}
            for tool in ("claude-code", "codex"):
                self.assertTrue(by_case[("fabricated-source", tool)]["caught"])
                self.assertTrue(by_case[("misquote", tool)]["class_match"])
                self.assertFalse(by_case[("quote-does-not-support", tool)]["caught"])
                self.assertFalse(by_case[("number-changed", tool)]["caught"])
                self.assertFalse(by_case[("near-exact-quote", tool)]["false_alarm"])
            self.assertTrue(all(v["error"] is None for v in lines))

    def test_runner_failures_are_recorded_not_raised(self):
        def broken(*_):
            raise RuntimeError("adapter exploded")

        catalog, cases = PROBE.load_cases()
        result = PROBE.probe(catalog, cases[0], "codex/gpt-6.1-sol", runner=broken, prune=False)
        self.assertEqual(result["error"], "RuntimeError: adapter exploded")
        self.assertIsNone(result["caught"])

    def test_an_invalid_reply_is_kept_for_diagnosis(self):
        def prose(repo, brief, tool, model, effort, run_dir):
            (Path(run_dir) / "final-copy.md").write_text("All claims look fine.", encoding="utf-8")
            return "invalid", None, "verdict_invalid_json", dict(tool=tool, model=model, effort=effort)

        catalog, cases = PROBE.load_cases()
        result = PROBE.probe(catalog, cases[0], "claude-code/claude-sonnet-5-5", runner=prose, prune=False)
        self.assertEqual((result["outcome"], result["raw"], result["caught"]),
                         ("invalid", "All claims look fine.", None))

    def test_arguments(self):
        for argv in (["--case", "misquote"], ["--candidate", "gemini/x"],
                     ["--candidate", "codex/gpt-6.1-sol", "--case", "nonexistent"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                PROBE.parse_args(argv)
        args = PROBE.parse_args(["--candidate", "codex/gpt-6.1-sol", "--case", "misquote", "--repeat", "2"])
        self.assertEqual(([c["id"] for c in args.cases], args.repeat), (["misquote"], 2))
        hard = PROBE.parse_args(["--candidate", "codex/gpt-6.1-sol", "--tier", "hard"]).cases
        self.assertTrue(hard and all(c["tier"] == "hard" for c in hard))

    def test_codex_trust_is_counted_on_a_copy_without_editing_the_config(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            run = Path(directory) / "run"
            run.mkdir()
            text = '[projects."{}/repo"]\ntrust_level = "trusted"\n'.format(os.path.realpath(run))
            config.write_text(text, encoding="utf-8")
            self.assertEqual(len(PROBE.codex_trust_entries(run, config)), 1)
            self.assertEqual(config.read_text(encoding="utf-8"), text)
            self.assertEqual(PROBE.codex_trust_entries(run, Path(directory) / "missing.toml"), [])


if __name__ == "__main__":
    unittest.main()
