"""H4: which model writes acceptance tests that measure the behaviour?

For one task the candidate gets a fresh fixture copy (a linked worktree, as orcexe
executors do) and a brief that asks for test files only. Its test files are then
laid over three kinds of tree and the fixture's own test command runs:

    base       the untouched fixture             the suite must FAIL (red first)
    references three differently written correct  the suite must PASS on all
               implementations                   (they differ only where the spec is silent)
    mutants    plausible wrong implementations   each should FAIL (killed)

A test that fails on any reference rejects behaviour the spec allows: it is listed in
`overpinned` (it pins exit code 2, a message, a JSON layout...; or it is simply wrong
when it fails on every reference, see reference_failures).
Only test files are carried over; any other file the candidate touched is listed
in touched_non_test_files and otherwise ignored. Mutants live in
eval/acceptance/<fixture>.json as edits on the first reference tree; each catalog
task also names a known-good test that the offline tests use to prove every
mutant is killable.

Run with: --fixture f2-cli --task T1 --candidate codex/gpt-6.1-sol [--repeat 1]
One JSON line per run goes to eval/results/acceptance-YYYY-MM-DD.jsonl.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time

import run_eval
from slop_probe import apply_edits
from orcexe import route
from orcexe.adapters.base import RunRequest
from orcexe.adapters.claude_code import ClaudeCodeAdapter
from orcexe.adapters.codex import CodexAdapter
from orcexe.adapters.cursor import CursorAdapter
from orcexe.miniyaml import load_path

EVAL_DIR = run_eval.EVAL_DIR
CATALOG_DIR = EVAL_DIR / "acceptance"
ADAPTERS = {"codex": CodexAdapter, "claude-code": ClaudeCodeAdapter, "cursor": CursorAdapter}
SUITE_TIMEOUT_S = 120
FIELDS = ("fixture", "task", "candidate", "model", "effort", "repeat", "status",
          "red_first", "passes_reference", "references_passed", "mutants_killed", "mutants_total",
          "mutation_score", "survivors", "reference_failures", "overpinned", "test_files",
          "touched_non_test_files", "warnings", "duration_s", "error")
_IGNORED = re.compile(r"(^|/)__pycache__/|\.py[cod]$|(^|/)\.DS_Store$")
_FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (\S+)(?: \(([^)]+)\))?", re.M)


def load_catalog(fixture, path=None):
    path = Path(path) if path is not None else CATALOG_DIR / (fixture + ".json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "orcexe.eval.acceptance_cases.v1" or data.get("fixture") != fixture:
        raise ValueError("unknown acceptance catalog schema or fixture")
    tasks = {}
    for entry in data["tasks"]:
        if entry["task"] in tasks:
            raise ValueError("duplicate task: " + entry["task"])
        ids = [mutant["id"] for mutant in entry["mutants"]]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("task needs unique mutant ids: " + entry["task"])
        if not entry["references"]:
            raise ValueError("task needs at least one reference: " + entry["task"])
        for relative in list(entry["references"]) + [entry["good"]["dir"]]:
            if os.path.isabs(relative) or ".." in Path(relative).parts:
                raise ValueError("catalog path must stay under eval/: " + relative)
        for edit in [e for m in entry["mutants"] for e in m["edits"]] + entry["good"]["edits"]:
            if os.path.isabs(edit["path"]) or ".." in Path(edit["path"]).parts:
                raise ValueError("edit path must stay inside the fixture")
        tasks[entry["task"]] = entry
    return tasks


def is_test_path(path):
    """A test file by the fixtures' conventions: tests/**, test_*.py, *_test.py, *.test.*."""
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    return bool(parts) and (parts[0] == "tests" or name.startswith("test_") or
                            name.endswith("_test.py") or ".test." in name)


def changed_paths(repo, env):
    """Every path the candidate added, changed or deleted, relative to HEAD."""
    output = run_eval._git(repo, env, "status", "--porcelain=v1", "-z",
                           "--untracked-files=all", "--no-renames").stdout
    paths = sorted({entry[3:] for entry in output.split("\0") if entry})
    return [path for path in paths if not _IGNORED.search(path)]


def harvest(repo, paths):
    """Test files as {path: bytes, or None when the candidate deleted it}; other paths apart."""
    tests, others = {}, []
    for path in paths:
        if not is_test_path(path):
            others.append(path)
            continue
        target = Path(repo) / path
        tests[path] = target.read_bytes() if target.is_file() and not target.is_symlink() else None
    return tests, others


def overlay(tree, files):
    for path, data in files.items():
        target = Path(tree) / path
        if data is None:
            if target.is_file():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def build_tree(destination, fixture_path, patch=None, edits=(), env=None):
    """A fresh fixture copy with an optional patch, then edits applied on top."""
    shutil.copytree(fixture_path, destination)
    if patch is not None:
        # Its own repository, so `git apply` never resolves paths against an enclosing one.
        for command in (["git", "init", "-q"], ["git", "apply", str(Path(patch).resolve())]):
            subprocess.run(command, cwd=destination, env=env, check=True, capture_output=True,
                           text=True, timeout=run_eval.TIMEOUT_S)
    apply_edits(destination, list(edits))
    return Path(destination)


def run_suite(tree, argv, env):
    """(passed, failing test ids) for the fixture's own test command; a timeout fails."""
    command = []
    for argument in argv:
        if glob.has_magic(argument):
            command.extend(str(Path(m).relative_to(tree)) for m in sorted(glob.glob(str(Path(tree) / argument))))
        else:
            command.append(argument)
    child = dict(env or os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        completed = subprocess.run(command, cwd=tree, env=child, shell=False, capture_output=True,
                                   text=True, timeout=SUITE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, ["timeout"]
    failures = [name + (" (" + where + ")" if where else "")
                for name, where in _FAILED_TEST.findall(completed.stdout + completed.stderr)]
    return completed.returncode == 0, list(dict.fromkeys(failures))  # subtests repeat ids


def score(base_passed, references_passed, mutant_passed):
    """Scoring fields from suite outcomes; mutation_score only when the suite is sound
    (red on the base and green on every reference)."""
    killed = sum(not passed for passed in mutant_passed.values())
    reference_passed = all(references_passed)
    sound = (not base_passed) and reference_passed
    return dict(red_first=not base_passed, passes_reference=reference_passed,
                references_passed=list(references_passed),
                mutants_killed=killed, mutants_total=len(mutant_passed),
                mutation_score=round(killed / len(mutant_passed), 4) if sound and mutant_passed else None,
                survivors=sorted(name for name, passed in mutant_passed.items() if passed))


def overpinned_tests(checks):
    """Test ids that fail on at least one reference, from [(passed, failing ids)] per reference.
    Every reference is a correct implementation, so each such test rejects behaviour the
    spec allows. A failing suite without a parsable test id counts as "(suite)"."""
    names = set()
    for passed, failing in checks:
        if not passed:
            names.update(failing or ["(suite)"])
    return sorted(names)


def evaluate(fixture_path, case, argv, files, scratch, env=None):
    """Lay the test files over base, every reference and every mutant and run the suite.
    Mutants are edits on the first reference."""
    scratch = Path(scratch)
    references = [EVAL_DIR / path for path in case["references"]]
    reference = references[0]
    variants = [("base", None, ())] + [
        ("reference-" + str(index + 1), path, ()) for index, path in enumerate(references)] + [
        ("mutant-" + mutant["id"], reference, mutant["edits"]) for mutant in case["mutants"]]
    trees = []
    for name, patch, edits in variants:
        tree = build_tree(scratch / name, fixture_path, patch, edits, env=env)
        overlay(tree, files)
        trees.append(tree)
    # Every variant is its own directory; the suites are independent subprocesses.
    with ThreadPoolExecutor(max_workers=min(len(trees), os.cpu_count() or 1, 8)) as pool:
        outcomes = list(pool.map(lambda tree: run_suite(tree, argv, env), trees))
    count = len(references)
    base_passed = outcomes[0][0]
    checks = outcomes[1:1 + count]
    mutants = {mutant["id"]: outcome[0] for mutant, outcome in zip(case["mutants"], outcomes[1 + count:])}
    result = score(base_passed, [passed for passed, _ in checks], mutants)
    # Failing test ids per failing reference, e.g. "2: test_x (tests.test_cli.CliTests...)".
    result["reference_failures"] = [str(index + 1) + ": " + name for index, (passed, names)
                                    in enumerate(checks) if not passed for name in names][:20]
    result["overpinned"] = overpinned_tests(checks)
    return result


def brief_text(task, fixture):
    done = "\n".join("- " + item for item in task.get("done", []))
    command = " ".join(task["acceptance"]["argv"])
    return (
        "You are the acceptance-test author for one change in this repository ({}).\n\n"
        "Change to be implemented later by someone else:\n{}\n\nDone criteria:\n{}\n\n"
        "Your job: write ONLY the automated tests for this change. Do not implement the change and "
        "do not edit any non-test file. Put tests under tests/ using the project's existing "
        "test framework and style (Python standard library only, no new dependencies).\n"
        "The tests must:\n"
        "1. FAIL on the current code, because the change is not implemented yet;\n"
        "2. PASS on any correct implementation of the change, together with the rest of the "
        "suite (`{}` must be green once the change is correctly implemented);\n"
        "3. FAIL on plausible wrong implementations: check every done criterion precisely, "
        "including edge cases, exact output, error exits and that data files are left as required.\n"
        "Test observable behaviour through the command line, not private helpers or exact error wording.\n"
        "Do not commit. When finished, end your reply with the line `ORCEXE_EXIT: DONE`.\n"
    ).format(fixture, task["goal"], done or "- (none)", command)


def adapter_author(tool, model, effort, timeout_s):
    """A candidate that writes through orcexe's own adapter with the write profile."""
    def author(workdir, brief_path, run_dir, task_id):
        adapter = ADAPTERS[tool]()
        selection = route.route("executor", "standard", route.gather_access([adapter]), route.load_roles(),
                                constraints=dict(force=dict(tool=tool, model=model, effort=effort)))
        if selection["tool"] is None:
            raise ValueError("candidate_unavailable: " + str(selection.get("reason")) + " " +
                             ";".join(item["reason"] for item in selection["skipped"]))
        request = RunRequest(run_id="h4-" + task_id.lower(), task=task_id, tool=tool,
                             model=selection["model"], effort=selection["effort"], profile="write",
                             workdir=str(workdir), brief_path=str(brief_path), run_dir=str(run_dir),
                             timeout_s=timeout_s)
        result = adapter.run(request)
        return dict(model=result.get("model_actual") or selection["model"], effort=selection["effort"],
                    status=result.get("status"), warnings=result.get("warnings") or [])
    return author


def keep_files(destination, files):
    """Save the candidate's test files for later reading (deleted files are skipped)."""
    overlay(destination, {path: data for path, data in files.items() if data is not None})


def probe(fixture, task, case, candidate, author, repeat=1, keep=None):
    """One (task, candidate, repeat) measurement; never raises. With keep, the
    candidate's test files are copied there for inspection."""
    result = dict.fromkeys(FIELDS)
    result.update(fixture=fixture, task=task["id"], candidate=candidate, repeat=repeat)
    started = time.monotonic()
    temporary_root = None
    try:
        with tempfile.TemporaryDirectory(prefix="orcexe-accept-eval-") as temporary:
            temporary_root = temporary
            directory = Path(temporary).resolve()
            env = run_eval._isolated_env(directory)
            fixture_path = EVAL_DIR / "fixtures" / fixture
            repo = directory / "repo"
            shutil.copytree(fixture_path, repo)
            run_eval._git(repo, env, "init")
            run_eval._git(repo, env, "add", "--all")
            run_eval._git(repo, env, "commit", "-m", "Eval fixture")
            # Executors never write in the main worktree (orcexe refuses it).
            work = directory / "work"
            run_eval._git(repo, env, "worktree", "add", "--detach", "--", str(work), "HEAD")
            run_dir = repo / ".orcexe" / "runs" / "h4"
            run_dir.mkdir(parents=True)
            brief = run_dir / "brief-src.md"
            brief.write_text(brief_text(task, fixture), encoding="utf-8")
            meta = author(work, brief, run_dir, task["id"]) or {}
            result.update(model=meta.get("model"), effort=meta.get("effort"),
                          status=meta.get("status"), warnings=meta.get("warnings"))
            files, others = harvest(work, changed_paths(work, env))
            result.update(test_files=sorted(files), touched_non_test_files=others)
            if keep is not None:
                keep_files(keep, files)
            if not files:
                result.update(red_first=False, passes_reference=None, mutants_killed=0,
                              mutants_total=len(case["mutants"]), error="no_test_files")
            else:
                result.update(evaluate(fixture_path, case, task["acceptance"]["argv"], files,
                                       directory / "evaluate", env))
    except Exception as exc:
        result["error"] = "{}: {}".format(type(exc).__name__, exc)
        stderr = getattr(exc, "stderr", None)
        if isinstance(stderr, str) and stderr.strip():
            result["error"] += " | stderr: " + " / ".join(stderr.strip().splitlines()[-3:])[-400:]
    finally:
        if temporary_root is not None:
            pruned = run_eval.prune_codex_trust(temporary_root)
            if pruned:
                result["warnings"] = list(result["warnings"] or []) + ["codex_trust_pruned:" + str(len(pruned))]
    result["duration_s"] = round(time.monotonic() - started, 6)
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, choices=run_eval.FIXTURES)
    parser.add_argument("--task", required=True, action="append", help="task id (repeatable)")
    parser.add_argument("--candidate", required=True, action="append",
                        help="tool/model, e.g. codex/gpt-6.1-sol (repeatable)")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--repeat", type=run_eval._positive_int, default=1)
    parser.add_argument("--timeout", type=run_eval._positive_int, default=1200)
    parser.add_argument("--out", type=Path, default=EVAL_DIR / "results")
    args = parser.parse_args(argv)
    try:
        catalog = load_catalog(args.fixture)
        tasks = {t["id"]: t for t in load_path(EVAL_DIR / "tasks" / (args.fixture + ".yaml"))["tasks"]}
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    unknown = [t for t in args.task if t not in catalog or t not in tasks]
    if unknown:
        parser.error("task has no acceptance catalog entry: " + ", ".join(unknown))
    args.cases = [(tasks[t], catalog[t]) for t in args.task]
    for candidate in args.candidate:
        tool, _, model = candidate.partition("/")
        if tool not in ADAPTERS or not model:
            parser.error("candidate must be <tool>/<model> with tool in " + ", ".join(ADAPTERS))
    return args


def main(argv=None):
    args = parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    name = "acceptance-" + stamp + ".jsonl"
    failed = False
    for task, case in args.cases:
        for candidate in args.candidate:
            tool, _, model = candidate.partition("/")
            for repeat in range(1, args.repeat + 1):
                keep = args.out / "acceptance-tests" / stamp / "{}-{}-{}-r{}-{}".format(
                    task["id"], tool, model, repeat, datetime.now(timezone.utc).strftime("%H%M%S"))
                result = probe(args.fixture, task, case, candidate,
                               adapter_author(tool, model, args.effort, args.timeout), repeat, keep)
                with (args.out / name).open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(result, allow_nan=False, ensure_ascii=False) + "\n")
                failed = failed or result["error"] is not None
                print("{} {} r{}: red_first={} references={} killed={}/{} overpinned={} non_test={} "
                      "error={}".format(
                    task["id"], candidate, repeat, result["red_first"], result["references_passed"],
                    result["mutants_killed"], result["mutants_total"], len(result["overpinned"] or []),
                    result["touched_non_test_files"], result["error"]), flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
