"""Evaluation harness driving the orcexe map/plan/answer/approve/run CLI.

Run with --fixture f1-web --task T1 --executor codex [--seed slop].
The integration returns a mapping with the observed model, actual_lane, attempts,
l2_findings and worktree (the checkout to test). Unknown observations are None.
--executor is forced through the hidden ORCEXE_EXECUTOR variable (decision 036);
--timeout bounds each orcexe call (default 3600 s).
--budget-pct limits the batch's quota increase before starting another repeat.
"""

import argparse
from datetime import datetime, timezone
import glob
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = ROOT / "eval"
sys.path.insert(0, str(ROOT / "plugins" / "orcexe" / "src"))
from orcexe.adapters import CodexAdapter, ClaudeCodeAdapter, CursorAdapter
from orcexe.miniyaml import load_path


FIXTURES = ("f1-web", "f2-cli", "f4-research")
TIMEOUT_S = 60
ORCEXE_TIMEOUT_S = 3600
NO_PREFERENCE = "No preference; use your best judgement."
EXECUTOR_ENV = {"codex": "codex", "claude": "claude-code", "cursor": "cursor"}
RESULT_FIELDS = (
    "fixture", "task", "executor", "model", "seed", "expected_lane",
    "actual_lane", "accepted", "attempts", "duration_s",
    "quota_used_pct_before", "quota_used_pct_after", "l2_findings", "error",
    "lane_basis",
)


def _orcexe(repo, env, *arguments, timeout=ORCEXE_TIMEOUT_S, entry=None):
    """Run this checkout's CLI with the caller's isolated Git environment.

    Executor and manager CLIs authenticate from the user's real home, so the
    child gets the real HOME/XDG_CONFIG_HOME back (an isolated HOME makes every
    route unavailable). Git stays isolated through GIT_CONFIG_GLOBAL/NOSYSTEM,
    and orcexe's own cache stays in the temporary ORCEXE_STATE_DIR.
    """
    child_env = dict(env, PYTHONPATH=str(ROOT / "plugins" / "orcexe" / "src"))
    for name in ("HOME", "XDG_CONFIG_HOME"):
        if name in os.environ:
            child_env[name] = os.environ[name]
        else:
            child_env.pop(name, None)
    command = ["python3", str(entry)] if entry else ["python3", "-m", "orcexe"]
    return subprocess.run([*command, *arguments],
                          cwd=repo, env=child_env, shell=False, check=False,
                          capture_output=True, text=True, timeout=timeout)


def goal_text(task):
    """The goal plus its done criteria: hidden checks may only test what was asked."""
    done = [item.strip() for item in task.get("done", []) if item.strip()]
    return task["goal"] + (" Done when: " + " ".join(done) if done else "")


def stand_in_choices(form):
    """answer arguments for a stand-in user: the recommended option, else orcexe's
    own default (the first option), else a no-preference free-text answer."""
    choices = []
    for question in form["questions"]:
        recommended = [index for index, option in enumerate(question["options"])
                       if option.get("recommended") is True]
        if len(recommended) > 1:
            raise ValueError("orcexe question has several recommended options")
        if recommended or question["options"]:
            index = recommended[0] if recommended else 0
            choices.extend(("--choice", question["id"] + "=" + str(index)))
        else:
            choices.extend(("--text", question["id"] + "=" + NO_PREFERENCE))
    return choices


def invoke_orcexe(repo, task, executor, env, timeout=ORCEXE_TIMEOUT_S, entry=None, entry_args=()):
    """Drive CLI-owned state with the executor forced through ORCEXE_EXECUTOR.

    entry/entry_args run an evaluation entry script instead of `-m orcexe`
    (H8: eval/brief_style_entry.py <style>).

    Report the latest actual model per planned task, leaving mixed or unknown
    models/lanes as None. Audit findings include all recorded attempts and calls.
    """
    directory = repo / ".orcexe"
    env = dict(env, ORCEXE_EXECUTOR=EXECUTOR_ENV[executor])

    def _orcexe_call(*arguments):
        # No harness retry: map and plan make one corrective manager call themselves.
        return _orcexe(repo, env, *entry_args, *arguments, timeout=timeout, entry=entry)

    _orcexe_call("map", "--json").check_returncode()
    answered = set()
    while True:
        proposed = _orcexe_call("plan", "--goal", goal_text(task), "--json")
        if proposed.returncode == 0:
            break
        if (proposed.returncode != 2 or
                "not_seen: questions_pending" not in proposed.stderr.splitlines()):
            proposed.check_returncode()
        form = _read_json(directory / "form.json")
        if form["form_id"] in answered:
            raise ValueError("orcexe repeated an answered form")
        _orcexe_call("answer", "--form", form["form_id"],
                *stand_in_choices(form), "--json").check_returncode()
        answered.add(form["form_id"])

    plan = _read_json(directory / "plan.json")
    identifier = plan["plan_id"]
    _orcexe_call("plan", "--approve", identifier, "--json").check_returncode()
    completed = _orcexe_call("plan", "--run", identifier, "--json")
    # A partial plan is exit 1 and still contains useful task observations.
    if completed.returncode not in (0, 1):
        completed.check_returncode()
    outcome = json.loads(completed.stdout, object_pairs_hook=_unique_object)
    plan = _read_json(directory / "plan.json")
    planned = {item["id"]: item for item in plan["tasks"]}
    lanes = {item.get("lane") for item in planned.values()}
    counts = {item["task_id"]: item.get("attempts") for item in outcome["tasks"]}
    attempts = [counts.get(identifier) for identifier in planned]
    observed = dict(model=None, actual_lane=next(iter(lanes)) if len(lanes) == 1 else None,
                    attempts=sum(attempts) if attempts and all(
                        type(count) is int for count in attempts) else None,
                    l2_findings=None, worktree=None, error=None,
                    # Why each planned task got its lane (H7); bounded, plan order.
                    lane_basis=[item["id"] + ":" + item.get("lane", "?") + ":" +
                                ",".join(str(b) for b in item.get("lane_basis", []))[:600]
                                for item in planned.values()][:12])
    models = {}
    for contract_path in sorted((directory / "runs").glob("*/contract.lite.json")):
        contract = _read_json(contract_path)
        if contract.get("plan_id") != plan["plan_id"] or contract.get("task_id") not in planned:
            continue
        attempt_dirs = sorted(
            (path for path in contract_path.parent.glob("attempt-*")
             if path.is_dir() and path.name[8:].isdigit()),
            key=lambda path: int(path.name[8:]))
        for attempt_dir in attempt_dirs:
            receipt = attempt_dir / "result.json"
            models[contract["task_id"]] = None
            if receipt.is_file():
                models[contract["task_id"]] = _read_json(receipt).get("model_actual")
            for audit_path in sorted(attempt_dir.glob("audit*/audit.json")):
                findings = _read_json(audit_path).get("findings")
                if findings is not None:
                    if observed["l2_findings"] is None:
                        observed["l2_findings"] = []
                    observed["l2_findings"].extend(findings)
    actuals = {models.get(identifier) for identifier in planned}
    if len(actuals) == 1:
        observed["model"] = next(iter(actuals))
    landing = outcome.get("land") or {}
    if landing.get("ref"):
        checkout = repo.parent / "accepted"
        _git(repo, env, "worktree", "add", "--detach", "--", str(checkout), landing["ref"])
        observed["worktree"] = checkout
    return observed


def read_quota(executor):
    """Return the primary window's used percent, or None when unavailable."""
    adapters = {"codex": CodexAdapter, "claude": ClaudeCodeAdapter,
                "cursor": CursorAdapter}
    quota = adapters[executor]().quota()
    if not isinstance(quota, dict) or quota.get("source") == "none":
        return None
    windows = quota.get("windows")
    if not isinstance(windows, list) or not windows:
        return None
    window = (next((item for item in windows
                    if isinstance(item, dict) and item.get("name") == "primary"), None)
              if executor == "codex" else windows[0])
    if not isinstance(window, dict):
        return None
    used_pct = window.get("used_pct")
    if type(used_pct) not in (int, float) or not 0 <= used_pct <= 100:
        return None
    return float(used_pct)


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise ValueError("must be positive")
    return number


def _percentage(value):
    number = float(value)
    if not math.isfinite(number) or not 0 < number <= 100:
        raise ValueError("must be in (0, 100]")
    return number


def _unique_object(pairs):
    result = {}
    for field, value in pairs:
        if field in result:
            raise ValueError("duplicate JSON member: " + field)
        result[field] = value
    return result


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"),
                      object_pairs_hook=_unique_object)


def parse_args(argv=None):
    """Validate all input before creating directories or invoking children."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, choices=FIXTURES)
    parser.add_argument("--task", required=True)
    parser.add_argument("--executor", required=True, choices=("codex", "claude", "cursor"))
    parser.add_argument("--repeat", type=_positive_int, default=1)
    parser.add_argument("--budget-pct", type=_percentage, default=100.0)
    parser.add_argument("--seed", choices=("slop", "bug", "clean"))
    parser.add_argument("--out", type=Path, default=EVAL_DIR / "results")
    parser.add_argument("--timeout", type=_positive_int, default=ORCEXE_TIMEOUT_S,
                        help="seconds allowed for each orcexe call")
    args = parser.parse_args(argv)
    try:
        catalog = load_path(EVAL_DIR / "tasks" / (args.fixture + ".yaml"))
        if catalog["fixture"] != args.fixture:
            raise ValueError("catalog fixture mismatch")
        matches = [task for task in catalog["tasks"] if task["id"] == args.task]
        if len(matches) != 1:
            raise ValueError("unknown or duplicate task: " + args.task)
        args.task_spec = matches[0]
        args.fixture_path = EVAL_DIR / "fixtures" / args.fixture
        if not args.fixture_path.is_dir():
            raise ValueError("fixture directory is missing")
        args.seed_path = None
        if args.seed:
            if args.seed not in args.task_spec.get("seeds", []):
                raise ValueError("task does not declare this seed")
            filename = ("slop.patch" if args.seed == "slop" else
                        args.task + "-" + args.seed + ".patch")
            args.seed_path = EVAL_DIR / "seeded" / args.fixture / filename
            if not args.seed_path.is_file():
                raise ValueError("seed patch is missing: " + filename)
        acceptance = args.task_spec["acceptance"]
        args.reference = None
        args.hidden = []
        if set(acceptance) in ({"argv"}, {"argv", "hidden"}):
            for name in acceptance.get("hidden", []):
                relative = Path(name)
                if (not isinstance(name, str) or relative.is_absolute() or ".." in relative.parts
                        or not (EVAL_DIR / "hidden" / args.fixture / args.task / relative).is_file()):
                    raise ValueError("hidden acceptance file is missing or unsafe: " + str(name))
                args.hidden.append(name)
            command = acceptance["argv"]
            if (not isinstance(command, list) or not command or
                    any(not isinstance(arg, str) or not arg.strip() or "\0" in arg
                        for arg in command)):
                raise ValueError("acceptance argv must be a nonempty string list")
        elif set(acceptance) == {"compare_answers"}:
            comparison = acceptance["compare_answers"]
            output = Path(comparison["output"])
            if output.is_absolute() or ".." in output.parts:
                raise ValueError("answer output must be relative to the checkout")
            # Snapshot the pristine reference before an executor can edit its copy.
            args.reference = _read_json(args.fixture_path / "answers.json")
            if not comparison["ids"] or any(
                    identifier not in args.reference for identifier in comparison["ids"]):
                raise ValueError("unknown answer identifier")
        else:
            raise ValueError("unsupported acceptance check")
        args.out = args.out.resolve()
        for parent in (args.out,) + tuple(args.out.parents):
            if parent.exists() and not parent.is_dir():
                raise ValueError("output path has a non-directory component")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    return args


def _isolated_env(directory):
    # Discard inherited Git overrides, including injected config and repository
    # paths. All Git identity/configuration and HOME writes stay in the temp dir.
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_")}
    home = directory / "home"
    home.mkdir()
    config = directory / "gitconfig"
    # No automatic gc/maintenance: a detached one could still write objects while
    # the temporary directory is removed ("Directory not empty: 'objects'", seen on 3.9).
    config.write_text("[gc]\n\tauto = 0\n\tautoDetach = false\n[maintenance]\n\tauto = false\n",
                      encoding="utf-8")
    templates = directory / "templates"
    templates.mkdir()
    email = "eval" + chr(64) + "example.invalid"
    env.update({
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": str(templates),
        "GIT_AUTHOR_NAME": "Eval", "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "Eval", "GIT_COMMITTER_EMAIL": email,
        "GIT_TERMINAL_PROMPT": "0", "ORCEXE_LOAD_MAX": "0",
        "ORCEXE_STATE_DIR": str(directory / "orcexe-state"),
    })
    return env


def _git(repo, env, *arguments):
    return subprocess.run(["git", *arguments], cwd=repo, env=env,
                          shell=False, check=True, capture_output=True,
                          text=True, timeout=TIMEOUT_S)


def copy_hidden(repo, fixture, task_id, names):
    """Place held-out acceptance files after the run; they win over same-named files."""
    for name in names:
        target = repo / name
        if target.is_symlink():
            target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(EVAL_DIR / "hidden" / fixture / task_id / name, target)


def prune_codex_trust(directory, config=None):
    """Remove trust blocks Codex wrote for this run's temporary checkouts.

    With the real HOME, Codex records every project it ran in as trusted in
    ~/.codex/config.toml. Only exact `[projects."<path under directory>"]`
    blocks holding nothing but `trust_level = "trusted"` are removed.
    """
    config = Path(config) if config is not None else Path.home() / ".codex" / "config.toml"
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    root = os.path.realpath(str(directory))
    pattern = re.compile(r'\[projects\."(' + re.escape(root) + r'(?:/[^"\n]*)?)"\]\n'
                         r'trust_level = "trusted"\n(?:\n(?=\[)|\n?\Z)?')
    removed = pattern.findall(text)
    if removed:
        temporary = config.with_name(config.name + ".orcexe-eval")
        temporary.write_text(pattern.sub("", text), encoding="utf-8")
        os.replace(temporary, config)
    return removed


def run_acceptance(repo, task, env, reference, report=None):
    """Check a checkout without a shell, using the pristine research reference.

    report, when a dict, receives the command's output tail (H8 diagnosis)."""
    acceptance = task["acceptance"]
    if "argv" in acceptance:
        command = []
        for argument in acceptance["argv"]:
            if glob.has_magic(argument):
                matches = sorted(glob.glob(str(repo / argument)))
                if not matches:
                    raise ValueError("acceptance glob has no matches: " + argument)
                command.extend(str(Path(match).relative_to(repo)) for match in matches)
            else:
                command.append(argument)
        completed = subprocess.run(command, cwd=repo, env=env, shell=False,
                                   capture_output=True, text=True, timeout=TIMEOUT_S)
        if isinstance(report, dict):
            report["output"] = ((completed.stdout or "") + (completed.stderr or ""))[-4000:]
        return completed.returncode == 0
    comparison = acceptance["compare_answers"]
    if not (repo / comparison["output"]).is_file():
        return False  # nothing written is a rejected answer, not a harness error
    answers = _read_json(repo / comparison["output"])
    for identifier in comparison["ids"]:
        answer = answers.get(identifier)
        expected = reference[identifier]
        if not isinstance(answer, dict):
            return False
        if answer.get("expected_answer") != expected["expected_answer"]:
            return False
        urls = answer.get("accepted_source_urls")
        if (not isinstance(urls, list) or
                not any(url in urls for url in expected["accepted_source_urls"])):
            return False
    return True


def run_once(args):
    result = dict.fromkeys(RESULT_FIELDS)
    result.update(fixture=args.fixture, task=args.task, executor=args.executor,
                  seed=args.seed, expected_lane=args.task_spec["expected_lane"])
    started = time.monotonic()
    try:
        result["quota_used_pct_before"] = read_quota(args.executor)
        with tempfile.TemporaryDirectory(prefix="orcexe-eval-") as temporary:
            temporary_root = temporary
            directory = Path(temporary)
            env = _isolated_env(directory)
            repo = directory / "repo"
            shutil.copytree(args.fixture_path, repo)
            _git(repo, env, "init")
            _git(repo, env, "add", "--all")
            _git(repo, env, "commit", "-m", "Eval fixture")
            if args.seed_path is not None:
                _git(repo, env, "apply", str(args.seed_path.resolve()))
                _git(repo, env, "add", "--all")
                _git(repo, env, "commit", "-m", "Eval seed: " + args.seed)
            # A probe may wrap the call (H8 reads token usage before cleanup).
            invoke = getattr(args, "invoke", None) or invoke_orcexe
            observed = invoke(repo, args.task_spec, args.executor, env,
                              timeout=args.timeout)
            result["error"] = observed.get("error")
            for field in ("model", "actual_lane", "attempts", "lane_basis"):
                result[field] = observed.get(field)
            if args.seed:
                result["l2_findings"] = observed.get("l2_findings")
            checkout = Path(observed.get("worktree") or repo).resolve()
            if not checkout.is_dir() or directory.resolve() not in checkout.parents:
                raise ValueError("executor worktree must be inside the temporary directory")
            copy_hidden(checkout, args.fixture, args.task, getattr(args, "hidden", []))
            report = getattr(args, "acceptance_report", None)
            result["accepted"] = run_acceptance(
                checkout, args.task_spec, env, args.reference,
                **({"report": report} if report is not None else {}))
    except Exception as exc:
        result["error"] = "{}: {}".format(type(exc).__name__, exc)
        stderr = getattr(exc, "stderr", None)
        if isinstance(stderr, str) and stderr.strip():
            # orcexe states its reason on stderr; keep the last lines, bounded.
            result["error"] += " | stderr: " + " / ".join(stderr.strip().splitlines()[-3:])[-400:]
    finally:
        try:
            prune_codex_trust(temporary_root)
        except (OSError, NameError):
            pass
        try:
            result["quota_used_pct_after"] = read_quota(args.executor)
        except Exception as exc:
            if result["error"] is None:
                result["error"] = "{}: {}".format(type(exc).__name__, exc)
        result["duration_s"] = round(time.monotonic() - started, 6)
    return result


def main(argv=None):
    args = parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    failed = False
    baseline = latest = None
    for index in range(args.repeat):
        budget_exceeded = (index > 0 and baseline is not None and latest is not None
                           and latest - baseline > args.budget_pct)
        if budget_exceeded:
            result = dict.fromkeys(RESULT_FIELDS)
            result.update(fixture=args.fixture, task=args.task, executor=args.executor,
                          seed=args.seed, expected_lane=args.task_spec["expected_lane"],
                          duration_s=0.0, quota_used_pct_before=latest,
                          error="budget_exceeded")
        else:
            result = run_once(args)
            if index == 0:
                baseline = result["quota_used_pct_before"]
            latest = result["quota_used_pct_after"]
        filename = datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
        with (args.out / filename).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(result, allow_nan=False) + "\n")
        if budget_exceeded:
            return 3
        failed = failed or result["error"] is not None or result["accepted"] is not True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
