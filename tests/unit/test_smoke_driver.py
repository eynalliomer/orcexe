"""Run the smoke driver as a subprocess, including fixture-only faults."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.unit._timing import roomy


ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "tests/tools/smoke.py"
FAKES = ROOT / "tests/fixtures/fake-cli"
STEPS = ("install", "doctor", "do", "uninstall")


class SmokeDriverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="smoke-driver-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.caller_home = self.root / "caller-home"
        self.caller_home.mkdir()
        for name in (".codex", ".claude", ".cursor", ".gemini", ".cache"):
            directory = self.caller_home / name
            directory.mkdir()
            (directory / "sentinel").write_text("preserve " + name, encoding="utf-8")
        self.original = self.snapshot()
        self.env = dict(os.environ, HOME=str(self.caller_home),
                        USERPROFILE=str(self.caller_home),
                        CODEX_HOME=str(self.caller_home / ".codex"),
                        CLAUDE_CONFIG_DIR=str(self.caller_home / ".claude"),
                        CURSOR_CONFIG_DIR=str(self.caller_home / ".cursor"),
                        XDG_CACHE_HOME=str(self.caller_home / ".cache"),
                        ORCEXE_STATE_DIR=str(self.caller_home / ".cache/orcexe"),
                        PYTHONDONTWRITEBYTECODE="1")
        self.env.pop("ORCEXE_SMOKE_FAKE_DIR", None)

    def snapshot(self):
        return {str(path.relative_to(self.caller_home)): path.read_bytes() if path.is_file() else None
                for path in self.caller_home.rglob("*")}

    def invoke(self, *args):
        result = subprocess.run([sys.executable, "-I", "-B", str(DRIVER), *args],
                                cwd=str(self.root), env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=roomy(180))
        self.assertEqual(result.stderr, "", result)
        self.assertEqual(self.snapshot(), self.original, "caller configuration was changed")
        return result

    def json_result(self, *args):
        result = self.invoke("--json", *args)
        report = json.loads(result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)
        self.assertEqual(list(report["steps"]), list(STEPS))
        for step in report["steps"].values():
            self.assertIn(step["status"], ("PASS", "FAIL", "NOT_SEEN"))
            self.assertTrue(step["detail"])
        root = Path(report["root"])
        self.addCleanup(shutil.rmtree, root, True)
        self.assertEqual(root.exists(), report["kept"], report)
        return result, report

    def fake_copy(self, prefix):
        directory = self.root / "fake-cli"
        shutil.copytree(FAKES, directory, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        codex = directory / "codex"
        codex.write_text("#!/usr/bin/env python3\n" + prefix + "\n" + codex.read_text(encoding="utf-8"),
                         encoding="utf-8")
        self.env["ORCEXE_SMOKE_FAKE_DIR"] = str(directory)
        return directory

    def test_normal_human_and_json_have_four_passes_and_cleanup(self):
        human = self.invoke()
        self.assertEqual(human.returncode, 0, human.stdout)
        human_statuses = {}
        for line in human.stdout.splitlines()[:4]:
            step, value = line.split(": ", 1)
            human_statuses[step] = value.split(" ", 1)[0]
        self.assertEqual(human_statuses, dict.fromkeys(STEPS, "PASS"))
        workspace = human.stdout.split("Workspace: ", 1)[1].removesuffix(" (removed)\n")
        self.assertFalse(Path(workspace).exists())
        result, report = self.json_result()
        self.assertEqual(result.returncode, 0, report)
        self.assertEqual({name: step["status"] for name, step in report["steps"].items()}, human_statuses)

    def test_keep_uses_only_private_paths_and_shipped_fake_tools(self):
        log = self.root / "environments.jsonl"
        prefix = (
            "import sys\n"
            "startup_bytecode = sys.dont_write_bytecode\n"
            "import json, os\n"
            "with open({!r}, 'a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps(dict(binary=__file__, argv=sys.argv[1:], "
            "env=dict(os.environ), bytecode=sys.dont_write_bytecode, "
            "startup_bytecode=startup_bytecode)) + '\\n')\n"
        ).format(str(log))
        directory = self.fake_copy(prefix)
        for name in ("claude", "agent"):
            fake = directory / name
            fake.write_text("#!/usr/bin/env python3\n" + prefix + fake.read_text(encoding="utf-8"),
                            encoding="utf-8")
        trap = self.root / "unwanted-tool-used"
        poisoned = self.root / "caller-bin"
        poisoned.mkdir()
        for name in ("codex", "claude", "agent", "agy", "gemini", "git"):
            binary = poisoned / name
            binary.write_text("#!" + sys.executable + "\nfrom pathlib import Path\n"
                              "Path({!r}).touch()\nraise SystemExit(99)\n".format(str(trap)))
            binary.chmod(0o700)
        self.env.update(PATH=str(poisoned), ORCEXE_BIN_CODEX=str(poisoned / "codex"),
                        ORCEXE_BIN_CLAUDE_CODE=str(poisoned / "claude"),
                        ORCEXE_BIN_CURSOR=str(poisoned / "agent"),
                        ORCEXE_FAKE_SCENARIO="auth-missing", ORCEXE_NO_SANDBOX="1",
                        OPENAI_API_KEY="<placeholder>", GEMINI_API_KEY="<placeholder>")
        result, report = self.json_result("--keep")
        self.assertEqual(result.returncode, 0, report)
        root = Path(report["root"])
        home = root / "home"
        self.assertFalse((home / ".claude/plugins/orcexe").exists())
        self.assertTrue((home / ".cache/orcexe/env.json").is_file())
        # Production gates remove PYTHON* variables. Even with -E the private
        # interpreter must suppress bytecode before any project imports run.
        python = root / "bin" / ("python3.cmd" if os.name == "nt" else "python3")
        probe = subprocess.run(
            [str(python), "-E", "-c", "import sys; print(sys.dont_write_bytecode)"],
            cwd=str(root), env=self.env, capture_output=True, text=True, timeout=roomy(30))
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.strip(), "True")
        self.assertFalse(list(root.rglob("*.pyc")))
        self.assertFalse(list(directory.rglob("*.pyc")))
        self.assertFalse(trap.exists(), "a caller-provided tool was executed")
        records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({Path(record["binary"]).name for record in records}, {"codex", "claude", "agent"})
        self.assertTrue(any("exec" in record["argv"] for record in records))
        for record in records:
            env = record["env"]
            self.assertEqual(Path(record["binary"]).parent, directory)
            self.assertEqual(env["PATH"], str(root / "bin"))
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertTrue(record["bytecode"])
            self.assertTrue(record["startup_bytecode"])
            for name in ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "CURSOR_CONFIG_DIR",
                         "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "USERPROFILE"):
                if name in env:
                    self.assertIn(home, (Path(env[name]), *Path(env[name]).parents), (name, env))
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual({p.name for p in (root / "bin").iterdir()} -
                         {"python3", "git", "bwrap", "codex", "claude", "agent",
                          "python3.cmd", "git.cmd", "bwrap.cmd", "codex.cmd", "claude.cmd", "agent.cmd"}, set())
        run = next((root / "repo/.orcexe/runs").iterdir())
        gate = json.loads((run / "gate.json").read_text())
        self.assertEqual(gate["verdict"], "accepted", gate)
        status = (run / "status.md").read_text()
        if "isolation:none" in gate["warnings"]:
            self.assertIn("Verdict: unverified", status)
            self.assertIn("Failed check: isolation_unavailable", status)
            self.assertEqual(report["steps"]["do"]["detail"], "unverified (sandbox: none)")
        else:
            self.assertIn("Verdict: accepted", status)
            self.assertIn("accepted (sandbox:", report["steps"]["do"]["detail"])

    def test_broken_fake_exec_fails_and_still_uninstalls_and_cleans(self):
        self.fake_copy("import sys\nif 'exec' in sys.argv:\n    raise SystemExit(9)\n")
        result, report = self.json_result()
        self.assertNotEqual(result.returncode, 0, report)
        self.assertEqual({name: step["status"] for name, step in report["steps"].items()},
                         dict(install="PASS", doctor="PASS", do="FAIL", uninstall="PASS"))

    def test_broken_probe_marks_do_not_seen_and_uninstalls_even_with_keep(self):
        self.fake_copy("raise SystemExit(9)\n")
        result, report = self.json_result("--keep")
        self.assertNotEqual(result.returncode, 0, report)
        self.assertEqual({name: step["status"] for name, step in report["steps"].items()},
                         dict(install="PASS", doctor="FAIL", do="NOT_SEEN", uninstall="PASS"))
        self.assertFalse((Path(report["root"]) / "home/.claude/plugins/orcexe").exists())

    def test_success_stream_without_edit_is_not_a_pass(self):
        self.fake_copy("import os\nos.environ.pop('ORCEXE_FAKE_EDIT_TEXT', None)\n")
        result, report = self.json_result()
        self.assertNotEqual(result.returncode, 0, report)
        self.assertEqual(report["steps"]["do"]["status"], "FAIL", report)
        self.assertEqual(report["steps"]["uninstall"]["status"], "PASS", report)

    def test_missing_fixtures_fail_setup_and_remove_workspace(self):
        self.env["ORCEXE_SMOKE_FAKE_DIR"] = str(self.root / "missing-fakes")
        result, report = self.json_result()
        self.assertNotEqual(result.returncode, 0, report)
        self.assertEqual({name: step["status"] for name, step in report["steps"].items()},
                         dict(install="FAIL", doctor="NOT_SEEN", do="NOT_SEEN", uninstall="NOT_SEEN"))
        self.assertIn("missing fake fixture", report["steps"]["install"]["detail"])


if __name__ == "__main__":
    unittest.main()
