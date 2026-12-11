"""H8 (decision 111): does a model-family executor brief change acceptance?

    PYTHONPATH=plugins/orcexe/src python3 eval/brief_style_probe.py \
        --fixture f2-cli --task T3 T4 T5 --executor claude [codex cursor] \
        [--style neutral neutral_cmd family] [--repeat 2] [--budget-pct 25] \
        [--timeout 3600] [--parallel 3] [--stop-at 00:40]

Each (task x executor x repeat) runs every style, in that order, through
eval/run_eval.py's end-to-end path (isolated Git env, stand-in answers, hidden
acceptance), with orcexe started from eval/brief_style_entry.py <style>. One JSONL
line per run goes to eval/results/brief-style-YYYY-MM-DD.jsonl: run_eval's fields
plus style, family, rounds (= attempts), tokens (executor usage summed over
attempts; None when no attempt reported it), brief_applied (the first attempt's
brief has the asked style's layout), landed, and a redacted, bounded diagnosis:
task_states and gate_events (ledger reasons), failed_checks (gate.json),
final_text (end of the last executor message) and acceptance_output.
--parallel runs up to 3 at once, each in its own temporary directory (run_eval
isolates Git, HOME and ORCEXE_STATE_DIR per run). --stop-at starts no new run
after that local time; unstarted runs write nothing.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import threading

import run_eval
import brief_style_entry
from orcexe.redact import redact

ENTRY = Path(__file__).resolve().parent / "brief_style_entry.py"
TOKEN_FIELDS = ("input", "cached_read", "cache_write", "output", "reasoning")
FINAL_TEXT_CAP = 800
DETAIL_CAP = 300


def _attempts(repo):
    attempts = [path for path in (repo / ".orcexe" / "runs").glob("*/attempt-*")
                if path.is_dir() and path.name[8:].isdigit()]
    return sorted(attempts, key=lambda path: (path.parent.name, int(path.name[8:])))


def _json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def executor_usage(repo):
    """Sum executor token usage over every attempt receipt in this fresh checkout."""
    totals, seen = dict.fromkeys(TOKEN_FIELDS, 0), False
    for attempt in _attempts(repo):
        usage = (_json(attempt / "result.json") or {}).get("usage") or {}
        for field in TOKEN_FIELDS:
            if type(usage.get(field)) is int:
                totals[field] += usage[field]
                seen = True
    return totals if seen else None


def first_brief_style(repo):
    """The style the first executor attempt actually received (None if no attempt ran)."""
    briefs = sorted((repo / ".orcexe" / "runs").glob("*/attempt-1/brief-src.md"))
    try:
        return brief_style_entry.classify_brief(briefs[0].read_text(encoding="utf-8")) if briefs else None
    except OSError:
        return None


def _short(text, cap, keep_end=False):
    text = redact(" ".join(str(text).split()))
    if len(text) <= cap:
        return text
    if keep_end:  # the opening (often the concerns) and the end (ORCEXE_EXIT line)
        head = cap // 3
        return text[:head] + " ... " + text[-(cap - head - 5):]
    return text[:cap - 3] + "..."


def diagnosis(repo):
    """Why a run ended: ledger reasons, failing gate checks, last executor message.

    Every string is redacted (orcexe.redact) and bounded; the final text keeps its end,
    where the ORCEXE_EXIT line and the executor's own summary are.
    """
    states, gates = [], []
    try:
        lines = (repo / ".orcexe" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        data = record.get("data") if isinstance(record.get("data"), dict) else {}
        if record.get("event") == "task.state":
            states.append("{}:{}:{}".format(record.get("task"), data.get("to"), data.get("reason")))
        elif record.get("event") in ("gate.passed", "gate.failed"):
            gates.append("{}#{}:{}:{}".format(record.get("task"), data.get("attempt"),
                                               record["event"][5:], data.get("reason")))
    checks, final_text = [], None
    for attempt in _attempts(repo):
        gate = _json(attempt / "gate.json") or {}
        for check in gate.get("checks") or []:
            if isinstance(check, dict) and check.get("status") != "pass":
                checks.append(_short("{}#{}:{}:{}:{}".format(attempt.parent.name[-6:], attempt.name[8:],
                                                            check.get("id"), check.get("status"),
                                                            check.get("detail")), DETAIL_CAP))
        try:
            final_text = (attempt / "final.md").read_text(encoding="utf-8")
        except OSError:
            pass
    return dict(task_states=[_short(item, DETAIL_CAP) for item in states][-12:],
                gate_events=[_short(item, DETAIL_CAP) for item in gates][-12:],
                failed_checks=checks[-12:],
                final_text=None if final_text is None else _short(final_text, FINAL_TEXT_CAP, True))


def make_invoke(style, extra):
    """run_eval.invoke_orcexe through the style entry; record evidence before cleanup."""
    def invoke(repo, task_spec, executor, env, timeout=run_eval.ORCEXE_TIMEOUT_S):
        try:
            observed = run_eval.invoke_orcexe(repo, task_spec, executor, env, timeout=timeout,
                                              entry=ENTRY, entry_args=(style,))
            extra["landed"] = observed.get("worktree") is not None
            return observed
        finally:
            extra["tokens"] = executor_usage(repo)
            extra["brief_style"] = first_brief_style(repo)
            extra.update(diagnosis(repo))
    return invoke


def run_style(base_args, style):
    family = brief_style_entry.family_of(run_eval.EXECUTOR_ENV[base_args.executor])
    extra, report = {}, {}
    args = argparse.Namespace(**vars(base_args))
    args.invoke = make_invoke(style, extra)
    args.acceptance_report = report
    result = run_eval.run_once(args)
    seen = extra.pop("brief_style", None)
    result.update(style=style, family=family, rounds=result.get("attempts"),
                  brief_applied=None if seen is None else seen == style,
                  landed=extra.pop("landed", None), **extra,
                  acceptance_output=(None if "output" not in report
                                     else _short(report["output"], FINAL_TEXT_CAP, True)))
    return result


def parse_args(argv=None, now=datetime.now):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fixture", required=True, choices=run_eval.FIXTURES)
    parser.add_argument("--task", required=True, nargs="+")
    parser.add_argument("--executor", required=True, nargs="+", choices=tuple(run_eval.EXECUTOR_ENV))
    parser.add_argument("--style", nargs="+", choices=brief_style_entry.STYLES,
                        default=list(brief_style_entry.STYLES))
    parser.add_argument("--repeat", type=run_eval._positive_int, default=1)
    parser.add_argument("--budget-pct", type=run_eval._percentage, default=100.0)
    parser.add_argument("--timeout", type=run_eval._positive_int, default=run_eval.ORCEXE_TIMEOUT_S)
    parser.add_argument("--out", type=Path, default=run_eval.EVAL_DIR / "results")
    parser.add_argument("--parallel", type=run_eval._positive_int, default=1,
                        help="runs at once (each has its own temporary directory); at most 3")
    parser.add_argument("--stop-at", metavar="HH:MM",
                        help="local time after which no new run starts")
    args = parser.parse_args(argv)
    if args.parallel > 3:
        parser.error("--parallel is at most 3")
    args.deadline = None
    if args.stop_at:
        try:
            clock = datetime.strptime(args.stop_at, "%H:%M")
        except ValueError:
            parser.error("--stop-at must be HH:MM")
        current = now()
        args.deadline = current.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        if args.deadline <= current:
            args.deadline += timedelta(days=1)  # e.g. 00:40 asked at 23:10
    # run_eval validates each task (catalog, hidden files) before anything runs.
    args.cells = [run_eval.parse_args(["--fixture", args.fixture, "--task", task,
                                       "--executor", executor, "--out", str(args.out),
                                       "--timeout", str(args.timeout)])
                  for executor in args.executor for task in args.task]
    return args


def main(argv=None, now=datetime.now):
    args = parse_args(argv, now)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / ("brief-style-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl")
    lock = threading.Lock()
    state = dict(baseline={}, latest={}, status=0)
    jobs = [(repeat, cell, style) for repeat in range(args.repeat)
            for cell in args.cells for style in args.style]

    def skipped(cell, style, error):
        result = dict.fromkeys(run_eval.RESULT_FIELDS)
        result.update(fixture=cell.fixture, task=cell.task, executor=cell.executor,
                      style=style, error=error, duration_s=0.0)
        return result

    def job(item):
        repeat, cell, style = item
        executor = cell.executor
        with lock:
            baseline, latest = state["baseline"].get(executor), state["latest"].get(executor)
            if args.deadline is not None and now() >= args.deadline:
                return None  # not started; nothing is written for it
            over = baseline is not None and latest is not None and latest - baseline > args.budget_pct
        if over:
            result = skipped(cell, style, "budget_exceeded")
        else:
            result = run_style(cell, style)
        result["repeat"] = repeat
        with lock:
            if over:
                state["status"] = 3
            else:
                state["baseline"].setdefault(executor, result["quota_used_pct_before"])
                state["latest"][executor] = result["quota_used_pct_after"]
                if state["status"] == 0 and (result["error"] is not None or result["accepted"] is not True):
                    state["status"] = 1
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(result, allow_nan=False) + "\n")
            print(json.dumps({key: result.get(key) for key in (
                "task", "executor", "style", "repeat", "accepted", "rounds", "duration_s", "error")}),
                flush=True)
        return result

    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        list(pool.map(job, jobs))
    return state["status"]


if __name__ == "__main__":
    sys.exit(main())
