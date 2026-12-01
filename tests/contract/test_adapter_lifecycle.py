"""Pin the shared lifecycle without requiring a Git checkout of the source."""

import ast
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest import mock

from tests.contract._reference_adapter import ADAPTERS, ADAPTER_OPTIONS, ROOT
from tests.unit._timing import roomy, scaled
from tests.unit.test_gitutil import GitFixture
from orcexe import fsio, proc, redact
from orcexe.adapters import RunRequest
from orcexe.adapters import base, claude_code, cursor
from orcexe.manifest import load_manifest


# Codex delegates its lifecycle to base; the other adapters import the helpers.
LIFECYCLES = {
    "codex": (base, "Adapter", "run", "codex.yaml", "codex", "gpt-6-luna"),
    "claude-code": (claude_code, "ClaudeCodeAdapter", "_run", "claude.yaml",
                    "claude", "claude-sonnet-5-5"),
    "cursor": (cursor, "CursorAdapter", "_run", "cursor.yaml", "agent",
               "claude-haiku-5-5"),
}
ARTIFACT_ORDER = ("events.jsonl", "final.md", "stderr.txt", "result.json")
FAKE = ROOT / "tests" / "fixtures" / "fake-cli"


class AdapterLifecycleSourceTests(unittest.TestCase):
    def test_lifecycle_calls_shared_redactors(self):
        for name, (module, class_name, method_name, *_) in LIFECYCLES.items():
            with self.subTest(adapter=name):
                tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
                classes = [node for node in tree.body
                           if isinstance(node, ast.ClassDef) and node.name == class_name]
                self.assertEqual(len(classes), 1, name + ": lifecycle class missing")
                methods = [node for node in classes[0].body
                           if isinstance(node, ast.FunctionDef) and node.name == method_name]
                self.assertEqual(len(methods), 1, name + ": lifecycle method missing")
                method = methods[0]

                if module is not base:
                    self.assertTrue(any(
                        isinstance(node, ast.ImportFrom)
                        and node.module == "orcexe.adapters.base"
                        and any(alias.name == "_redact_final"
                                and (alias.asname or alias.name) == "_redact_final"
                                for alias in node.names)
                        for node in tree.body),
                        name + ": _redact_final not imported from orcexe.adapters.base")

                self.assertTrue(any(
                    isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "final_text"
                            for target in node.targets)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "_redact_final"
                    for node in ast.walk(method)),
                    name + ": final text not passed through base._redact_final")

                def writes_redacted_stderr(node):
                    if not (isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Name)
                            and node.func.id == "safe_write_text" and len(node.args) >= 2):
                        return False
                    path, value = node.args[:2]
                    return (isinstance(path, ast.Subscript)
                            and isinstance(path.slice, ast.Constant)
                            and path.slice.value == "stderr_tail_path"
                            and isinstance(value, ast.Call)
                            and isinstance(value.func, ast.Attribute)
                            and isinstance(value.func.value, ast.Name)
                            and value.func.value.id == "redact"
                            and value.func.attr == "redact_text"
                            and any(isinstance(part, ast.Attribute)
                                    and part.attr == "stderr_tail"
                                    for part in ast.walk(value)))

                self.assertTrue(any(writes_redacted_stderr(node) for node in ast.walk(method)),
                                name + ": stderr tail not written through redact.redact_text")


class AdapterLifecycleRuntimeTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.seed()
        self.work = self.linked()
        self.brief = self.directory / "source.md"
        self.brief.write_text("Review the fixture.\n", encoding="utf-8")
        self.calls = self.directory / "calls.jsonl"
        self.env.update(
            ORCEXE_FAKE_SCENARIO="success", ORCEXE_FAKE_APPSERVER_SCENARIO="normal",
            ORCEXE_FAKE_CALLS=str(self.calls), ORCEXE_FAKE_PYTHON=os.sys.executable,
            ORCEXE_FAKE_READY_FILE=str(self.directory / "ready"),
            CLAUDE_CONFIG_DIR=str(self.home / "claude"),
            CURSOR_CONFIG_DIR=str(self.home / "cursor"),
            ORCEXE_STATE_DIR=str(self.home / "state"),
            PATH=os.pathsep.join((str(FAKE), self.env["PATH"])))
        for name, (_, _, _, _, binary, _) in LIFECYCLES.items():
            self.env["ORCEXE_BIN_" + name.upper().replace("-", "_")] = str(
                FAKE / (binary + ".cmd" if os.name == "nt" else binary))

    def test_redaction_and_ordered_run_artifacts(self):
        orders = {}
        for name, (module, _, _, manifest_name, _, model) in LIFECYCLES.items():
            with self.subTest(adapter=name):
                orders[name] = self.check_lifecycle(name, module, manifest_name, model)
        for name, order in orders.items():
            self.assertEqual(set(order), set(orders["codex"]),
                             name + ": run artifact set differs from codex")
            self.assertEqual(order, orders["codex"],
                             name + ": first artifact write order differs from codex")

    def check_lifecycle(self, name, module, manifest_name, model):
        manifest = load_manifest(ROOT / "plugins" / "orcexe" / "adapters" / manifest_name)
        adapter = ADAPTERS[name](
            manifest, env=self.env,
            allow_extra=("ORCEXE_FAKE_SCENARIO", "ORCEXE_FAKE_APPSERVER_SCENARIO",
                         "ORCEXE_FAKE_CALLS", "ORCEXE_FAKE_PYTHON", "ORCEXE_FAKE_READY_FILE",
                         "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
                         "GIT_TERMINAL_PROMPT"),
            detect_timeout_s=roomy(), kill_grace_s=scaled(.1),
            **ADAPTER_OPTIONS.get(name, {}))
        directory = self.main / ".orcexe" / "runs" / name
        req = RunRequest(name, "lifecycle", manifest.tool, model, "low", "review",
                         str(self.work), str(self.brief), str(directory),
                         timeout_s=roomy(), stall_s=roomy())

        # Successful fixture streams have clean final text and empty stderr.
        # Inject sensitive values at the extraction/process-result boundaries,
        # retaining the real fake-CLI run, events, classification and writes.
        # Assemble synthetic contacts so the source itself passes secret scans.
        raw_final = json.dumps({"contact": "@".join(("lifecycle-final", "example.invalid")),
                                "result": "OK"})
        raw_stderr = "lifecycle stderr: " + "@".join(("lifecycle-stderr", "example.invalid")) + "\n"
        expected_final = base._redact_final(raw_final)
        expected_stderr = redact.redact_text(raw_stderr)
        extract, runner = adapter._extract, proc.run
        observed = []
        exec_arg = "exec" if name == "codex" else "-p"

        def extract_sensitive(events):
            return dict(extract(events), final_text=raw_final)

        def run_sensitive(argv, **options):
            result = runner(argv, **options)
            if len(argv) > 1 and argv[1] == exec_arg:
                result = replace(result, stderr_tail=raw_stderr)
                observed.append(result)
            return result

        writes = mock.Mock()
        with ExitStack() as stack:
            final_spy = stack.enter_context(mock.patch.object(
                module, "_redact_final", wraps=base._redact_final))
            stderr_spy = stack.enter_context(mock.patch.object(
                redact, "redact_text", wraps=redact.redact_text))
            stack.enter_context(mock.patch.object(adapter, "_extract", wraps=extract_sensitive))
            stack.enter_context(mock.patch.object(proc, "run", wraps=run_sensitive))
            for helper in ("safe_write_text", "safe_write_json", "safe_append_jsonl"):
                spy = stack.enter_context(mock.patch.object(module, helper,
                                                           wraps=getattr(module, helper)))
                writes.attach_mock(spy, helper)
            atomic_spy = stack.enter_context(mock.patch.object(
                fsio, "atomic_write_json", wraps=fsio.atomic_write_json))
            writes.attach_mock(atomic_spy, "atomic_write_json")
            result = adapter.run(req)

        self.assertEqual(result["status"], "completed", name + ": success lifecycle did not complete")
        self.assertEqual(len(observed), 1, name + ": fake execution process not observed")
        self.assertEqual(final_spy.call_args_list, [mock.call(raw_final)],
                         name + ": final text not passed through base._redact_final")
        self.assertIn(mock.call(observed[0].stderr_tail), stderr_spy.call_args_list,
                      name + ": process stderr tail not passed through redact.redact_text")
        self.assertNotEqual(expected_final, raw_final, name + ": final redaction fixture is ineffective")
        self.assertNotEqual(expected_stderr, raw_stderr, name + ": stderr redaction fixture is ineffective")

        # Ignore brief layout, .attempt and cache writes; repeated result.json
        # publication (including Claude's run wrapper) is intentional.
        ordered = []
        for call in writes.mock_calls:
            path = Path(call.args[0])
            if path.parent == directory and path.name in ARTIFACT_ORDER:
                if path.name not in ordered:
                    ordered.append(path.name)
        for artifact in ARTIFACT_ORDER:
            self.assertIn(artifact, ordered, name + ": missing run artifact write: " + artifact)
            self.assertTrue((directory / artifact).is_file(),
                            name + ": missing run artifact file: " + artifact)
        self.assertEqual(tuple(ordered), ARTIFACT_ORDER,
                         name + ": incorrect first artifact write order")
        self.assertEqual((directory / "final.md").read_text(encoding="utf-8"), expected_final,
                         name + ": final.md does not contain base._redact_final output")
        self.assertEqual(adapter.final_text(req.run_id), expected_final,
                         name + ": final_text() does not retain base._redact_final output")
        self.assertEqual((directory / "stderr.txt").read_text(encoding="utf-8"), expected_stderr,
                         name + ": stderr.txt does not contain redacted process stderr tail")
        self.assertEqual(json.loads((directory / "result.json").read_text(encoding="utf-8")), result,
                         name + ": result.json does not contain returned run result")
        return tuple(ordered)
