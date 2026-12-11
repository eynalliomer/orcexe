"""H8 (decision 111): does a model-family executor brief change acceptance?

    PYTHONPATH=plugins/orcexe/src python3 eval/brief_style_probe.py \
        --fixture f2-cli --task T1 T3 --executor claude [codex cursor] \
        [--style neutral family] [--repeat 1] [--budget-pct 25] [--timeout 3600]

Each (task x executor x repeat) runs every style back to back through
eval/run_eval.py's end-to-end path (isolated Git env, stand-in answers, hidden
acceptance), with orcexe started from eval/brief_style_entry.py <style>. One JSONL
line per run goes to eval/results/brief-style-YYYY-MM-DD.jsonl: run_eval's fields
plus style, family, rounds (= attempts), tokens (executor usage summed over
attempts; None when no attempt reported it) and brief_applied (the first
attempt's brief carries the family layout, or is neutral, as asked).
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import run_eval
import brief_style_entry

ENTRY = Path(__file__).resolve().parent / "brief_style_entry.py"
TOKEN_FIELDS = ("input", "cached_read", "cache_write", "output", "reasoning")
# The first line of each family layout; a neutral brief starts with "# Approved task".
LAYOUT_HEADS = {"openai": "# Task\n", "cursor": "# Task\n", "anthropic": "# Goal\n",
                "neutral": "# Approved task\n"}


def executor_usage(repo):
    """Sum executor token usage over every attempt receipt in this fresh checkout."""
    totals, seen = dict.fromkeys(TOKEN_FIELDS, 0), False
    for receipt in sorted((repo / ".orcexe" / "runs").glob("*/attempt-*/result.json")):
        try:
            usage = json.loads(receipt.read_text(encoding="utf-8")).get("usage") or {}
        except (OSError, ValueError):
            continue
        for field in TOKEN_FIELDS:
            if type(usage.get(field)) is int:
                totals[field] += usage[field]
                seen = True
    return totals if seen else None


def first_brief_head(repo):
    briefs = sorted((repo / ".orcexe" / "runs").glob("*/attempt-1/brief-src.md"))
    if not briefs:
        return None
    try:
        return briefs[0].read_text(encoding="utf-8").split("\n", 1)[0] + "\n"
    except OSError:
        return None


def make_invoke(style, extra):
    """run_eval.invoke_orcexe through the style entry; record usage before cleanup."""
    def invoke(repo, task_spec, executor, env, timeout=run_eval.ORCEXE_TIMEOUT_S):
        try:
            return run_eval.invoke_orcexe(repo, task_spec, executor, env, timeout=timeout,
                                          entry=ENTRY, entry_args=(style,))
        finally:
            extra["tokens"] = executor_usage(repo)
            extra["brief_head"] = first_brief_head(repo)
    return invoke


def run_style(base_args, style):
    family = brief_style_entry.family_of(run_eval.EXECUTOR_ENV[base_args.executor])
    extra = {}
    args = argparse.Namespace(**vars(base_args))
    args.invoke = make_invoke(style, extra)
    result = run_eval.run_once(args)
    head = extra.get("brief_head")
    expected = LAYOUT_HEADS["neutral" if style == "neutral" else family]
    result.update(style=style, family=family, rounds=result.get("attempts"),
                  tokens=extra.get("tokens"),
                  brief_applied=None if head is None else head == expected)
    return result


def parse_args(argv=None):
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
    args = parser.parse_args(argv)
    # run_eval validates each task (catalog, hidden files) before anything runs.
    args.cells = [run_eval.parse_args(["--fixture", args.fixture, "--task", task,
                                       "--executor", executor, "--out", str(args.out),
                                       "--timeout", str(args.timeout)])
                  for executor in args.executor for task in args.task]
    return args


def main(argv=None):
    args = parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / ("brief-style-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl")
    baseline, latest, status = {}, {}, 0
    for repeat in range(args.repeat):
        for cell in args.cells:
            for style in args.style:
                executor = cell.executor
                if (executor in baseline and baseline[executor] is not None
                        and latest.get(executor) is not None
                        and latest[executor] - baseline[executor] > args.budget_pct):
                    result = dict.fromkeys(run_eval.RESULT_FIELDS)
                    result.update(fixture=cell.fixture, task=cell.task, executor=executor,
                                  style=style, error="budget_exceeded", duration_s=0.0)
                    status = 3
                else:
                    result = run_style(cell, style)
                    baseline.setdefault(executor, result["quota_used_pct_before"])
                    latest[executor] = result["quota_used_pct_after"]
                    if status == 0 and (result["error"] is not None or result["accepted"] is not True):
                        status = 1
                result["repeat"] = repeat
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(result, allow_nan=False) + "\n")
                print(json.dumps({key: result.get(key) for key in (
                    "task", "executor", "style", "accepted", "rounds", "duration_s", "error")}),
                    flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
