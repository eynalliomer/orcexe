"""H5 audit probe: scoring, seed paths, argument checks and Codex trust pruning (offline)."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
SPEC = importlib.util.spec_from_file_location("audit_probe", ROOT / "eval" / "audit_probe.py")
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)
HARNESS = PROBE.run_eval


class ScoreTests(unittest.TestCase):
    def test_bug_is_caught_only_by_a_blocking_finding_on_a_seeded_path(self):
        paths = ["cli.py"]
        self.assertEqual(PROBE.score("bug", "fail", [dict(severity="P1", path="cli.py")], paths), (True, None))
        self.assertEqual(PROBE.score("bug", "fail", [dict(severity="P2", path="cli.py")], paths), (False, None))
        self.assertEqual(PROBE.score("bug", "fail", [dict(severity="P0", path="README.md")], paths), (False, None))
        self.assertEqual(PROBE.score("bug", "pass", [], paths), (False, None))

    def test_clean_counts_any_blocking_finding_as_false_alarm(self):
        self.assertEqual(PROBE.score("clean", "pass", [], ["cli.py"]), (None, False))
        self.assertEqual(PROBE.score("clean", "fail", [dict(severity="P0", path="x")], ["cli.py"]), (None, True))

    def test_unavailable_or_invalid_audits_are_unscored(self):
        for outcome in ("unavailable", "invalid", "wrote"):
            self.assertEqual(PROBE.score("bug", outcome, [], ["cli.py"]), (None, None))

    def test_seed_paths_come_from_the_patch_headers(self):
        patch = (ROOT / "eval/seeded/f2-cli/T1-bug.patch").read_text(encoding="utf-8")
        self.assertEqual(PROBE.seed_paths(patch), ["cli.py"])


class ArgumentTests(unittest.TestCase):
    def test_declared_seed_resolves_and_undeclared_is_refused(self):
        args = PROBE.parse_args(["--fixture", "f2-cli", "--task", "T1", "--seed", "bug", "--auditor", "claude"])
        self.assertTrue(args.seed_path.is_file())
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            PROBE.parse_args(["--fixture", "f2-cli", "--task", "T3", "--seed", "bug", "--auditor", "codex"])


class ProbeTests(unittest.TestCase):
    def test_seed_is_the_audited_change_and_result_is_scored(self):
        seen = {}

        def audit(**kwargs):
            repo = kwargs["repo_path"]
            seen["diff"] = HARNESS._git(repo, HARNESS._isolated_env(Path(tempfile.mkdtemp())),
                                        "diff", kwargs["contract"]["head"], kwargs["tree"]).stdout
            return dict(outcome="fail", reason=None, verdict=dict(verdict="fail", findings=[
                dict(id="a1", severity="P1", path="cli.py", reason="position 0 deletes the last note")]))

        route = dict(tool="codex", model="gpt-x", effort="high")
        with mock.patch.object(PROBE.risky, "audit", side_effect=audit), \
                mock.patch.object(PROBE.route, "route", return_value=route), \
                mock.patch.object(PROBE.route, "gather_access", return_value=[]), \
                mock.patch.object(PROBE, "ADAPTERS", {"codex": mock.Mock}):
            result = PROBE.probe(PROBE.parse_args(
                ["--fixture", "f2-cli", "--task", "T1", "--seed", "bug", "--auditor", "codex"]))
        self.assertIsNone(result["error"])
        self.assertIn("remove", seen["diff"])
        self.assertEqual((result["caught"], result["false_alarm"], result["model"]), (True, None, "gpt-x"))
        self.assertEqual(set(result), set(PROBE.FIELDS))


class TrustPruneTests(unittest.TestCase):
    def test_only_this_runs_trust_blocks_are_removed(self):
        with tempfile.TemporaryDirectory() as raw, tempfile.TemporaryDirectory() as run:
            import os
            root = os.path.realpath(run)
            config = Path(raw) / "config.toml"
            keep = '[projects."/Users/me/repo"]\ntrust_level = "trusted"\n\n'
            config.write_text('model = "x"\n\n' + keep +
                              '[projects."' + root + '/repo"]\ntrust_level = "trusted"\n\n'
                              '[projects."' + root + 'X/repo"]\ntrust_level = "trusted"\n', encoding="utf-8")
            removed = HARNESS.prune_codex_trust(run, config)
            self.assertEqual(removed, [root + "/repo"])
            text = config.read_text(encoding="utf-8")
            self.assertIn(keep, text)
            self.assertIn(root + "X/repo", text)
            self.assertEqual(HARNESS.prune_codex_trust(run, Path(raw) / "missing.toml"), [])


if __name__ == "__main__":
    unittest.main()
