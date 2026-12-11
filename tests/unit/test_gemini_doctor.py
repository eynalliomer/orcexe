"""Informational Gemini diagnostics with private homes and fake-only PATHs."""

import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from orcexe import doctor, fsio, proc
from orcexe.adapters.gemini import GeminiAdapter
from tests.unit._timing import roomy, scaled


EMAIL = "@".join(("fixture", "example.invalid"))


class GeminiDoctorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="gemini-doctor-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        env = {name: os.environ[name] for name in
               ("SystemRoot", "SYSTEMROOT", "WINDIR", "PATHEXT", "ComSpec")
               if name in os.environ}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), PATH=str(self.bin),
                   ORCEXE_STATE_DIR=str(self.home / "state"), PYTHONDONTWRITEBYTECODE="1")
        self.patch(mock.patch.dict(os.environ, env, clear=True))
        self.patch(mock.patch.object(doctor, "_prerequisites", side_effect=lambda *args, **kwargs: (
            [doctor._line("git.worktree", "prereq", "pass", "git 2.40.0")],
            "linux-x86_64", "3.11.0", True)))
        self.patch(mock.patch.object(doctor, "_trust_check", return_value=
                   doctor._line("trust", "env", "info", "trust ledger: outside a Git repository")))
        self.usable = True
        original = doctor._adapter

        def adapter(tool, quick=False, **options):
            result = original(tool, quick, **options)
            result.detect = mock.Mock(return_value=dict(present=self.usable, version="1.0.0", min_ok=True))
            self.patch(mock.patch.object(result, "auth_status", return_value=dict(state="ok", method="subscription")))
            result.list_models = mock.Mock(return_value=dict(models=[]))
            result.quota = mock.Mock(return_value=dict(windows=[], allowed=None, source="none"))
            return result

        self.patch(mock.patch.object(doctor, "_adapter", side_effect=adapter))

    def patch(self, patch):
        result = patch.start()
        self.addCleanup(patch.stop)
        return result

    def fake(self, name="agy", payload="Fetching available models...\ngemini-4-carbon-low\tGemini 4 Carbon (Low)\n", delay=0):
        script = self.bin / (name + "-cli.py" if os.name == "nt" else name)
        script.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, sys, time\n"
            "with open({!r}, 'a') as log:\n"
            "    log.write(json.dumps(dict(binary={!r}, argv=sys.argv[1:], env=dict(os.environ), "
            "stdin=sys.stdin.read())) + '\\n')\n"
            "time.sleep({!r})\n"
            "sys.stdout.write({!r})\n"
            "sys.stderr.write('fixture-private-diagnostic\\n')\n".format(
                str(self.calls), name, delay, payload), encoding="utf-8")
        script.chmod(0o755)
        if os.name == "nt":
            (self.bin / (name + ".cmd")).write_text(
                '@echo off\n"{}" "{}" %*\n'.format(sys.executable, script))

    def log(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def report(self, **options):
        options.setdefault("no_cache", True)
        return doctor.run_doctor(repo=self.root, **options)[0]

    def gemini_check(self, report, state):
        checks = [c for c in report["checks"] if c["id"].startswith("gemini")]
        self.assertEqual(checks, [doctor._line("gemini.auth", "auth", "info", "GeminiAdapter state: " + state)])
        doctor.validate_env(report)
        self.assertIn("INFO  GeminiAdapter state: " + state, doctor.human_report(report))

    def test_states_leave_existing_tools_checks_and_summary_severity_unchanged(self):
        baseline = self.report()
        self.gemini_check(baseline, "missing")
        for name, payload, state in (
                ("gemini", json.dumps(dict(loggedIn=True, userEmail=EMAIL)), "installed_no_auth"),
                ("agy", "Fetching available models...\ngemini-test\tGemini Test", "ready"),
                ("agy", "", "installed_no_auth"),
                ("agy", '{"loggedIn": false}', "installed_no_auth"),
                ("agy", "malformed fixture-private-output", "installed_no_auth")):
            with self.subTest(binary=name, state=state):
                self.fake(name, payload)
                report = self.report()
                self.gemini_check(report, state)
                self.assertEqual(doctor.TOOLS, ("codex", "claude-code", "cursor"))
                self.assertEqual(report["tools"], baseline["tools"])
                self.assertEqual([c for c in report["checks"] if c["id"] != "gemini.auth"],
                                 [c for c in baseline["checks"] if c["id"] != "gemini.auth"])
                self.assertEqual(report["summary"], baseline["summary"])
                serialized = json.dumps(report) + doctor._cache_path().read_text() + doctor.human_report(report)
                for private in (EMAIL, "fixture-private-output", "fixture-private-diagnostic",
                                str(self.home), str(self.bin)):
                    self.assertNotIn(private, serialized)
        self.assertEqual([c["binary"] for c in self.log()], ["agy", "agy", "agy", "agy"])
        for call in self.log():
            self.assertEqual(call["argv"], ["models"])
            self.assertEqual(call["stdin"], "")
            self.assertEqual(call["env"]["HOME"], str(self.home))
            self.assertEqual(call["env"]["PATH"], str(self.bin))

    def test_ready_gemini_does_not_make_an_executor_usable(self):
        self.fake()
        self.usable = False
        report = self.report()
        self.gemini_check(report, "ready")
        self.assertEqual(next(c for c in report["checks"] if c["id"] == "tools.usable")["status"], "fail")
        self.assertEqual(report["summary"]["fail"], 1)
        self.assertEqual([t["tool"] for t in report["tools"]], ["codex", "claude-code", "cursor"])
        changed = copy.deepcopy(report)
        changed["tools"][0]["tool"] = "gemini"
        with self.assertRaises(ValueError):
            doctor.validate_env(changed)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.doctor_command(SimpleNamespace(
                quick=False, tool=None, no_cache=True, json=True)), 1)

    def test_only_auth_status_called_and_exceptions_or_invalid_states_are_private(self):
        for raw in (dict(state="ready"), dict(state="private-state", userEmail=EMAIL),
                    None, RuntimeError(EMAIL + " fixture-private-exception")):
            with self.subTest(raw=raw):
                adapter = mock.Mock(spec=GeminiAdapter)
                if isinstance(raw, Exception):
                    adapter.auth_status.side_effect = raw
                else:
                    adapter.auth_status.return_value = raw
                with mock.patch.object(doctor, "GeminiAdapter", return_value=adapter):
                    report = self.report()
                self.gemini_check(report, "ready" if raw == dict(state="ready") else "missing")
                self.assertEqual(adapter.method_calls, [mock.call.auth_status()])
                self.assertNotIn("fixture", json.dumps(report) + doctor._cache_path().read_text())

    def test_environment_excludes_names_before_reading_values(self):
        excluded = (*doctor._ENV_WARN, "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID", "CODEX_SANDBOX",
                    "GEMINI_API_KEY", "gemini_api_key")

        class NamesOnly(dict):
            def __getitem__(self, name):
                if name in excluded:
                    raise AssertionError("private environment value read")
                return super().__getitem__(name)

        env = NamesOnly(dict(os.environ, **dict.fromkeys(excluded, "fixture-private-key")))
        with mock.patch.object(doctor.os, "environ", env), \
                mock.patch.object(doctor, "GeminiAdapter", wraps=GeminiAdapter) as constructor:
            check = doctor._gemini_check()
        self.assertEqual(check["message"], "GeminiAdapter state: missing")
        passed = constructor.call_args.kwargs["env"]
        self.assertIsNot(passed, env)
        self.assertTrue(set(excluded).isdisjoint(passed))
        self.assertEqual(passed["PATH"], str(self.bin))
        self.fake()
        with mock.patch.dict(os.environ, dict.fromkeys(excluded, "fixture-private-key")):
            self.assertEqual(doctor._gemini_check()["message"], "GeminiAdapter state: ready")
        self.assertTrue(set(excluded).isdisjoint(self.log()[0]["env"]))

    def test_auth_budget_is_capped_and_expired_deadline_does_not_resolve_binary(self):
        for deadline, expected in ((10.125, .125), (100, 1)):
            with self.subTest(deadline=deadline), \
                    mock.patch.object(doctor.time, "monotonic", return_value=10), \
                    mock.patch.object(doctor, "GeminiAdapter") as constructor:
                constructor.return_value.auth_status.return_value = dict(state="ready")
                doctor._gemini_check(deadline=deadline, budget_scale=.1)
                self.assertEqual(constructor.call_args.kwargs["auth_timeout_s"], expected)
        with mock.patch.object(doctor.time, "monotonic", return_value=10), \
                mock.patch.object(doctor, "GeminiAdapter") as constructor:
            check = doctor._gemini_check(deadline=10)
        constructor.assert_not_called()
        self.assertEqual(check["message"], "GeminiAdapter state: missing")

    def test_stalled_probe_respects_total_deadline_without_warning(self):
        baseline = self.report()
        self.fake(delay=roomy())
        runner = proc.run
        budgets = []

        def run(argv, **options):
            budgets.append(options["timeout_s"])
            return runner(argv, **options)

        total = scaled(.2)
        gemini_check = doctor._gemini_check
        shared = []
        probe_started = []

        def check(**options):
            # Only the Gemini probe gets the short total: with it as the shared
            # doctor total, full-suite load timed out the earlier checks too and
            # changed the summary. Record the shared deadline run_doctor passes,
            # then give the probe the short total from its own start.
            shared.append(options["deadline"])
            probe_started.append(time.monotonic())
            options["deadline"] = probe_started[0] + total
            return gemini_check(**options)

        full = doctor._BUDGET_S["total"]
        started = time.monotonic()
        with mock.patch.object(proc, "run", side_effect=run), \
                mock.patch.object(doctor, "_gemini_check", side_effect=check):
            report = self.report()
        finished = time.monotonic()
        self.assertEqual(len(shared), 1)
        self.assertIsNotNone(shared[0])
        self.assertTrue(started + full <= shared[0] <= probe_started[0] + full)
        self.assertLess(finished - probe_started[0], total + roomy(2))
        self.assertEqual(len(budgets), 1)
        self.assertGreater(budgets[0], 0)
        self.assertLessEqual(budgets[0], total)
        self.gemini_check(report, "installed_no_auth")
        self.assertEqual(report["summary"], baseline["summary"])

    def test_cache_and_selected_quick_reports_preserve_one_check(self):
        self.fake()
        for options in ({}, dict(quick=True, tool="cursor")):
            with self.subTest(options=options):
                fresh = self.report(**options)
                self.gemini_check(fresh, "ready")
                with mock.patch.object(doctor, "GeminiAdapter", side_effect=AssertionError("cached probe")):
                    cached, used = doctor.run_doctor(repo=self.root, **options)
                self.assertTrue(used)
                self.assertEqual(cached, fresh)
                legacy = copy.deepcopy(fresh)
                legacy["checks"] = [c for c in legacy["checks"] if c["id"] != "gemini.auth"]
                legacy["summary"]["info"] -= 1
                fsio.atomic_write_json(doctor._cache_path(), legacy)
                refreshed, used = doctor.run_doctor(repo=self.root, **options)
                self.assertFalse(used)
                self.gemini_check(refreshed, "ready")


if __name__ == "__main__":
    unittest.main()
