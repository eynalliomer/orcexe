"""H1/H2: which manager model maps a real repository and plans a goal best?

The fixture is orcexe itself at a fixed commit (eval/manager/*.json name it),
extracted with git archive into a temporary repository whose commit is
deterministic (fixed identity and dates), so every run sees the same HEAD.

H1 (map): `orcexe map --full` with the candidate forced by eval/manager_entry.py;
the map is scored against eval/manager/orcexe-checklist.json.
H2 (plan): every candidate plans from the same reference map (made once with the
product's default manager and kept under --out), with stand-in answers; the plan
is scored against eval/manager/orcexe-goals.json.

Run with:
    python3 eval/manager_probe.py --part map --manager claude-code/claude-sonnet-5-5 --repeat 3
    python3 eval/manager_probe.py --part plan --goal G1 --manager codex/gpt-6.1-sol
One JSON line per run goes to eval/results/manager-YYYY-MM-DD.jsonl; maps and
plans are kept beside it for reading. The Codex manager profile writes no trust
entry (only the write profile does), so nothing is pruned from ~/.codex.
"""

import argparse
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

import run_eval

EVAL_DIR = run_eval.EVAL_DIR
ROOT = run_eval.ROOT
CHECKLIST = EVAL_DIR / "manager" / "orcexe-checklist.json"
GOALS = EVAL_DIR / "manager" / "orcexe-goals.json"
FIXED_DATE = "2026-12-11T00:00:00+0000"
MANAGER = re.compile(r"(claude-code|codex)/[A-Za-z0-9][A-Za-z0-9._:\[\]=,-]*")
FIELDS = ("part", "manager", "run", "commit", "goal", "outcome", "score", "checks_failed",
          "metrics", "artifact", "duration_s", "error")


def load_checklist(path=CHECKLIST):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != "orcexe.eval.map_checklist.v1":
        raise ValueError("unknown checklist schema")
    ids = [check["id"] for check in data["checks"]]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate check id")
    for check in data["checks"]:
        if sum(key in check for key in ("present", "absent")) != 1:
            raise ValueError("check needs exactly one of present/absent: " + check["id"])
        re.compile(check.get("present") or check["absent"])
        unknown = set(check["fields"]) - set(SECTIONS)
        if unknown:
            raise ValueError("unknown field: " + ", ".join(sorted(unknown)))
    return data


def load_goals(path=GOALS):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != "orcexe.eval.plan_goals.v1":
        raise ValueError("unknown goals schema")
    return data


def _lines(items, *keys):
    return "\n".join(" ".join(str(item.get(key) or "") for key in keys) for item in items)


SECTIONS = {
    "stack": lambda m: _lines(m["stack"], "name", "version"),
    "stack_first": lambda m: _lines(m["stack"][:1], "name", "version"),
    "summary": lambda m: m["architecture"]["summary"],
    "modules": lambda m: _lines(m["architecture"]["modules"], "path", "role"),
    "risk_map": lambda m: _lines(m["risk_map"], "path_glob", "class", "reason"),
    "risk_classes": lambda m: "\n".join(item["class"] for item in m["risk_map"]),
    "do_not_touch": lambda m: _lines(m["do_not_touch"], "path_glob", "reason"),
    "conventions": lambda m: _lines(m["conventions"], "rule"),
}


def score_map(project_map, checklist):
    failed = []
    for check in checklist["checks"]:
        text = "\n".join(SECTIONS[field](project_map) for field in check["fields"])
        pattern = check.get("present") or check["absent"]
        found = re.search(pattern, text, re.I | re.M) is not None
        if found != ("present" in check):
            failed.append(check["id"])
    total = len(checklist["checks"])
    metrics = dict(stack=len(project_map["stack"]), modules=len(project_map["architecture"]["modules"]),
                   risk_map=len(project_map["risk_map"]), do_not_touch=len(project_map["do_not_touch"]),
                   conventions=len(project_map["conventions"]), unknowns=len(project_map["unknowns"]),
                   manager=project_map.get("manager"))
    return round((total - len(failed)) / total, 4), failed, metrics


def _covered(path, prefixes):
    return any(path == prefix or path.startswith(prefix) for prefix in prefixes)


def score_plan(plan, goal, repo):
    """Deterministic plan facts; quality judgement beyond them is left to reading."""
    tasks = plan["tasks"]
    allow = [path for task in tasks for path in task["files"]["allow"]]
    unique = sorted(set(allow))
    expected = goal["expected_paths"]
    unrelated = [path for path in unique if not _covered(path, goal["related_prefixes"])]
    missing_parent = [path for path in unique if "*" not in path and not (repo / path).parent.is_dir()]
    code_tasks = [task for task in tasks if any(p.endswith(".py") and not p.startswith("tests/")
                                                for p in task["files"]["allow"])]
    untested = [task["id"] for task in code_tasks
                if not any(p.startswith("tests/") for p in task["files"]["allow"])]
    overlap = sorted({path for i, a in enumerate(tasks) for b in tasks[i + 1:]
                      for path in set(a["files"]["allow"]) & set(b["files"]["allow"])})
    low, high = goal["ideal_tasks"]
    checks = {
        "expected_paths_covered": all(any(_covered(path, [e]) or path == e for path in unique) for e in expected),
        "no_unrelated_paths": not unrelated,
        "every_code_task_has_tests": not untested,
        "no_overlapping_files": not overlap,
        "task_count_in_range": low <= len(tasks) <= high,
        "paths_have_existing_parents": not missing_parent,
    }
    failed = [name for name, ok in checks.items() if not ok]
    metrics = dict(tasks=len(tasks), allow=len(unique), unrelated=unrelated, untested=untested,
                   overlap=overlap, missing_parent=missing_parent,
                   lanes=[task.get("lane") for task in tasks],
                   expected_missing=[e for e in expected if e not in unique])
    return round((len(checks) - len(failed)) / len(checks), 4), failed, metrics


def prepare_repo(directory, commit):
    """Extract the commit into a fresh repository with a deterministic HEAD."""
    env = run_eval._isolated_env(directory)
    env.update(GIT_AUTHOR_DATE=FIXED_DATE, GIT_COMMITTER_DATE=FIXED_DATE)
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", commit],
                             shell=False, check=True, capture_output=True, timeout=run_eval.TIMEOUT_S).stdout
    repo = directory / "repo"
    repo.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        for member in bundle.getmembers():
            target = (repo / member.name).resolve()
            if repo.resolve() not in target.parents and target != repo.resolve():
                raise ValueError("archive member escapes the repository")
        if hasattr(tarfile, "data_filter"):
            bundle.extractall(repo, filter="data")
        else:
            bundle.extractall(repo)
    run_eval._git(repo, env, "init")
    run_eval._git(repo, env, "add", "--all")
    run_eval._git(repo, env, "commit", "-m", "Eval fixture: orcexe " + commit)
    head = run_eval._git(repo, env, "rev-parse", "HEAD").stdout.strip()
    return repo, env, head


ENTRY = Path(__file__).resolve().parent / "manager_entry.py"


def _call(repo, env, timeout, manager, *arguments):
    """map/plan with the default manager, or the candidate set in-process by manager_entry.py."""
    def once():
        if manager == "default":
            return run_eval._orcexe(repo, env, *arguments, timeout=timeout)
        return run_eval._orcexe(repo, env, manager, *arguments, timeout=timeout, entry=ENTRY)
    completed = once()
    if completed.returncode != 0 and "manager_output_invalid" in (completed.stderr or ""):
        completed = once()
    return completed


def _keep_raw(env, artifact):
    """Keep the manager's raw reply beside the scored artifact (dropped items say only why)."""
    runs = sorted(Path(env["ORCEXE_STATE_DIR"]).glob("runs/map-*/final.md"), key=lambda p: p.stat().st_mtime)
    if runs:
        shutil.copyfile(runs[-1], artifact.with_suffix(".raw.md"))


def _failure(completed):
    lines = (completed.stderr or "").strip().splitlines()
    return "exit {}: {}".format(completed.returncode, " / ".join(lines[-3:])[-400:])


def run_map(args, index):
    result = dict.fromkeys(FIELDS)
    result.update(part="map", manager=args.manager, run=index, commit=args.commit)
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="orcexe-manager-eval-") as temporary:
            repo, env, _ = prepare_repo(Path(temporary), args.commit)
            completed = _call(repo, env, args.timeout, args.manager, "map", "--full", "--json")
            if completed.returncode != 0:
                result.update(outcome="failed", error=_failure(completed))
            else:
                project_map = json.loads((repo / ".orcexe" / "project-map.json").read_text(encoding="utf-8"))
                score, failed, metrics = score_map(project_map, load_checklist())
                artifact = args.artifacts / "map-{}-{}-{}.json".format(
                    args.manager.replace("/", "_"), args.stamp, index)
                artifact.write_text(json.dumps(project_map, ensure_ascii=False, indent=1), encoding="utf-8")
                _keep_raw(env, artifact)
                result.update(outcome="mapped", score=score, checks_failed=failed, metrics=metrics,
                              artifact=artifact.name)
    except Exception as exc:
        result.update(outcome="error", error="{}: {}".format(type(exc).__name__, exc))
    result["duration_s"] = round(time.monotonic() - started, 3)
    return result


def reference_map(args):
    """The default manager's map of the commit, reused by every plan run."""
    reference = args.out / "manager-reference" / args.commit
    if (reference / ".orcexe" / "project-map.json").is_file():
        return reference
    with tempfile.TemporaryDirectory(prefix="orcexe-manager-ref-") as temporary:
        repo, env, head = prepare_repo(Path(temporary), args.commit)
        completed = _call(repo, env, args.timeout, "default", "map", "--full", "--json")
        if completed.returncode != 0:
            raise ValueError("reference map failed: " + _failure(completed))
        reference.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(repo / ".orcexe", reference / ".orcexe", symlinks=True)
        (reference / "HEAD").write_text(head + "\n", encoding="utf-8")
    return reference


def run_plan(args, index, goal):
    result = dict.fromkeys(FIELDS)
    result.update(part="plan", manager=args.manager, run=index, commit=args.commit, goal=goal["id"])
    started = time.monotonic()
    try:
        reference = reference_map(args)
        with tempfile.TemporaryDirectory(prefix="orcexe-manager-eval-") as temporary:
            repo, env, head = prepare_repo(Path(temporary), args.commit)
            if head != (reference / "HEAD").read_text(encoding="utf-8").strip():
                raise ValueError("fixture HEAD is not deterministic")
            shutil.copytree(reference / ".orcexe", repo / ".orcexe", symlinks=True)
            text = run_eval.goal_text(goal)
            answered = set()
            while True:
                proposed = _call(repo, env, args.timeout, args.manager, "plan", "--goal", text, "--json")
                if proposed.returncode == 0:
                    break
                if "not_seen: questions_pending" not in (proposed.stderr or "").splitlines():
                    break
                form = run_eval._read_json(repo / ".orcexe" / "form.json")
                if form["form_id"] in answered:
                    raise ValueError("orcexe repeated an answered form")
                run_eval._orcexe(repo, env, "answer", "--form", form["form_id"],
                                 *run_eval.stand_in_choices(form), "--json").check_returncode()
                answered.add(form["form_id"])
            if proposed.returncode != 0:
                rejected = "plan_rejected" in (proposed.stderr or "")
                result.update(outcome="rejected" if rejected else "failed", error=_failure(proposed))
            else:
                plan = run_eval._read_json(repo / ".orcexe" / "plan.json")
                score, failed, metrics = score_plan(plan, goal, repo)
                artifact = args.artifacts / "plan-{}-{}-{}-{}.json".format(
                    goal["id"], args.manager.replace("/", "_"), args.stamp, index)
                artifact.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
                result.update(outcome="proposed", score=score, checks_failed=failed, metrics=metrics,
                              artifact=artifact.name)
    except Exception as exc:
        result.update(outcome="error", error="{}: {}".format(type(exc).__name__, exc))
    result["duration_s"] = round(time.monotonic() - started, 3)
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--part", required=True, choices=("map", "plan"))
    parser.add_argument("--manager", required=True,
                        help="default, or <tool>/<model> with tool claude-code or codex")
    parser.add_argument("--goal", default=None, help="goal id from orcexe-goals.json (plan)")
    parser.add_argument("--repeat", type=run_eval._positive_int, default=1)
    parser.add_argument("--timeout", type=run_eval._positive_int, default=3600)
    parser.add_argument("--out", type=Path, default=EVAL_DIR / "results")
    args = parser.parse_args(argv)
    if args.manager != "default" and not MANAGER.fullmatch(args.manager):
        parser.error("--manager must be default or <claude-code|codex>/<model>")
    checklist, goals = load_checklist(), load_goals()
    if checklist["commit"] != goals["commit"]:
        parser.error("checklist and goals name different commits")
    args.commit = checklist["commit"]
    if args.part == "plan":
        matches = [goal for goal in goals["goals"] if goal["id"] == args.goal]
        if len(matches) != 1:
            parser.error("--goal must name one goal in orcexe-goals.json")
        args.goal_spec = matches[0]
    elif args.goal is not None:
        parser.error("--goal applies only to --part plan")
    return args


def main(argv=None):
    args = parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    args.artifacts = args.out / "manager-artifacts"
    args.artifacts.mkdir(exist_ok=True)
    args.stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    name = "manager-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    failed = False
    for index in range(1, args.repeat + 1):
        result = run_map(args, index) if args.part == "map" else run_plan(args, index, args.goal_spec)
        with (args.out / name).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(result, allow_nan=False, ensure_ascii=False) + "\n")
        print("{} {} #{}: {} score={} failed={} {}".format(
            result["part"], result["manager"], index, result["outcome"], result["score"],
            result["checks_failed"], result["error"] or ""))
        failed = failed or result["outcome"] in ("error", "failed")
    return int(failed)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
